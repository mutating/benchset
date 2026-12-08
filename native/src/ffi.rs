#![deny(unsafe_op_in_unsafe_fn)]

use crate::{
    run, Benchmark, BenchmarkResult, Cancellation, Options, Progress, ReferenceRun, Status,
    DEFAULT_MEASUREMENT_SECONDS, DEFAULT_WARMUP_SECONDS, PI_MEMORY_REFERENCE_RUN,
    PI_REFERENCE_MACHINE, PI_REFERENCE_RUN,
};
use std::ffi::{c_char, c_void, CString};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::ptr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

const ABI_VERSION: u32 = 1;

#[path = "suite_ffi.rs"]
mod suite;

#[path = "aggregation_ffi.rs"]
mod aggregation;

#[path = "config_ffi.rs"]
mod config;

#[repr(C)]
#[derive(Clone, Copy)]
pub struct Config {
    pub abi_version: u32,
    pub struct_size: u32,
    pub benchmark: u32,
    pub reserved: u32,
    pub warmup_seconds: f64,
    pub measurement_seconds: f64,
}

#[repr(C)]
pub struct CProgress {
    pub phase: u32,
    pub workers: u32,
    pub fraction: f64,
    pub phase_elapsed_seconds: f64,
    pub phase_duration_seconds: f64,
    pub iterations: u64,
}

#[repr(C)]
#[derive(Clone, Copy)]
#[cfg_attr(test, derive(Default))]
pub struct CResult {
    pub abi_version: u32,
    pub status: u32,
    pub benchmark: u32,
    pub workers: u32,
    pub score: f64,
    pub warmup_seconds: f64,
    pub measurement_seconds: f64,
    pub elapsed_seconds: f64,
    pub variation_percent: f64,
    pub iterations: u64,
    pub checksum: u64,
    pub sample_count: u64,
    pub unstable: u32,
    pub has_variation: u32,
}

/// The original 88-byte result prefix stays binary-compatible.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct CResultV2 {
    pub base: CResult,
    pub pi_equivalent: f64,
    pub has_pi_equivalent: u32,
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct CResultV3 {
    pub base: CResultV2,
    pub reference_machine: *const CReferenceMachine,
    pub reference_run: *const CReferenceRun,
}

#[repr(C)]
pub struct CResultV4 {
    pub base: CResultV3,
    pub docs: *const config::CBenchmarkDocs,
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct CReferenceMachine {
    pub name: *const c_char,
    pub short_name: *const c_char,
    pub os_name: *const c_char,
    pub os_version: *const c_char,
    pub cpu_architecture: *const c_char,
    pub memory_bytes: u64,
    pub cpu_cores: u32,
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct CReferenceRun {
    pub started_at_unix_seconds: f64,
    pub start_temperature_c: f64,
    pub end_temperature_c: f64,
    pub warmup_seconds: f64,
    pub result_count: u64,
}

#[repr(C)]
pub struct CReferenceBenchmarkResult {
    pub benchmark: *const c_char,
    pub score: f64,
}

struct ReferenceView {
    run: CReferenceRun,
    results: Vec<(CString, f64)>,
}

impl ReferenceView {
    fn new(reference: &ReferenceRun) -> Self {
        Self {
            run: CReferenceRun {
                started_at_unix_seconds: reference.started_at_unix_seconds,
                start_temperature_c: reference.start_temperature_c,
                end_temperature_c: reference.end_temperature_c,
                warmup_seconds: reference.warmup_seconds,
                result_count: reference.results.len() as u64,
            },
            results: reference
                .results
                .iter()
                .map(|value| {
                    (
                        CString::new(value.benchmark).expect("reference names contain no NUL"),
                        value.score,
                    )
                })
                .collect(),
        }
    }
}

struct ReferenceViews {
    machine: CReferenceMachine,
    cpu: ReferenceView,
    memory: ReferenceView,
}

// SAFETY: The machine pointers borrow immutable strings in STRINGS for the library's
// lifetime. The views are initialized once and exposed only through const pointers.
unsafe impl Send for ReferenceViews {}
unsafe impl Sync for ReferenceViews {}

fn reference_views() -> &'static ReferenceViews {
    static STRINGS: OnceLock<[CString; 5]> = OnceLock::new();
    static VIEWS: OnceLock<ReferenceViews> = OnceLock::new();
    VIEWS.get_or_init(|| {
        let strings = STRINGS.get_or_init(|| {
            [
                PI_REFERENCE_MACHINE.name,
                PI_REFERENCE_MACHINE.short_name,
                PI_REFERENCE_MACHINE.os_name,
                PI_REFERENCE_MACHINE.os_version,
                PI_REFERENCE_MACHINE.cpu_architecture,
            ]
            .map(|value| CString::new(value).expect("reference strings contain no NUL"))
        });
        ReferenceViews {
            machine: CReferenceMachine {
                name: strings[0].as_ptr(),
                short_name: strings[1].as_ptr(),
                os_name: strings[2].as_ptr(),
                os_version: strings[3].as_ptr(),
                cpu_architecture: strings[4].as_ptr(),
                memory_bytes: PI_REFERENCE_MACHINE.memory_bytes,
                cpu_cores: PI_REFERENCE_MACHINE.cpu_cores,
            },
            cpu: ReferenceView::new(&PI_REFERENCE_RUN),
            memory: ReferenceView::new(&PI_MEMORY_REFERENCE_RUN),
        }
    })
}

fn reference_view(benchmark: Benchmark) -> &'static ReferenceView {
    let views = reference_views();
    match benchmark {
        Benchmark::SingleCore | Benchmark::MultiCore => &views.cpu,
        Benchmark::MemoryBandwidth | Benchmark::MemoryLatency => &views.memory,
    }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_reference_machine(out: *mut CReferenceMachine, size: u32) -> i32 {
    if out.is_null() || size as usize != std::mem::size_of::<CReferenceMachine>() {
        return 0;
    }
    let machine = reference_views().machine;
    unsafe { out.write(machine) };
    1
}

#[no_mangle]
pub unsafe extern "C" fn benchset_reference_run(out: *mut CReferenceRun, size: u32) -> i32 {
    unsafe { benchset_reference_run_for(Benchmark::SingleCore as u32, out, size) }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_reference_run_for(
    benchmark: u32,
    out: *mut CReferenceRun,
    size: u32,
) -> i32 {
    if out.is_null() || size as usize != std::mem::size_of::<CReferenceRun>() {
        return 0;
    }
    let Some(benchmark) = Benchmark::from_id(benchmark) else {
        return 0;
    };
    unsafe { out.write(reference_view(benchmark).run) };
    1
}

#[no_mangle]
pub unsafe extern "C" fn benchset_reference_result(
    index: u64,
    out: *mut CReferenceBenchmarkResult,
    size: u32,
) -> i32 {
    unsafe { benchset_reference_result_for(Benchmark::SingleCore as u32, index, out, size) }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_reference_result_for(
    benchmark: u32,
    index: u64,
    out: *mut CReferenceBenchmarkResult,
    size: u32,
) -> i32 {
    if out.is_null() || size as usize != std::mem::size_of::<CReferenceBenchmarkResult>() {
        return 0;
    }
    let (Some(benchmark), Ok(index)) = (Benchmark::from_id(benchmark), usize::try_from(index))
    else {
        return 0;
    };
    let Some((name, score)) = reference_view(benchmark).results.get(index) else {
        return 0;
    };
    let result = CReferenceBenchmarkResult {
        benchmark: name.as_ptr(),
        score: *score,
    };
    unsafe { out.write(result) };
    1
}

#[repr(C)]
#[cfg_attr(test, derive(Default))]
pub struct CSample {
    pub elapsed_seconds: f64,
    pub duration_seconds: f64,
    pub iterations: u64,
    pub iterations_per_second: f64,
}

struct Stored {
    result: BenchmarkResult,
    reason: CString,
    workload: Option<Benchmark>,
}

pub struct Handle {
    cancellation: Cancellation,
    used: AtomicBool,
    result: Mutex<Option<Stored>>,
}

pub type Callback = Option<unsafe extern "C" fn(*const CProgress, *mut c_void)>;

#[no_mangle]
pub extern "C" fn benchset_abi_version() -> u32 {
    ABI_VERSION
}

#[no_mangle]
pub extern "C" fn benchset_version() -> *const c_char {
    concat!(env!("CARGO_PKG_VERSION"), "\0").as_ptr().cast()
}

pub type DoubleReader = Option<unsafe extern "C" fn(*mut c_void) -> f64>;

/// Copy one caller-converted double without floating arithmetic or classification.
#[no_mangle]
pub unsafe extern "C" fn benchset_copy_double(
    reader: DoubleReader,
    user: *mut c_void,
    out: *mut f64,
) -> i32 {
    let Some(reader) = reader.filter(|_| !out.is_null()) else {
        return 0;
    };
    let value = unsafe { reader(user) };
    unsafe { out.write(value) };
    1
}

#[no_mangle]
pub unsafe extern "C" fn benchset_default_config(out: *mut Config) -> i32 {
    if out.is_null() {
        return 0;
    }
    let config = Config {
        abi_version: ABI_VERSION,
        struct_size: std::mem::size_of::<Config>() as u32,
        benchmark: 1,
        reserved: 0,
        warmup_seconds: DEFAULT_WARMUP_SECONDS,
        measurement_seconds: DEFAULT_MEASUREMENT_SECONDS,
    };
    unsafe { out.write(config) };
    1
}

#[no_mangle]
pub extern "C" fn benchset_create() -> *mut Handle {
    create_handle(&mut || Handle {
        cancellation: Cancellation::default(),
        used: AtomicBool::new(false),
        result: Mutex::new(None),
    })
}

fn create_handle(factory: &mut dyn FnMut() -> Handle) -> *mut Handle {
    catch_unwind(AssertUnwindSafe(|| Box::into_raw(Box::new(factory())))).unwrap_or(ptr::null_mut())
}

/// The caller must keep the handle, callback and user data alive until run returns.
#[no_mangle]
pub unsafe extern "C" fn benchset_run(
    handle: *mut Handle,
    config: *const Config,
    callback: Callback,
    user: *mut c_void,
) -> u32 {
    let runner: &mut RustRunner<'_> = &mut |b, o, c, p| run(b, o, c, p);
    unsafe { execute_ffi(handle, config, callback, user, runner) }
}

type RustRunner<'a> =
    dyn FnMut(Benchmark, Options, &Cancellation, &mut dyn FnMut(Progress)) -> BenchmarkResult + 'a;

type ConfigSnapshot = Result<Config, &'static str>;

fn check_config_prefix(abi_version: u32, size: impl FnOnce() -> u32) -> Result<(), &'static str> {
    if abi_version == ABI_VERSION && size() == std::mem::size_of::<Config>() as u32 {
        Ok(())
    } else {
        Err("incompatible C ABI/config size")
    }
}

unsafe fn read_config(config: *const Config) -> ConfigSnapshot {
    if config.is_null() {
        return Err("config is null");
    }
    // Read the ABI and size before assuming the rest of Config is readable.
    let abi_version = unsafe { ptr::addr_of!((*config).abi_version).read() };
    check_config_prefix(abi_version, || unsafe {
        ptr::addr_of!((*config).struct_size).read()
    })?;
    Ok(unsafe { config.read() })
}

fn c_progress(progress: Progress) -> CProgress {
    CProgress {
        phase: progress.phase as u32,
        workers: progress.workers,
        fraction: progress.fraction,
        phase_elapsed_seconds: progress.phase_elapsed_seconds,
        phase_duration_seconds: progress.phase_duration_seconds,
        iterations: progress.iterations,
    }
}

unsafe fn execute_ffi(
    handle: *mut Handle,
    config: *const Config,
    callback: Callback,
    user: *mut c_void,
    runner: &mut RustRunner<'_>,
) -> u32 {
    let Some(handle) = (unsafe { handle.as_ref() }) else {
        return Status::Failed as u32;
    };
    execute(
        handle,
        None,
        &mut || unsafe { read_config(config) },
        &mut |progress| {
            if let Some(callback) = callback {
                let progress = c_progress(progress);
                unsafe { callback(&progress, user) };
            }
        },
        runner,
    )
}

fn execute(
    handle: &Handle,
    mut workload: Option<Benchmark>,
    snapshot: &mut dyn FnMut() -> ConfigSnapshot,
    notify: &mut dyn FnMut(Progress),
    runner: &mut RustRunner<'_>,
) -> u32 {
    if handle.used.swap(true, Ordering::AcqRel) {
        return Status::Failed as u32;
    }
    let mut benchmark = Benchmark::SingleCore;
    let mut options = Options::default();
    let mut requested = None;
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        let config = snapshot()?;
        requested = Some((config.warmup_seconds, config.measurement_seconds));
        benchmark = Benchmark::from_id(config.benchmark).ok_or("unknown benchmark")?;
        workload = Some(benchmark);
        if config.reserved != 0 {
            return Err("reserved config field must be zero");
        }
        let durations =
            (self::config::duration_error(config.warmup_seconds, config.measurement_seconds) == 0)
                .then(|| {
                    (
                        Duration::try_from_secs_f64(config.warmup_seconds),
                        Duration::try_from_secs_f64(config.measurement_seconds),
                    )
                });
        options = match durations {
            Some((Ok(warmup), Ok(measurement))) => Options {
                warmup,
                measurement,
            },
            _ => return Err("durations must be finite: warmup >= 0, measurement > 0"),
        };
        Ok(runner(benchmark, options, &handle.cancellation, notify))
    }));
    let mut result = outcome
        .unwrap_or(Err("native benchmark panicked"))
        .unwrap_or_else(|reason| BenchmarkResult::failed(benchmark, options, reason.into()));
    if let Some((warmup, measurement)) = requested {
        result.warmup_seconds = warmup;
        result.measurement_seconds = measurement;
    }
    let status = result.status as u32;
    let reason = CString::new(result.reason.replace('\0', " ")).expect("NUL bytes were replaced");
    *handle.result.lock().unwrap_or_else(|e| e.into_inner()) = Some(Stored {
        result,
        reason,
        workload,
    });
    status
}

#[no_mangle]
pub unsafe extern "C" fn benchset_cancel(handle: *mut Handle) {
    if let Some(handle) = unsafe { handle.as_ref() } {
        handle.cancellation.cancel();
    }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_result(handle: *const Handle, out: *mut CResult) -> i32 {
    if handle.is_null() || out.is_null() {
        return 0;
    }
    let handle = unsafe { &*handle };
    let stored = handle.result.lock().unwrap_or_else(|e| e.into_inner());
    let result = match &*stored {
        Some(stored) => legacy_result(&stored.result),
        None => return 0,
    };
    unsafe { out.write(result) };
    1
}

fn legacy_result(result: &BenchmarkResult) -> CResult {
    CResult {
        abi_version: ABI_VERSION,
        status: result.status as u32,
        benchmark: result.benchmark as u32,
        workers: result.workers,
        score: result.score.unwrap_or(0.0),
        warmup_seconds: result.warmup_seconds,
        measurement_seconds: result.measurement_seconds,
        elapsed_seconds: result.elapsed_seconds,
        variation_percent: result.variation_percent.unwrap_or(0.0),
        iterations: result.iterations,
        checksum: result.checksum,
        sample_count: result.samples.len() as u64,
        unstable: u32::from(result.unstable),
        has_variation: u32::from(result.variation_percent.is_some()),
    }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_result_v2(
    handle: *const Handle,
    out: *mut CResultV2,
    size: u32,
) -> i32 {
    if handle.is_null() || out.is_null() || size as usize != std::mem::size_of::<CResultV2>() {
        return 0;
    }
    let handle = unsafe { &*handle };
    let stored = handle.result.lock().unwrap_or_else(|e| e.into_inner());
    let result = match &*stored {
        Some(stored) => extended_result(&stored.result),
        None => return 0,
    };
    unsafe { out.write(result) };
    1
}

fn extended_result(result: &BenchmarkResult) -> CResultV2 {
    CResultV2 {
        base: legacy_result(result),
        pi_equivalent: result.pi_equivalent.unwrap_or(0.0),
        has_pi_equivalent: u32::from(result.pi_equivalent.is_some()),
    }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_result_v3(
    handle: *const Handle,
    out: *mut CResultV3,
    size: u32,
) -> i32 {
    unsafe { copy_result_view(handle, out, size, |stored| linked_result(&stored.result)) }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_result_v4(
    handle: *const Handle,
    out: *mut CResultV4,
    size: u32,
) -> i32 {
    unsafe {
        copy_result_view(handle, out, size, |stored| {
            documented_result(linked_result(&stored.result), stored.workload)
        })
    }
}

unsafe fn copy_result_view<T>(
    handle: *const Handle,
    out: *mut T,
    size: u32,
    view: impl FnOnce(&Stored) -> T,
) -> i32 {
    if handle.is_null() || out.is_null() || size as usize != std::mem::size_of::<T>() {
        return 0;
    }
    let handle = unsafe { &*handle };
    let stored = handle.result.lock().unwrap_or_else(|e| e.into_inner());
    let result = match &*stored {
        Some(stored) => view(stored),
        None => return 0,
    };
    unsafe { out.write(result) };
    1
}

fn documented_result(mut base: CResultV3, workload: Option<Benchmark>) -> CResultV4 {
    let docs = workload.map_or(ptr::null(), |benchmark| {
        // An unreadable config retains the historical fallback in legacy views.
        base.base.base.benchmark = benchmark as u32;
        base.reference_run = &reference_view(benchmark).run;
        config::benchmark_docs(benchmark as u32)
    });
    CResultV4 { base, docs }
}

fn linked_result(result: &BenchmarkResult) -> CResultV3 {
    let views = reference_views();
    CResultV3 {
        base: extended_result(result),
        reference_machine: &views.machine,
        reference_run: &reference_view(result.benchmark).run,
    }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_sample(
    handle: *const Handle,
    index: u64,
    out: *mut CSample,
) -> i32 {
    if handle.is_null() || out.is_null() {
        return 0;
    }
    let handle = unsafe { &*handle };
    let stored = handle.result.lock().unwrap_or_else(|e| e.into_inner());
    let Some(sample) = stored
        .as_ref()
        .and_then(|stored| stored.result.samples.get(index as usize))
    else {
        return 0;
    };
    let value = CSample {
        elapsed_seconds: sample.elapsed_seconds,
        duration_seconds: sample.duration_seconds,
        iterations: sample.iterations,
        iterations_per_second: sample.iterations_per_second,
    };
    unsafe { out.write(value) };
    1
}

#[no_mangle]
pub unsafe extern "C" fn benchset_reason(handle: *const Handle) -> *const c_char {
    if handle.is_null() {
        return ptr::null();
    }
    let handle = unsafe { &*handle };
    let stored = handle.result.lock().unwrap_or_else(|e| e.into_inner());
    match &*stored {
        Some(stored) => stored.reason.as_ptr(),
        None => ptr::null(),
    }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_free(handle: *mut Handle) {
    if !handle.is_null() {
        let handle = unsafe { Box::from_raw(handle) };
        drop(handle);
    }
}

#[cfg(test)]
#[allow(unsafe_op_in_unsafe_fn)]
#[path = "ffi_tests.rs"]
mod tests;

#[cfg(test)]
#[allow(unsafe_op_in_unsafe_fn)]
#[path = "ffi_reference_tests.rs"]
mod reference_tests;
