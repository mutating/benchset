//! Precision-controlled measurement using the coordinator's existing rate samples.
use crate::{
    run_suite, run_with, AggregatedScores, Benchmark, BenchmarkResult, Cancellation, Options,
    Progress, RunOptions, Sample, Status, System, DEFAULT_AUTO_MAX_SECONDS,
    DEFAULT_CONFIDENCE_PERCENT, DEFAULT_MAX_DEVIATION_PERCENT,
};
use std::sync::Arc;
use std::time::Duration;

const CHECK_INTERVAL: usize = 5;

/// Reporting a rejected request must not raise FE_INEXACT. Even 100 ms
/// needs rounding, so convert the exact nanosecond count using integers.
pub(crate) fn diagnostic_seconds(duration: Duration) -> f64 {
    let nanos = duration.as_nanos();
    if nanos == 0 {
        return 0.0;
    }
    // Normalize before division, retaining a sticky bit for a nonzero remainder.
    // The quotient has at least 98 bits, well above the 53 required by f64.
    let scale = nanos.leading_zeros();
    let scaled = nanos << scale;
    let seconds = (scaled / 1_000_000_000) | u128::from(scaled % 1_000_000_000 != 0);
    let shift = 128 - seconds.leading_zeros() - 53;
    // Round to nearest, ties to even. Include the implicit leading one
    // in the addition so a carry increments the exponent automatically.
    let bias = (1 << (shift - 1)) - 1 + ((seconds >> shift) & 1);
    let significand = (seconds + bias) >> shift;
    let exponent = 1023 + 52 + shift - scale - 1;
    f64::from_bits((u64::from(exponent) << 52) + significand as u64)
}

/// In automatic mode, warmup is opt-in and the deadline can be removed.
#[derive(Clone, Copy, Debug)]
pub struct AutoOptions {
    pub warmup: Duration,
    pub max_measurement: Option<Duration>,
    pub target: AutoTarget,
}

impl Default for AutoOptions {
    fn default() -> Self {
        Self {
            warmup: Duration::ZERO,
            max_measurement: Some(Duration::from_secs_f64(DEFAULT_AUTO_MAX_SECONDS)),
            target: AutoTarget::default(),
        }
    }
}

impl AutoOptions {
    pub(crate) fn windows(self) -> Options {
        Options {
            warmup: self.warmup,
            measurement: self.max_measurement.unwrap_or(Duration::MAX),
        }
    }
}

/// Requested relative precision and simultaneous confidence, both in percent.
#[repr(C)]
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct AutoTarget {
    pub max_deviation_percent: f64,
    pub confidence_percent: f64,
}

impl Default for AutoTarget {
    fn default() -> Self {
        Self {
            max_deviation_percent: DEFAULT_MAX_DEVIATION_PERCENT,
            confidence_percent: DEFAULT_CONFIDENCE_PERCENT,
        }
    }
}

impl AutoTarget {
    pub(crate) fn error(self) -> u32 {
        // Positive IEEE doubles sort by their bits. Use only integer comparisons
        // so even speculative execution cannot raise FE_INVALID on signaling NaNs.
        let percentages = 1..100.0_f64.to_bits();
        if !percentages.contains(&self.max_deviation_percent.to_bits()) {
            4
        } else if !percentages.contains(&self.confidence_percent.to_bits()) {
            5
        } else {
            0
        }
    }

    pub(crate) fn validation_error(self) -> Option<&'static str> {
        match self.error() {
            4 => Some("max_deviation_percent must be finite and strictly between 0 and 100"),
            5 => Some("confidence_percent must be finite and strictly between 0 and 100"),
            _ => None,
        }
    }

    fn met(self, n: usize, variation_percent: f64, at_limit: bool) -> bool {
        if n < CHECK_INTERVAL {
            return false;
        }
        // Spend alpha / (k * (k+1)) at look k. The sum over all looks is alpha.
        // A deadline can change the last sample after a previous unsuccessful look.
        let k = if at_limit {
            n / CHECK_INTERVAL + 1
        } else {
            n.div_ceil(CHECK_INTERVAL)
        } as f64;
        let alpha = (100.0 - self.confidence_percent) / (100.0 * k * (k + 1.0));
        let df = (n - 1) as f64;
        // P(|T| >= t) <= (1+t²/df)^(-df/2). The df factor in the squared
        // critical value cancels the one in SE² = weighted variance / df.
        let relative_width = variation_percent / 100.0 * (-2.0 * alpha.ln() / df).exp_m1().sqrt();
        // Cover the reciprocal transformation for latency as well as throughput.
        relative_width * (100.0 + self.max_deviation_percent) <= self.max_deviation_percent
    }
}

/// Weighted Welford update. Each new observation costs constant time even
/// when an open-ended run has accumulated a long sample history.
#[derive(Default)]
pub(crate) struct Monitor {
    count: usize,
    mean: f64,
    squared_deviations: f64,
}

impl Monitor {
    pub(crate) fn observe(
        &mut self,
        target: AutoTarget,
        sample: &Sample,
        iterations: u64,
    ) -> Option<AcceptedWindow> {
        let rate = iterations as f64 / sample.elapsed_seconds;
        self.count += 1;
        self.squared_deviations += sample.duration_seconds
            * (sample.iterations_per_second - self.mean)
            * (sample.iterations_per_second - rate);
        self.mean = rate;
        if self.count % CHECK_INTERVAL != 0 || iterations == 0 {
            return None;
        }
        let variation = (self.squared_deviations / sample.elapsed_seconds).sqrt() / rate * 100.0;
        target
            .met(self.count, variation, false)
            .then_some(AcceptedWindow {
                elapsed_seconds: sample.elapsed_seconds,
                iterations,
                variation_percent: variation,
            })
    }
}

/// Stop time and published work belong to the same observation. Later worker
/// completions must not extend one side of the ratio after the decision.
pub(crate) struct AcceptedWindow {
    pub(crate) elapsed_seconds: f64,
    pub(crate) iterations: u64,
    pub(crate) variation_percent: f64,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum MeasurementMode {
    Fixed(f64),
    Auto,
}

/// Timing policy for one result, including failed and cancelled attempts.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Measurement {
    pub mode: MeasurementMode,
    pub max_deviation_percent: Option<f64>,
    pub confidence_percent: Option<f64>,
    /// Only completed automatic runs have a precision verdict.
    pub target_met: Option<bool>,
}

impl Measurement {
    pub(crate) fn for_result(result: &BenchmarkResult, target: Option<AutoTarget>) -> Self {
        Self {
            mode: if target.is_some() {
                MeasurementMode::Auto
            } else {
                MeasurementMode::Fixed(result.measurement_seconds)
            },
            max_deviation_percent: target.map(|t| t.max_deviation_percent),
            confidence_percent: target.map(|t| t.confidence_percent),
            target_met: target
                .filter(|_| result.status == Status::Completed)
                .map(|t| {
                    // A deadline can merge a short tail into the preceding sample.
                    // FFI preserves the requested float, but the coordinator
                    // uses a Duration rounded to the nearest nanosecond.
                    let at_limit = result.measurement_seconds > 0.0
                        && Duration::try_from_secs_f64(result.measurement_seconds)
                            .is_ok_and(|limit| result.elapsed_seconds >= limit.as_secs_f64());
                    t.met(
                        result.samples.len(),
                        result.variation_percent.unwrap_or(0.0),
                        at_limit,
                    )
                }),
        }
    }
}

impl From<&BenchmarkResult> for Measurement {
    fn from(result: &BenchmarkResult) -> Self {
        Self::for_result(result, None)
    }
}

/// Explicit access to the payload prevents implicit loss of the automatic policy.
#[derive(Clone, Debug)]
pub struct AutoResult {
    pub result: BenchmarkResult,
    pub measurement: Measurement,
}

impl From<&AutoResult> for Measurement {
    fn from(result: &AutoResult) -> Self {
        result.measurement
    }
}

impl AutoResult {
    fn new(result: BenchmarkResult, target: AutoTarget) -> Self {
        Self {
            measurement: Measurement::for_result(&result, Some(target)),
            result,
        }
    }
}

#[derive(Clone, Debug)]
pub struct AutoSuiteResult {
    pub results: Vec<AutoResult>,
    pub aggregated_scores: AggregatedScores,
}

pub(crate) fn automatic(
    benchmark: Benchmark,
    options: AutoOptions,
    cancellation: &Cancellation,
    on_progress: &mut dyn FnMut(Progress),
) -> BenchmarkResult {
    run_with(
        benchmark,
        RunOptions::Auto(options),
        cancellation,
        on_progress,
        Arc::new(System),
    )
}

/// Measure until the precision target is met or the optional deadline elapses.
pub fn run_auto(
    benchmark: Benchmark,
    options: AutoOptions,
    cancellation: &Cancellation,
    mut on_progress: impl FnMut(Progress),
) -> AutoResult {
    AutoResult::new(
        automatic(benchmark, options, cancellation, &mut on_progress),
        options.target,
    )
}

/// Run the CPU suite with an independent stopping decision for each benchmark.
pub fn run_all_auto(
    options: AutoOptions,
    cancellation: &Cancellation,
    mut on_progress: impl FnMut(Benchmark, Progress),
) -> AutoSuiteResult {
    let suite = run_suite(|benchmark| {
        automatic(benchmark, options, cancellation, &mut |progress| {
            on_progress(benchmark, progress)
        })
    });
    AutoSuiteResult {
        results: suite
            .results
            .into_iter()
            .map(|r| AutoResult::new(r, options.target))
            .collect(),
        aggregated_scores: suite.aggregated_scores,
    }
}

#[cfg(test)]
#[path = "auto_tests.rs"]
mod tests;
