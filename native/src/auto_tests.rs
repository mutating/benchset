use super::*;
use crate::{tests::TEST_LOCK, Phase, BENCHMARKS};

fn samples(rates: &[u64]) -> Vec<Sample> {
    rates
        .iter()
        .enumerate()
        .map(|(i, &iterations)| Sample {
            elapsed_seconds: (i + 1) as f64,
            duration_seconds: 1.0,
            iterations,
            iterations_per_second: iterations as f64,
        })
        .collect()
}

fn should_stop(target: AutoTarget, samples: &[Sample]) -> bool {
    let mut monitor = Monitor::default();
    let mut total = 0;
    let mut elapsed = 0.0;
    let mut stop = false;
    for sample in samples {
        total += sample.iterations;
        elapsed += sample.duration_seconds;
        let mut sample = sample.clone();
        sample.elapsed_seconds = elapsed;
        stop = monitor.observe(target, &sample, total).is_some();
    }
    stop
}

/// Synthetic rates rule out stopping on no work, an incomplete group or just the last quiet group.
/// The same noisy prefix must eventually allow a sufficiently long, steady run to stop.
#[test]
fn precision_uses_positive_work_a_minimum_sample_count_and_all_observations() {
    let target = AutoTarget::default();
    assert!(!target.met(4, 0.0, true));
    assert!(!should_stop(target, &samples(&[0; 5])));
    assert!(should_stop(target, &samples(&[100; 5])));
    assert!(!should_stop(target, &samples(&[100; 6])));
    assert!(target.met(6, 0.0, true));
    let mut noisy = vec![50, 150, 50, 150, 100];
    assert!(!should_stop(target, &samples(&noisy)));
    noisy.extend([100; 5]);
    assert!(!should_stop(target, &samples(&noisy)));
    noisy.extend([100; 90]);
    assert!(should_stop(target, &samples(&noisy)));
}

/// Replay the worked example around its analytic cutoff. Change one parameter at a time
/// to distinguish confidence, precision, repeated-look correction and duration weighting.
#[test]
fn simultaneous_intervals_respond_to_both_requested_percentages_and_duration_weights() {
    let target = AutoTarget::default();
    let data = samples(&[98, 99, 100, 101, 102]);
    // Rate 100, weighted variance 2. First look alpha = .025,
    // half-width sqrt(2 * (sqrt(40)-1)) = 3.2633, relative bound 3.374%.
    assert!(should_stop(target, &data));
    // At the cap a recheck of five samples gets a separate allocation.
    assert!(!AutoTarget {
        max_deviation_percent: 3.38,
        ..target
    }
    .met(5, 2.0_f64.sqrt(), true));
    for (deviation, confidence, expected) in [
        (3.38, 95.0, true),
        (3.37, 95.0, false),
        (5.0, 99.9, false),
        (3.0, 90.0, true),
    ] {
        let target = AutoTarget {
            max_deviation_percent: deviation,
            confidence_percent: confidence,
        };
        assert_eq!(should_stop(target, &data), expected);
    }
    let more = [data.as_slice(); 2].concat();
    // Second look spends .05 / 6, rather than reusing .025.
    let tight = AutoTarget {
        max_deviation_percent: 1.9,
        ..target
    };
    assert!(!should_stop(tight, &more));
    let mut weighted = data;
    weighted[2].duration_seconds = 5.0;
    weighted[2].iterations = 500;
    let tight = AutoTarget {
        max_deviation_percent: 3.0,
        ..target
    };
    assert!(should_stop(tight, &weighted));
    // The weighted bound is 2.493%. Dropping the duration factor gives
    // 2.141%, which would incorrectly accept this tighter target.
    assert!(!should_stop(
        AutoTarget {
            max_deviation_percent: 2.3,
            ..target
        },
        &weighted
    ));
}

/// Pin fixed and automatic defaults and both open boundaries of each target. A panicking
/// callback detects unexpected work before rejection, including on non-finite inputs.
#[test]
fn defaults_and_invalid_settings_are_described_before_workers_start() {
    let defaults = AutoOptions::default();
    assert_eq!(defaults.warmup, Duration::ZERO);
    assert_eq!(defaults.max_measurement, Some(Duration::from_secs(120)));
    assert_eq!(defaults.target.max_deviation_percent, 5.0);
    assert_eq!(defaults.target.confidence_percent, 95.0);
    let cancel = Cancellation::default();
    let fixed = BenchmarkResult::failed(Benchmark::SingleCore, Options::default(), String::new());
    assert_eq!(
        Measurement::from(&fixed),
        Measurement {
            mode: MeasurementMode::Fixed(60.0),
            max_deviation_percent: None,
            confidence_percent: None,
            target_met: None,
        }
    );
    for invalid in [
        0.0,
        -1.0,
        100.0,
        101.0,
        f64::NAN,
        f64::INFINITY,
        f64::NEG_INFINITY,
    ] {
        for deviation in [true, false] {
            let mut options = defaults;
            let name = if deviation {
                options.target.max_deviation_percent = invalid;
                "max_deviation_percent"
            } else {
                options.target.confidence_percent = invalid;
                "confidence_percent"
            };
            let r = run_auto(Benchmark::MultiCore, options, &cancel, |_| panic!());
            assert_eq!(r.result.status, Status::Failed);
            assert!(r.result.reason.starts_with(name));
            assert_eq!(Measurement::from(&r).mode, MeasurementMode::Auto);
            assert_eq!(r.measurement.target_met, None);
            assert_eq!(r.result.elapsed_seconds, 0.0);
        }
    }
    let zero = AutoOptions {
        max_measurement: Some(Duration::ZERO),
        ..defaults
    };
    assert_eq!(
        run_auto(Benchmark::SingleCore, zero, &cancel, |_| panic!())
            .result
            .status,
        Status::Failed
    );
}

/// Check integer conversion over the full Duration range against decimal parsing.
/// At 2^44 seconds adjacent doubles are 3,906,250 ns apart, so both even
/// and odd halfway cases can be expressed exactly in nanoseconds.
#[test]
fn diagnostic_windows_round_to_nearest_even() {
    for seconds in [0, 1, 120, 1 << 44, (1 << 53) + 1, u64::MAX] {
        for nanos in [
            0,
            1,
            1_953_124,
            1_953_125,
            1_953_126,
            5_859_375,
            999_999_999,
        ] {
            let expected: f64 = format!("{seconds}.{nanos:09}").parse().unwrap();
            assert_eq!(diagnostic_seconds(Duration::new(seconds, nanos)), expected);
        }
    }
}

fn record_suite(
    options: AutoOptions,
    cancel: &Cancellation,
    progress: &mut Vec<(Benchmark, Progress)>,
) -> AutoSuiteResult {
    run_all_auto(options, cancel, |b, p| progress.push((b, p)))
}

/// Invalid targets must preserve the caller's exception flags even when reporting
/// a fractional window. Seed a different flag to catch clearing the entire register.
#[cfg(all(
    any(target_os = "linux", target_os = "macos"),
    any(target_arch = "x86_64", target_arch = "aarch64")
))]
#[test]
fn invalid_rust_target_keeps_caller_flags() {
    extern "C" {
        fn feclearexcept(flags: i32) -> i32;
        fn feraiseexcept(flags: i32) -> i32;
        fn fetestexcept(flags: i32) -> i32;
    }
    // fenv.h uses different bit positions on the two supported architectures.
    let (all, div_by_zero) = if cfg!(target_arch = "aarch64") {
        (0x1f, 2)
    } else {
        (0x3d, 4)
    };
    let cancel = Cancellation::default();
    for suite in [false, true] {
        for limit in [Some(Duration::from_millis(100)), None] {
            let options = AutoOptions {
                warmup: Duration::from_millis(150),
                max_measurement: limit,
                target: AutoTarget {
                    confidence_percent: f64::NAN,
                    ..AutoTarget::default()
                },
            };
            unsafe {
                assert_eq!(feclearexcept(all), 0);
                assert_eq!(feraiseexcept(div_by_zero), 0);
            }
            let mut progress = Vec::new();
            let run = if suite {
                record_suite(options, &cancel, &mut progress)
                    .results
                    .remove(0)
            } else {
                run_auto(Benchmark::SingleCore, options, &cancel, |_| panic!())
            };
            let flags = unsafe { fetestexcept(all) };
            assert_eq!(flags, div_by_zero);
            assert!(progress.is_empty());
            assert_eq!(run.result.status, Status::Failed);
            assert_eq!(run.result.warmup_seconds, 0.15);
            assert_eq!(
                run.result.measurement_seconds,
                if limit.is_some() { 0.1 } else { 0.0 }
            );
        }
    }
}

/// Cap each CPU child before one sample. Each must keep its own diagnostic settings
/// and a usable score, so the suite can finish without claiming precision.
#[test]
fn the_cap_does_not_claim_precision_or_stop_the_rest_of_the_suite() {
    let _serial = TEST_LOCK.lock().unwrap();
    let options = AutoOptions {
        max_measurement: Some(Duration::from_millis(100)),
        ..AutoOptions::default()
    };
    let mut progress = Vec::new();
    let suite = record_suite(options, &Cancellation::default(), &mut progress);
    assert_eq!(suite.results.len(), 2);
    assert!(suite.aggregated_scores.pi_equivalent.is_some());
    for (child, benchmark) in suite.results.into_iter().zip(BENCHMARKS) {
        assert_eq!(child.result.benchmark, benchmark);
        assert_eq!(child.result.status, Status::Completed);
        assert_eq!(child.measurement.target_met, Some(false));
        assert!(child.result.elapsed_seconds >= 0.1);
        assert_eq!(child.result.measurement_seconds, 0.1);
        assert_eq!(child.measurement.confidence_percent, Some(95.0));
        assert_eq!(child.measurement.max_deviation_percent, Some(5.0));
        assert!(progress
            .iter()
            .any(|(b, p)| *b == benchmark && p.phase == Phase::Completed));
    }
}

/// Cancel CPU and memory from a progress callback after observed work. This catches
/// a hidden deadline or a fake infinite elapsed time in the unlimited window.
#[test]
fn open_ended_runs_remain_cancellable_and_do_not_report_infinite_durations() {
    let _serial = TEST_LOCK.lock().unwrap();
    for benchmark in [Benchmark::SingleCore, Benchmark::MemoryBandwidth] {
        let token = Cancellation::default();
        let options = AutoOptions {
            max_measurement: None,
            ..AutoOptions::default()
        };
        let mut progress = Vec::new();
        let AutoResult {
            result,
            measurement,
        } = run_auto(benchmark, options, &token, |p| {
            progress.push(p);
            if p.phase == Phase::Measurement && p.phase_elapsed_seconds > 0.02 {
                token.cancel();
            }
        });
        assert_eq!(result.status, Status::Cancelled);
        assert_eq!(measurement.target_met, None);
        assert_eq!(result.measurement_seconds, 0.0);
        assert!(result.elapsed_seconds > 0.0 && result.elapsed_seconds < 60.0);
        assert_eq!(progress.last().unwrap().phase, Phase::Cancelled);
        assert!(progress
            .iter()
            .all(|p| p.fraction == 0.0 && p.phase_duration_seconds == 0.0));
        assert!(result.score.is_none());
    }
}

/// Use a loose target for a real early stop. Check the denominator, samples and
/// terminal event against each other and ensure the shared token remains reusable.
/// A slow measurement callback at the accepted sample would delay shutdown.
#[test]
fn precision_stop_completes_without_cancelling_or_charging_the_memory_deadline() {
    let _serial = TEST_LOCK.lock().unwrap();
    let token = Cancellation::default();
    let options = AutoOptions {
        warmup: Duration::from_millis(20),
        max_measurement: Some(Duration::from_secs(12)),
        target: AutoTarget {
            confidence_percent: 1.0,
            max_deviation_percent: 99.0,
        },
    };
    let mut progress = Vec::new();
    let AutoResult {
        result,
        measurement,
    } = run_auto(Benchmark::MemoryLatency, options, &token, |p| {
        progress.push(p)
    });
    assert_eq!(result.status, Status::Completed);
    assert!(!token.is_cancelled());
    assert_eq!(measurement.target_met, Some(true));
    assert!(result.elapsed_seconds < result.measurement_seconds);
    assert!(result.elapsed_seconds >= 5.0);
    assert_eq!(
        result.samples.last().unwrap().elapsed_seconds,
        result.elapsed_seconds
    );
    assert!(result.samples.iter().all(|s| s.duration_seconds >= 1.0));
    assert_eq!(
        result.samples.iter().map(|s| s.iterations).sum::<u64>(),
        result.iterations
    );
    let terminal = progress.last().unwrap();
    assert_eq!(terminal.phase, Phase::Completed);
    assert_eq!(terminal.phase_elapsed_seconds, result.elapsed_seconds);
    assert_eq!(terminal.fraction, 1.0);
    assert!(progress
        .iter()
        .filter(|p| p.phase == Phase::Measurement)
        .all(|p| p.phase_elapsed_seconds < result.elapsed_seconds));
}

/// Freeze a precise five-second observation before simulating a worker that
/// finishes 100 ms later with an extra batch. Including that batch or idle
/// time would invalidate a previously accepted unlimited measurement.
#[test]
fn shutdown_does_not_change_the_accepted_window() {
    let target = AutoTarget::default();
    for benchmark in crate::catalog() {
        let mut result = BenchmarkResult::failed(benchmark, Options::default(), String::new());
        result.measurement_seconds = 0.0;
        result.samples = samples(&[100_000; 5]);
        let mut monitor = Monitor::default();
        let mut work = 0;
        let accepted = result.samples.iter().find_map(|sample| {
            work += sample.iterations;
            monitor.observe(target, sample, work)
        });
        result.iterations = 500_008;
        result.elapsed_seconds = 5.1;
        crate::finish_window(&mut result, true, accepted);
        crate::finish_result(&mut result, false, false);
        assert_eq!(result.elapsed_seconds, 5.0);
        assert_eq!(result.iterations, 500_000);
        assert_eq!(
            result.samples.last().unwrap().elapsed_seconds,
            result.elapsed_seconds
        );
        assert_eq!(result.variation_percent, Some(0.0));
        assert_eq!(
            AutoResult::new(result, target).measurement.target_met,
            Some(true)
        );
    }
}

/// Miss precision on the first five CPU samples, then reach the deadline.
/// A slow final 100 ms can smooth a fast fifth sample or worsen a slow one.
/// This distinguishes checking the actual final window from reusing a verdict.
#[test]
fn deadline_counts_the_tail_when_no_window_was_accepted() {
    let target = AutoTarget::default();
    for (last, met) in [(110_000, true), (90_000, false)] {
        let mut result =
            BenchmarkResult::failed(Benchmark::SingleCore, Options::default(), String::new());
        result.measurement_seconds = 5.1;
        result.elapsed_seconds = 5.1;
        result.iterations = 400_008 + last;
        result.samples = samples(&[100_000, 100_000, 100_000, 100_000, last]);
        assert!(!should_stop(target, &result.samples));
        crate::finish_window(&mut result, true, None);
        crate::finish_result(&mut result, false, false);
        assert_eq!(result.samples.len(), 5);
        assert_eq!(result.samples[4].iterations, last + 8);
        assert_eq!(result.score, Some(result.iterations as f64 / 5.1));
        assert_eq!(
            AutoResult::new(result, target).measurement.target_met,
            Some(met)
        );
    }
}

/// The public C/Python limit may include a fraction of a nanosecond. The
/// effective deadline must use the stricter final check even after the original
/// request is restored. Choose a variance that would pass the earlier check.
#[test]
fn subnanosecond_limit_rounding_preserves_the_deadline_verdict() {
    let requested = 5.100_000_000_1;
    let duration = Duration::from_secs_f64(requested);
    let mut result = BenchmarkResult::failed(
        Benchmark::MemoryLatency,
        Options {
            warmup: Duration::ZERO,
            measurement: duration,
        },
        String::new(),
    );
    result.elapsed_seconds = duration.as_secs_f64();
    result.samples = samples(&[7840, 7920, 8000, 8080]);
    result.iterations = 7840 + 7920 + 8000 + 8080 + 8976;
    crate::finish_window(&mut result, true, None);
    crate::finish_result(&mut result, false, false);
    let target = AutoTarget {
        max_deviation_percent: 4.0,
        ..AutoTarget::default()
    };
    let verdict = |r: &BenchmarkResult| Measurement::for_result(r, Some(target)).target_met;
    assert_eq!(verdict(&result), Some(false));
    result.measurement_seconds = requested;
    assert_eq!(verdict(&result), Some(false));
    result.measurement_seconds = 5.2;
    assert_eq!(verdict(&result), Some(true));
}

/// Model both races before the first CPU batch. A worker that missed the start
/// must not erase elapsed time, and late warmup work must not add any. Use
/// exact clock offsets instead of depending on the OS scheduling a slow worker.
#[test]
fn no_measured_cpu_work_uses_the_actual_stop_time() {
    let origin = std::time::Instant::now();
    let start = origin + Duration::from_millis(10);
    let stop = start + Duration::from_millis(3);
    let mut result =
        BenchmarkResult::failed(Benchmark::SingleCore, Options::default(), String::new());
    crate::close_measured_window(&mut result, Some(start), Duration::MAX, Some(stop));
    assert_eq!(result.elapsed_seconds, 0.003);
    result.elapsed_seconds = 0.05;
    crate::close_measured_window(&mut result, Some(start), Duration::MAX, Some(origin));
    assert_eq!(result.elapsed_seconds, 0.0);
    crate::close_measured_window(&mut result, Some(start), Duration::from_nanos(1), None);
    assert_eq!(result.elapsed_seconds, 1e-9);
    result.iterations = 8;
    result.elapsed_seconds = 0.004;
    crate::close_measured_window(&mut result, Some(start), Duration::MAX, Some(stop));
    assert_eq!(result.elapsed_seconds, 0.004);
}
