//! Sustained CPU and memory benchmarks, available through Rust and a C ABI.
include!("catalog.rs");
mod auto;
mod ffi;
mod kernel;
mod memory;
mod reference;

pub use auto::{
    run_all_auto, run_auto, AutoOptions, AutoResult, AutoSuiteResult, AutoTarget, Measurement,
    MeasurementMode,
};
pub use reference::{
    ReferenceBenchmarkResult, ReferenceMachine, ReferenceRun, PI_MEMORY_REFERENCE_RUN,
    PI_REFERENCE_MACHINE, PI_REFERENCE_RUN,
};

use kernel::Kernel;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Condvar, Mutex, OnceLock};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
static ACTIVE: AtomicBool = AtomicBool::new(false);
const BATCH_ITERATIONS: u64 = 8;
const POLL_INTERVAL: Duration = Duration::from_millis(10);
const SAMPLE_SECONDS: f64 = 1.0;

#[derive(Clone, Copy, Debug)]
pub struct Options {
    pub warmup: Duration,
    pub measurement: Duration,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            warmup: Duration::from_secs_f64(DEFAULT_WARMUP_SECONDS),
            measurement: Duration::from_secs_f64(DEFAULT_MEASUREMENT_SECONDS),
        }
    }
}

#[derive(Clone)]
pub struct Cancellation(Arc<CancellationState>);

struct CancellationState {
    created: Instant,
    // Zero means active. Otherwise this stores the time of the first request
    // in nanoseconds relative to creation, plus one.
    requested_ns: AtomicU64,
}

impl Default for Cancellation {
    fn default() -> Self {
        Self(Arc::new(CancellationState {
            created: Instant::now(),
            requested_ns: AtomicU64::new(0),
        }))
    }
}

impl Cancellation {
    pub fn cancel(&self) {
        let elapsed = self.0.created.elapsed().as_nanos();
        let encoded = elapsed.min(u128::from(u64::MAX - 1)) as u64 + 1;
        let _ =
            self.0
                .requested_ns
                .compare_exchange(0, encoded, Ordering::Relaxed, Ordering::Relaxed);
    }

    pub fn is_cancelled(&self) -> bool {
        self.0.requested_ns.load(Ordering::Relaxed) != 0
    }

    fn requested_at(&self) -> Option<Instant> {
        self.0
            .requested_ns
            .load(Ordering::Relaxed)
            .checked_sub(1)
            .map(|ns| self.0.created + Duration::from_nanos(ns))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum Phase {
    Warmup = 1,
    Measurement = 2,
    Completed = 3,
    Cancelled = 4,
    Failed = 5,
}

#[derive(Clone, Copy, Debug)]
pub struct Progress {
    pub phase: Phase,
    pub workers: u32,
    pub fraction: f64,
    pub phase_elapsed_seconds: f64,
    pub phase_duration_seconds: f64,
    pub iterations: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum Status {
    Completed = 0,
    Cancelled = 1,
    Failed = 2,
}

#[derive(Clone, Debug)]
pub struct Sample {
    pub elapsed_seconds: f64,
    pub duration_seconds: f64,
    pub iterations: u64,
    pub iterations_per_second: f64,
}

#[derive(Clone, Debug)]
pub struct BenchmarkResult {
    pub benchmark: Benchmark,
    pub version: &'static str,
    pub status: Status,
    pub reason: String,
    pub score: Option<f64>,
    pub workers: u32,
    pub warmup_seconds: f64,
    pub measurement_seconds: f64,
    pub elapsed_seconds: f64,
    pub iterations: u64,
    pub checksum: u64,
    pub samples: Vec<Sample>,
    pub variation_percent: Option<f64>,
    pub unstable: bool,
    /// Throughput divided by reference throughput, or reference latency divided by latency.
    /// Present for completed results, including unstable ones; otherwise `None`.
    pub pi_equivalent: Option<f64>,
    /// Shared calibration, available for every status and independent of this run.
    pub reference_machine: &'static ReferenceMachine,
    pub reference_run: &'static ReferenceRun,
    /// Documentation by language, available for every result status.
    pub docs: &'static BenchmarkDocs,
}

impl BenchmarkResult {
    pub(crate) fn failed(benchmark: Benchmark, options: Options, reason: String) -> Self {
        Self::failed_seconds(
            benchmark,
            options.warmup.as_secs_f64(),
            options.measurement.as_secs_f64(),
            reason,
        )
    }

    fn failed_seconds(
        benchmark: Benchmark,
        warmup_seconds: f64,
        measurement_seconds: f64,
        reason: String,
    ) -> Self {
        Self {
            benchmark,
            version: VERSION,
            status: Status::Failed,
            reason,
            score: None,
            workers: 0,
            warmup_seconds,
            measurement_seconds,
            elapsed_seconds: 0.0,
            iterations: 0,
            checksum: 0,
            samples: Vec::new(),
            variation_percent: None,
            unstable: false,
            pi_equivalent: None,
            reference_machine: &PI_REFERENCE_MACHINE,
            reference_run: benchmark.reference_run(),
            docs: benchmark.docs(),
        }
    }
}

/// Scores for the complete suite. Unfinished suites have no aggregate score.
#[derive(Clone, Debug, Default)]
pub struct AggregatedScores {
    /// Equal-weight geometric mean of the individual Pi equivalents, computed
    /// as exp(mean(ln(value))). A zero value makes the aggregate zero.
    pub pi_equivalent: Option<f64>,
}

#[derive(Clone, Debug)]
pub struct SuiteResult {
    pub results: Vec<BenchmarkResult>,
    pub aggregated_scores: AggregatedScores,
}

impl SuiteResult {
    pub fn new(results: Vec<BenchmarkResult>) -> Self {
        let pi_equivalent = aggregate(
            results.len(),
            |index, expected| results[index].benchmark == expected,
            |index| results[index].status as u32,
            |index| results[index].pi_equivalent,
        );
        Self {
            results,
            aggregated_scores: AggregatedScores { pi_equivalent },
        }
    }
}

#[derive(Clone, Copy)]
#[repr(u32)]
enum AggregateOperator {
    GreaterEqual = 2,
    Equal = 3,
}

fn finite(value: f64) -> bool {
    value.to_bits() & 0x7ff0_0000_0000_0000 != 0x7ff0_0000_0000_0000
}

fn zero(value: f64) -> bool {
    // Keep LLVM from folding this into a floating comparison. Such a
    // comparison can flush a subnormal limit to zero or signal on a NaN.
    std::hint::black_box(value.to_bits()) << 1 == 0
}

fn nonnegative(value: f64) -> bool {
    let bits = value.to_bits();
    bits <= 0x7fef_ffff_ffff_ffff || bits == 0x8000_0000_0000_0000
}

fn positive(value: f64) -> bool {
    value.to_bits().wrapping_sub(1) < 0x7fef_ffff_ffff_ffff
}

trait AggregateValue {
    fn number(&self) -> f64;
    fn compare(&self, operator: AggregateOperator, operand: u32) -> Option<bool>;
    fn logarithm(&self) -> Option<f64> {
        Some(self.number().ln())
    }

    fn exponential(&self, exponent: f64) -> Option<f64> {
        Some(exponent.exp())
    }
}

impl AggregateValue for f64 {
    fn number(&self) -> f64 {
        *self
    }

    fn compare(&self, operator: AggregateOperator, _operand: u32) -> Option<bool> {
        // The calculator compares only with integer zero; do not signal on NaNs.
        Some(match operator {
            AggregateOperator::GreaterEqual => nonnegative(*self),
            AggregateOperator::Equal => zero(*self),
        })
    }
}

fn aggregate<T: AggregateValue>(
    count: usize,
    mut matches: impl FnMut(usize, Benchmark) -> bool,
    mut status: impl FnMut(usize) -> u32,
    mut ratio: impl FnMut(usize) -> Option<T>,
) -> Option<f64> {
    // Tuple identity comparison visits the common prefix before length differs.
    if !BENCHMARKS
        .into_iter()
        .take(count)
        .enumerate()
        .all(|(index, expected)| matches(index, expected))
        || count != BENCHMARKS.len()
    {
        return None;
    }
    // Host values may require fallible conversion. Read them only when needed,
    // preserving structural and left-to-right short-circuiting in the core.
    let values = (0..count)
        .map(|index| {
            if status(index) != Status::Completed as u32 {
                return None;
            }
            let value = ratio(index)?;
            if !finite(value.number()) || !value.compare(AggregateOperator::GreaterEqual, 0)? {
                return None;
            }
            Some(value)
        })
        .collect::<Option<Vec<_>>>()?;
    // Preserve the caller's floating environment: a zero skips every logarithm.
    for value in &values {
        if value.compare(AggregateOperator::Equal, 0)? {
            return Some(0.0);
        }
    }
    let mut logarithms = 0.0;
    for value in &values {
        logarithms += value.logarithm()?;
    }
    values[0].exponential(logarithms / BENCHMARKS.len() as f64)
}

/// Run the CPU suite in order, stopping after failure or cancellation.
/// Progress includes the benchmark being measured and runs on the calling thread.
pub fn run_all(
    options: Options,
    cancellation: &Cancellation,
    mut on_progress: impl FnMut(Benchmark, Progress),
) -> SuiteResult {
    run_suite(|benchmark| {
        run(benchmark, options, cancellation, |progress| {
            on_progress(benchmark, progress)
        })
    })
}

fn run_suite(mut runner: impl FnMut(Benchmark) -> BenchmarkResult) -> SuiteResult {
    run_suite_with(|benchmark| Some((runner(benchmark), true)))
}

fn run_suite_with(
    mut runner: impl FnMut(Benchmark) -> Option<(BenchmarkResult, bool)>,
) -> SuiteResult {
    let mut results = Vec::new();
    for benchmark in BENCHMARKS {
        let Some((result, proceed)) = runner(benchmark) else {
            break;
        };
        let completed = result.status == Status::Completed && proceed;
        results.push(result);
        if !completed {
            break;
        }
    }
    SuiteResult::new(results)
}

struct ActiveGuard;
impl Drop for ActiveGuard {
    fn drop(&mut self) {
        ACTIVE.store(false, Ordering::Release);
    }
}

#[repr(align(64))]
#[derive(Default)]
struct Counters {
    warmup: AtomicU64,
    measurement: AtomicU64,
    finish_ns: AtomicU64,
    checksum: AtomicU64,
}

impl Counters {
    fn finish(&self, elapsed: Duration) {
        self.finish_ns.store(
            elapsed.as_nanos().min(u128::from(u64::MAX)) as u64,
            Ordering::Relaxed,
        );
    }
}

/// Publish a failed worker's time even if no other worker reached the end.
struct WorkerGuard<'a> {
    start: Instant,
    counter: &'a Counters,
    stop: &'a AtomicBool,
}

impl Drop for WorkerGuard<'_> {
    fn drop(&mut self) {
        if thread::panicking() {
            self.counter
                .finish(Instant::now().saturating_duration_since(self.start));
            self.stop.store(true, Ordering::Relaxed);
        }
    }
}

#[derive(Clone, Copy, Debug)]
struct Timing {
    start: Instant,
    warm_end: Instant,
    end: Option<Instant>,
}

impl Timing {
    fn is_warmup(self, now: Instant) -> bool {
        now < self.warm_end
    }

    fn sample_elapsed(self, now: Instant, last_elapsed: f64) -> Option<f64> {
        if self.is_warmup(now) || self.end.is_some_and(|end| now >= end) {
            return None;
        }
        let elapsed = now.duration_since(self.warm_end).as_secs_f64();
        (elapsed - last_elapsed >= SAMPLE_SECONDS).then_some(elapsed)
    }
}

struct WarmupGate {
    remaining: Mutex<usize>,
    ready: Condvar,
    measurement_start: OnceLock<Instant>,
}

impl WarmupGate {
    fn new(workers: usize) -> Self {
        Self {
            remaining: Mutex::new(workers),
            ready: Condvar::new(),
            measurement_start: OnceLock::new(),
        }
    }

    fn arrive(&self, stopped: impl Fn() -> bool) -> Option<Instant> {
        let mut remaining = self.remaining.lock().unwrap();
        if stopped() {
            return None;
        }
        *remaining -= 1;
        if *remaining == 0 {
            self.measurement_start.set(Instant::now()).unwrap();
            self.ready.notify_all();
        }
        while self.measurement_start.get().is_none() && !stopped() {
            // Cancellation and unwinding can stop workers before they arrive.
            remaining = self.ready.wait_timeout(remaining, POLL_INTERVAL).unwrap().0;
        }
        self.measurement_start.get().copied()
    }
}

fn measure_batches(
    start: Instant,
    duration: Duration,
    counter: &AtomicU64,
    stopped: impl Fn() -> bool,
    mut batch: impl FnMut(),
    mut now: impl FnMut() -> Instant,
) -> Duration {
    let mut last_completion = Duration::ZERO;
    // Check cancellation after the clock read, which may have been delayed.
    while now().saturating_duration_since(start) < duration && !stopped() {
        batch();
        last_completion = now().saturating_duration_since(start);
        counter.fetch_add(BATCH_ITERATIONS, Ordering::Relaxed);
    }
    last_completion
}

fn counter_observation(
    start: Instant,
    duration: Duration,
    before: Instant,
    after: Instant,
) -> Option<Instant> {
    let snapshot_time = after.duration_since(before);
    if snapshot_time > POLL_INTERVAL || after.duration_since(start) >= duration {
        return None;
    }
    Some(before + snapshot_time / 2)
}

fn memory_sample_is_full(start_seconds: f64, end_seconds: f64) -> bool {
    // Observations come from a nanosecond clock. Rounding out the floating
    // conversion error keeps a one-second interval on the full-sample side.
    ((end_seconds - start_seconds) * 1e9).round() >= SAMPLE_SECONDS * 1e9
}

fn memory_progress_seconds(
    start: Instant,
    measured: Option<Instant>,
    now: Instant,
    options: Options,
) -> f64 {
    match measured {
        Some(start) => {
            options.warmup.as_secs_f64() + now.saturating_duration_since(start).as_secs_f64()
        }
        None => now
            .saturating_duration_since(start)
            .min(options.warmup)
            .as_secs_f64(),
    }
}

fn memory_poll(
    measurement_start: impl FnOnce() -> Option<Instant>,
    worker_exited: impl FnOnce() -> bool,
    duration: Duration,
    now: impl FnOnce() -> Instant,
) -> (Duration, bool) {
    // A worker can finish during a progress callback. Check for a measurement
    // start after observing exits to distinguish that case from a lost worker
    // before the gate opened.
    let worker_exited = worker_exited();
    match measurement_start() {
        Some(start) => (duration.saturating_sub(now().duration_since(start)), false),
        None => (POLL_INTERVAL, worker_exited),
    }
}

fn close_measured_window(
    result: &mut BenchmarkResult,
    start: Option<Instant>,
    duration: Duration,
    cancelled_at: Option<Instant>,
) {
    // Cancellation can beat the first batch or arrive while a CPU worker
    // finishes warmup. Without measured work, only the request time counts.
    let last_batch = if result.iterations == 0 {
        0.0
    } else {
        result.elapsed_seconds
    };
    result.elapsed_seconds = window_elapsed(start, duration, cancelled_at, last_batch);
}

fn window_elapsed(
    start: Option<Instant>,
    duration: Duration,
    cancelled_at: Option<Instant>,
    last_batch_seconds: f64,
) -> f64 {
    let floor = start.map_or(Duration::ZERO, |start| {
        cancelled_at.map_or(duration, |cancel| {
            cancel.saturating_duration_since(start).min(duration)
        })
    });
    last_batch_seconds.max(floor.as_secs_f64())
}

struct Workers {
    handles: Vec<JoinHandle<()>>,
    stop: Arc<AtomicBool>,
}

impl Drop for Workers {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        for handle in self.handles.drain(..) {
            let _ = handle.join();
        }
    }
}

/// Run one benchmark. Callbacks run on the calling thread, at most about 10 Hz
/// plus phase transitions. Cancellation can be requested from any thread.
/// A cancellation token is sticky; create a fresh token for a new run.
/// Only one run is allowed at a time in this loaded instance of the library.
pub fn run(
    benchmark: Benchmark,
    options: Options,
    cancellation: &Cancellation,
    mut on_progress: impl FnMut(Progress),
) -> BenchmarkResult {
    run_with(
        benchmark,
        RunOptions::Fixed(options),
        cancellation,
        &mut on_progress,
        Arc::new(System),
    )
}

// Initialization dependencies are replaceable in unit tests. The benchmark's
// timed kernel and production scheduling remain the same.
trait Runtime: Send + Sync + 'static {
    fn available_cpus(&self) -> std::io::Result<usize>;
    fn spawn(
        &self,
        index: usize,
        task: Box<dyn FnOnce() + Send>,
    ) -> std::io::Result<JoinHandle<()>>;
    fn kernel(&self, index: usize) -> Result<Kernel, String>;
}

#[derive(Clone)]
struct System;
impl Runtime for System {
    fn available_cpus(&self) -> std::io::Result<usize> {
        thread::available_parallelism().map(|count| count.get())
    }
    fn spawn(
        &self,
        index: usize,
        task: Box<dyn FnOnce() + Send>,
    ) -> std::io::Result<JoinHandle<()>> {
        thread::Builder::new()
            .name(format!("benchset-{index}"))
            .spawn(task)
    }
    fn kernel(&self, index: usize) -> Result<Kernel, String> {
        Kernel::new(index)
    }
}

// The CPU input is only 4 KiB and stays in its worker; keep it inline to avoid another allocation.
#[allow(clippy::large_enum_variant)]
enum Workload {
    Cpu(Kernel),
    Bandwidth(memory::Bandwidth),
    Latency(memory::Latency),
}

impl Workload {
    fn batch(&mut self) -> u64 {
        match self {
            Self::Cpu(kernel) => batch(|| kernel.step()),
            Self::Bandwidth(kernel) => batch(|| kernel.step()),
            Self::Latency(kernel) => batch(|| kernel.step()),
        }
    }
}

fn batch(mut step: impl FnMut() -> u64) -> u64 {
    let mut checksum = 0;
    for _ in 0..BATCH_ITERATIONS {
        checksum = step();
    }
    checksum
}

enum RunOptions {
    Fixed(Options),
    Auto(AutoOptions),
}

fn run_with(
    benchmark: Benchmark,
    settings: RunOptions,
    cancellation: &Cancellation,
    on_progress: &mut dyn FnMut(Progress),
    runtime: Arc<dyn Runtime>,
) -> BenchmarkResult {
    let (options, target, unlimited) = match settings {
        RunOptions::Fixed(options) => (options, None, false),
        RunOptions::Auto(auto) => (
            auto.windows(),
            Some(auto.target),
            auto.max_measurement.is_none(),
        ),
    };
    let mut requested = options;
    if unlimited {
        requested.measurement = Duration::ZERO;
    }
    let error = if options.measurement.is_zero() {
        Some("measurement duration must be positive")
    } else {
        target.and_then(AutoTarget::validation_error)
    };
    if let Some(reason) = error {
        if target.is_none() {
            return BenchmarkResult::failed(benchmark, requested, reason.into());
        }
        return BenchmarkResult::failed_seconds(
            benchmark,
            auto::diagnostic_seconds(requested.warmup),
            auto::diagnostic_seconds(requested.measurement),
            reason.into(),
        );
    }
    let mut result = BenchmarkResult::failed(benchmark, requested, String::new());
    if ACTIVE
        .compare_exchange(false, true, Ordering::Acquire, Ordering::Relaxed)
        .is_err()
    {
        result.reason = "another benchmark is already running".into();
        return result;
    }
    let _active = ActiveGuard;
    let count = match benchmark {
        Benchmark::SingleCore | Benchmark::MemoryLatency => 1,
        Benchmark::MultiCore | Benchmark::MemoryBandwidth => match runtime.available_cpus() {
            Ok(count) if benchmark == Benchmark::MemoryBandwidth => {
                count.min(memory::BANDWIDTH_BLOCKS)
            }
            Ok(count) => count,
            Err(error) => {
                result.reason = format!("cannot determine available CPUs: {error}");
                return result;
            }
        },
    };
    result.workers = count as u32;
    if cancellation.is_cancelled() {
        result.status = Status::Cancelled;
        result.reason = "cancelled before starting".into();
        return result;
    }

    let memory = benchmark.is_memory();
    let warmup_gate =
        (memory && !options.warmup.is_zero()).then(|| Arc::new(WarmupGate::new(count)));
    let counters: Vec<_> = (0..count).map(|_| Arc::new(Counters::default())).collect();
    let timing = Arc::new(OnceLock::<Timing>::new());
    // A channel releases initialized workers. Unlike a barrier it also permits
    // cleanup when thread creation or initialization fails partway through.
    let start_gate = Arc::new((std::sync::Mutex::new(false), std::sync::Condvar::new()));
    let stop = Arc::new(AtomicBool::new(false));
    let mut workers = Workers {
        handles: Vec::new(),
        stop: stop.clone(),
    };
    let (ready_tx, ready_rx) = mpsc::channel();
    for (index, counter) in counters.iter().enumerate() {
        let counter = counter.clone();
        let token = cancellation.clone();
        let worker_stop = stop.clone();
        let timing = timing.clone();
        let gate = start_gate.clone();
        let warmup_gate = warmup_gate.clone();
        let ready = ready_tx.clone();
        let worker_runtime = runtime.clone();
        let handle = runtime.spawn(
            index,
            Box::new(move || {
                let kernel = match benchmark {
                    Benchmark::SingleCore | Benchmark::MultiCore => {
                        worker_runtime.kernel(index).map(Workload::Cpu)
                    }
                    Benchmark::MemoryBandwidth => {
                        memory::Bandwidth::new(index, count).map(Workload::Bandwidth)
                    }
                    Benchmark::MemoryLatency => memory::Latency::new().map(Workload::Latency),
                };
                let _ = ready.send(kernel.as_ref().map(|_| ()).map_err(Clone::clone));
                drop(ready);
                let mut kernel = match kernel {
                    Ok(kernel) => kernel,
                    Err(_) => return,
                };
                let (lock, cv) = &*gate;
                let mut started = lock.lock().unwrap();
                while !*started {
                    started = cv.wait(started).unwrap();
                }
                drop(started);
                if worker_stop.load(Ordering::Relaxed) {
                    return;
                }
                let times = *timing.get().unwrap();
                let mut checksum = 0;
                let stopped = || worker_stop.load(Ordering::Relaxed) || token.is_cancelled();
                let guard = |start| WorkerGuard {
                    start,
                    counter: &counter,
                    stop: &worker_stop,
                };
                let elapsed = if memory {
                    let mut next_batch = || checksum = kernel.batch();
                    let start = if let Some(gate) = warmup_gate {
                        measure_batches(
                            times.start,
                            options.warmup,
                            &counter.warmup,
                            stopped,
                            &mut next_batch,
                            Instant::now,
                        );
                        gate.arrive(stopped)
                    } else {
                        Some(times.warm_end)
                    };
                    start.map_or(Duration::ZERO, |start| {
                        let _guard = guard(start);
                        measure_batches(
                            start,
                            options.measurement,
                            &counter.measurement,
                            stopped,
                            next_batch,
                            Instant::now,
                        )
                    })
                } else {
                    let _guard = guard(times.warm_end);
                    loop {
                        let now = Instant::now();
                        if stopped() || times.end.is_some_and(|end| now >= end) {
                            break;
                        }
                        let warmup = times.is_warmup(now);
                        // Publish once per eight iterations, never contend on a shared counter.
                        checksum = kernel.batch();
                        let phase_counter = if warmup {
                            &counter.warmup
                        } else {
                            &counter.measurement
                        };
                        phase_counter.fetch_add(BATCH_ITERATIONS, Ordering::Relaxed);
                    }
                    Instant::now().saturating_duration_since(times.warm_end)
                };
                counter.finish(elapsed);
                counter.checksum.store(checksum, Ordering::Relaxed);
            }),
        );
        match handle {
            Ok(handle) => workers.handles.push(handle),
            Err(error) => {
                stop.store(true, Ordering::Relaxed);
                release(&start_gate);
                result.reason = format!("cannot start worker: {error}");
                return result;
            }
        }
    }
    drop(ready_tx);
    for _ in 0..count {
        match ready_rx.recv() {
            Ok(Ok(())) => (),
            other => {
                stop.store(true, Ordering::Relaxed);
                release(&start_gate);
                result.reason = format!("worker initialization failed: {other:?}");
                return result;
            }
        }
    }
    let start = Instant::now();
    let times = match start.checked_add(options.warmup).and_then(|warm_end| {
        let end = if unlimited {
            None
        } else {
            Some(warm_end.checked_add(options.measurement)?)
        };
        Some(Timing {
            start,
            warm_end,
            end,
        })
    }) {
        Some(times) => times,
        None => {
            stop.store(true, Ordering::Relaxed);
            release(&start_gate);
            result.reason = "requested duration exceeds the monotonic clock range".into();
            return result;
        }
    };
    timing
        .set(times)
        .expect("timing is initialized exactly once");
    release(&start_gate);
    let total_seconds = if unlimited {
        f64::INFINITY
    } else {
        options.warmup.as_secs_f64() + options.measurement.as_secs_f64()
    };
    let window_start = || match &warmup_gate {
        Some(gate) => gate.measurement_start.get().copied(),
        None => Some(times.warm_end),
    };
    let mut last_progress = start.checked_sub(Duration::from_secs(1)).unwrap_or(start);
    let mut last_phase = Phase::Failed;
    let mut last_fraction = 0.0;
    let mut last_sample_elapsed = 0.0;
    let mut last_sample_iterations = 0;
    let mut monitor = auto::Monitor::default();
    let mut precision_stop = None;
    loop {
        let now = Instant::now();
        let measurement_start = window_start().filter(|&start| start <= now);
        let warmup = measurement_start.is_none();
        let (phase, phase_start, phase_duration) = match measurement_start {
            Some(start) => (Phase::Measurement, start, options.measurement),
            None => (Phase::Warmup, times.start, options.warmup),
        };
        let iterations = sum(&counters, warmup);
        let observation = if memory || target.is_some() {
            counter_observation(phase_start, phase_duration, now, Instant::now())
                .filter(|_| !cancellation.is_cancelled())
        } else {
            Some(now)
        };
        if let Some(observed) = observation {
            let phase_elapsed = observed
                .saturating_duration_since(phase_start)
                .as_secs_f64();
            let sample_elapsed = if memory {
                (!warmup && memory_sample_is_full(last_sample_elapsed, phase_elapsed))
                    .then_some(phase_elapsed)
            } else {
                times.sample_elapsed(observed, last_sample_elapsed)
            };
            if let Some(elapsed) = sample_elapsed {
                append_sample(
                    &mut result.samples,
                    elapsed,
                    iterations,
                    &mut last_sample_elapsed,
                    &mut last_sample_iterations,
                );
                precision_stop = target
                    .and_then(|t| monitor.observe(t, result.samples.last().unwrap(), iterations));
                if precision_stop.is_some() {
                    // Stop the workers before another (possibly slow) progress callback.
                    // This is a normal completion and must not set the sticky cancellation token.
                    break;
                }
            }
            if last_phase != phase
                || observed.duration_since(last_progress) >= Duration::from_millis(100)
            {
                let elapsed = if memory {
                    memory_progress_seconds(times.start, measurement_start, observed, options)
                } else {
                    observed.duration_since(times.start).as_secs_f64()
                };
                last_fraction = (elapsed / total_seconds).min(1.0);
                on_progress(Progress {
                    phase,
                    workers: count as u32,
                    fraction: last_fraction,
                    phase_elapsed_seconds: phase_elapsed.min(phase_duration.as_secs_f64()),
                    phase_duration_seconds: if warmup {
                        phase_duration.as_secs_f64()
                    } else {
                        result.measurement_seconds
                    },
                    iterations,
                });
                last_phase = phase;
                last_progress = observed;
            }
        }
        let (done, remaining) = if memory {
            let (remaining, abandoned) = memory_poll(
                window_start,
                || warmup && workers.handles.iter().any(JoinHandle::is_finished),
                options.measurement,
                Instant::now,
            );
            (remaining.is_zero() || abandoned, remaining)
        } else if let Some(end) = times.end {
            (now >= end, end.saturating_duration_since(Instant::now()))
        } else {
            (false, POLL_INTERVAL)
        };
        if cancellation.is_cancelled() || done || stop.load(Ordering::Relaxed) {
            break;
        }
        thread::sleep(POLL_INTERVAL.min(remaining));
    }
    stop.store(true, Ordering::Relaxed);
    let mut panicked = false;
    for handle in workers.handles.drain(..) {
        panicked |= handle.join().is_err();
    }
    collect_counters(&mut result, &counters);
    let cancelled_at = cancellation.requested_at();
    if (memory || target.is_some()) && !panicked && precision_stop.is_none() {
        close_measured_window(
            &mut result,
            window_start(),
            options.measurement,
            cancelled_at,
        );
    }
    finish_window(&mut result, target.is_some(), precision_stop);
    finish_result(&mut result, panicked, cancelled_at.is_some());
    on_progress(Progress {
        phase: match result.status {
            Status::Completed => Phase::Completed,
            Status::Cancelled => Phase::Cancelled,
            Status::Failed => Phase::Failed,
        },
        workers: count as u32,
        fraction: if result.status == Status::Completed {
            1.0
        } else if memory || target.is_some() {
            let elapsed = if result.elapsed_seconds > 0.0 {
                options.warmup.as_secs_f64() + result.elapsed_seconds
            } else {
                cancelled_at
                    .unwrap_or_else(Instant::now)
                    .saturating_duration_since(times.start)
                    .min(options.warmup)
                    .as_secs_f64()
            };
            (elapsed / total_seconds).clamp(last_fraction, 1.0)
        } else {
            (Instant::now().duration_since(start).as_secs_f64() / total_seconds).min(1.0)
        },
        phase_elapsed_seconds: result.elapsed_seconds,
        phase_duration_seconds: result.measurement_seconds,
        iterations: result.iterations,
    });
    result
}

fn release(gate: &(std::sync::Mutex<bool>, std::sync::Condvar)) {
    *gate.0.lock().unwrap() = true;
    gate.1.notify_all();
}

fn collect_counters(result: &mut BenchmarkResult, counters: &[Arc<Counters>]) {
    result.iterations = sum(counters, false);
    result.elapsed_seconds = counters
        .iter()
        .map(|c| c.finish_ns.load(Ordering::Relaxed))
        .max()
        .unwrap_or(0) as f64
        / 1e9;
    result.checksum = counters
        .iter()
        .fold(0, |value, c| value ^ c.checksum.load(Ordering::Relaxed));
}

fn sum(counters: &[Arc<Counters>], warmup: bool) -> u64 {
    counters
        .iter()
        .map(|counter| {
            if warmup {
                counter.warmup.load(Ordering::Relaxed)
            } else {
                counter.measurement.load(Ordering::Relaxed)
            }
        })
        .sum()
}

fn append_sample(
    samples: &mut Vec<Sample>,
    elapsed: f64,
    iterations: u64,
    last_elapsed: &mut f64,
    last_iterations: &mut u64,
) {
    let duration = elapsed - *last_elapsed;
    if duration <= 0.0 {
        return;
    }
    let completed = iterations.saturating_sub(*last_iterations);
    samples.push(Sample {
        elapsed_seconds: elapsed,
        duration_seconds: duration,
        iterations: completed,
        iterations_per_second: completed as f64 / duration,
    });
    *last_elapsed = elapsed;
    *last_iterations = iterations;
}

fn finish_window(result: &mut BenchmarkResult, auto: bool, accepted: Option<auto::AcceptedWindow>) {
    if let Some(window) = accepted {
        result.iterations = window.iterations;
        result.elapsed_seconds = window.elapsed_seconds;
        result.variation_percent = Some(window.variation_percent);
        return;
    }
    let merge_short_tail = result.benchmark.is_memory() || auto;
    // A worker can finish between the coordinator's clock read and counter
    // snapshot during cancellation. Rebuild any tail extending past its actual
    // finish time, keeping samples consistent with the final measurement.
    while result.samples.last().is_some_and(|sample| {
        sample.elapsed_seconds >= result.elapsed_seconds
            || (merge_short_tail
                && !memory_sample_is_full(sample.elapsed_seconds, result.elapsed_seconds))
    }) {
        result.samples.pop();
    }
    let mut last_elapsed = result
        .samples
        .last()
        .map_or(0.0, |sample| sample.elapsed_seconds);
    let mut last_iterations = result.samples.iter().map(|sample| sample.iterations).sum();
    append_sample(
        &mut result.samples,
        result.elapsed_seconds,
        result.iterations,
        &mut last_elapsed,
        &mut last_iterations,
    );
}

fn finish_result(result: &mut BenchmarkResult, panicked: bool, cancelled: bool) {
    let accepted_variation = result.variation_percent.take();
    if panicked {
        result.reason = "a benchmark worker panicked".into();
    } else if cancelled {
        result.status = Status::Cancelled;
        result.reason = "cancelled".into();
    } else if result.iterations == 0 || result.elapsed_seconds == 0.0 {
        result.reason = "measurement window was too short to complete any work".into();
    } else {
        result.status = Status::Completed;
        let rate = result.iterations as f64 / result.elapsed_seconds;
        let score = match result.benchmark {
            Benchmark::SingleCore | Benchmark::MultiCore => rate,
            Benchmark::MemoryBandwidth => rate * memory::BYTES_PER_ITERATION as f64 / 1e9,
            Benchmark::MemoryLatency => 1e9 / (rate * memory::ACCESSES_PER_ITERATION as f64),
        };
        result.score = Some(score);
        result.pi_equivalent = Some(pi_equivalent(result.benchmark, score));
        if result.samples.len() >= 2 {
            let variation_percent = accepted_variation.unwrap_or_else(|| {
                let variance = rate_variance(&result.samples, rate, result.elapsed_seconds);
                variance.sqrt() / rate * 100.0
            });
            result.variation_percent = Some(variation_percent);
            result.unstable = variation_percent > 10.0;
        }
    }
}

fn rate_variance(samples: &[Sample], rate: f64, elapsed: f64) -> f64 {
    samples
        .iter()
        .map(|sample| sample.duration_seconds * (sample.iterations_per_second - rate).powi(2))
        .sum::<f64>()
        / elapsed
}

fn pi_equivalent(benchmark: Benchmark, score: f64) -> f64 {
    let reference = benchmark.reference_score();
    match benchmark {
        Benchmark::MemoryLatency => reference / score,
        _ => score / reference,
    }
}

#[cfg(test)]
#[path = "runtime_tests.rs"]
mod tests;

#[cfg(test)]
mod reference_tests;

#[cfg(test)]
mod suite_tests;
