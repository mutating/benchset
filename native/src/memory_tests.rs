use super::*;
use crate::{
    counter_observation, finish_result, finish_window, measure_batches, memory_poll,
    window_elapsed, BenchmarkResult, Cancellation, Options, Sample, WarmupGate, BATCH_ITERATIONS,
    POLL_INTERVAL,
};
use std::cell::Cell;
use std::collections::BTreeSet;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

#[test]
fn shuffled_links_form_one_cycle_at_the_fixed_stride() {
    let nodes = 256;
    let links = shuffled_cycle(nodes).unwrap();
    let mut visited = vec![false; nodes];
    let mut jumps = BTreeSet::new();
    let mut offset = 0;
    for _ in 0..nodes {
        assert_eq!(offset % LATENCY_STRIDE, 0);
        assert!(!visited[offset / LATENCY_STRIDE]);
        visited[offset / LATENCY_STRIDE] = true;
        let next = links[offset] as usize;
        jumps.insert(offset.abs_diff(next));
        offset = next;
    }
    assert_eq!(offset, 0);
    assert!(visited.into_iter().all(|visited| visited));
    assert!(jumps.len() > nodes / 4, "the cycle should vary its stride");
    let oversized = isize::MAX as usize / (LATENCY_STRIDE * size_of::<u32>()) + 1;
    assert!(shuffled_cycle(oversized).is_err());
    assert!(reserve::<u64>(usize::MAX).is_err());
}

#[test]
fn latency_steps_follow_the_entire_working_set_in_1024_load_batches() {
    const FOOTPRINT: usize = 128 * 1024 * 1024;
    const NODE_BYTES: usize = 64;
    const LOADS_PER_STEP: usize = 1024;
    let mut latency = Latency::new().unwrap();
    assert_eq!(latency.links.len() * size_of::<u32>(), FOOTPRINT);
    assert_eq!(latency.index, 0);
    let mut visited = vec![false; FOOTPRINT / NODE_BYTES];
    let mut expected = 0;
    for _ in 0..visited.len() / LOADS_PER_STEP {
        for _ in 0..LOADS_PER_STEP {
            let byte_offset = expected * size_of::<u32>();
            assert_eq!(byte_offset % NODE_BYTES, 0);
            let node = &mut visited[byte_offset / NODE_BYTES];
            assert!(
                !*node,
                "node {expected} was revisited before the cycle ended"
            );
            *node = true;
            expected = latency.links[expected] as usize;
        }
        assert_eq!(latency.step(), expected as u64);
        assert_eq!(latency.index, expected);
    }
    assert_eq!(latency.index, 0);
    assert!(visited.into_iter().all(|visited| visited));
}

#[test]
fn streaming_allocation_failure_stops_initialization() {
    for failure in 1..=3 {
        let mut allocations = 0;
        let result = Bandwidth::new_with_reserver(0, BANDWIDTH_BLOCKS, &mut |len| {
            allocations += 1;
            if allocations == failure {
                return Err("test allocation failure".into());
            }
            reserve(len)
        });
        assert_eq!(result.err().as_deref(), Some("test allocation failure"));
        assert_eq!(allocations, failure);
    }
}

#[test]
fn streaming_workers_partition_exactly_192_mib_in_whole_blocks() {
    for workers in [1, 3, 4, 511, 512] {
        let mut blocks = Vec::with_capacity(workers);
        for worker in 0..workers {
            // Record the real allocation request without allocating the buffers.
            let result = Bandwidth::new_with_reserver(worker, workers, &mut |words| {
                assert_eq!(words % 16_384, 0);
                blocks.push(words / 16_384);
                Err("stop before allocating".into())
            });
            assert!(result.is_err());
        }
        assert_eq!(blocks.len(), workers);
        let min = *blocks.iter().min().unwrap();
        let max = *blocks.iter().max().unwrap();
        assert!(min >= 1 && max - min <= 1);
        assert_eq!(blocks.iter().sum::<usize>() * 393_216, 192 * 1024 * 1024);
    }
}

#[test]
fn streaming_steps_read_both_inputs_and_write_one_block_before_advancing() {
    const BLOCK_WORDS: usize = 16_384;
    let mut stream = Bandwidth::new(0, 170).unwrap();
    let words = 4 * BLOCK_WORDS;
    assert_eq!(stream.left.len(), words);
    assert_eq!(stream.right.len(), words);
    assert_eq!(stream.output.len(), words);

    for pass in [0, 11] {
        for (i, (left, right)) in stream.left.iter_mut().zip(&mut stream.right).enumerate() {
            *left = i as u64 + pass;
            *right = u64::MAX - (i as u64 * 7);
        }
        stream.output.fill(0);
        for offset in (0..words).step_by(BLOCK_WORDS) {
            let end = offset + BLOCK_WORDS;
            let checksum = stream.step();
            assert_eq!(stream.offset, end % words);
            assert_eq!(checksum, stream.output[end - 1]);
            assert!(stream.output[..end]
                .iter()
                .zip(stream.left.iter().zip(&stream.right))
                .all(|(&output, (&left, &right))| output == left.wrapping_add(right)));
            assert!(stream.output[end..].iter().all(|&word| word == 0));
        }
    }
}

#[test]
fn measured_window_starts_at_the_last_workers_warmup_completion() {
    let gate = WarmupGate::new(2);
    let (waiting, ready) = mpsc::channel();
    let timeout = Instant::now() + Duration::from_secs(6);
    thread::scope(|scope| {
        let first = scope.spawn(|| {
            let entered = Cell::new(false);
            gate.arrive(|| {
                // The first call tests cancellation before registering arrival.
                if entered.replace(true) {
                    waiting.send(()).unwrap();
                }
                Instant::now() >= timeout
            })
        });
        ready.recv_timeout(Duration::from_secs(5)).unwrap();
        assert_eq!(gate.measurement_start.get(), None);
        let other_warmup_end = Instant::now();
        let shared_start = gate.arrive(|| false).unwrap();
        assert!(shared_start >= other_warmup_end);
        assert_eq!(first.join().unwrap(), Some(shared_start));
    });
}

#[test]
fn warmup_waiter_can_stop_when_another_worker_never_arrives() {
    let gate = WarmupGate::new(2);
    let stopped = AtomicBool::new(false);
    let (waiting, ready) = mpsc::channel();
    let timeout = Instant::now() + Duration::from_secs(6);
    thread::scope(|scope| {
        let first = scope.spawn(|| {
            let entered = Cell::new(false);
            gate.arrive(|| {
                if entered.replace(true) {
                    waiting.send(()).unwrap();
                }
                stopped.load(Ordering::Relaxed) || Instant::now() >= timeout
            })
        });
        ready.recv_timeout(Duration::from_secs(5)).unwrap();
        stopped.store(true, Ordering::Relaxed);
        assert_eq!(gate.arrive(|| true), None);
        assert_eq!(first.join().unwrap(), None);
        assert_eq!(gate.measurement_start.get(), None);
    });
}

#[test]
fn worker_exit_is_checked_against_the_current_measurement_window() {
    let start = Instant::now();
    let duration = Duration::from_millis(75);
    let measured = Cell::new(None);
    assert_eq!(
        memory_poll(|| measured.get(), || true, duration, || start),
        (POLL_INTERVAL, true)
    );
    assert_eq!(
        memory_poll(
            || measured.get(),
            || {
                // The worker started and finished measuring while the
                // coordinator was handling its last warmup observation.
                measured.set(Some(start));
                true
            },
            duration,
            || start + duration,
        ),
        (Duration::ZERO, false)
    );
}

#[test]
fn measured_work_ends_at_batch_completion_even_if_the_worker_exits_later() {
    let start = Instant::now();
    let mut clock = [0, 1, 2, 4, 104]
        .into_iter()
        .map(|ms| start + Duration::from_millis(ms));
    let iterations = AtomicU64::new(0);
    let mut batches = 0;
    let elapsed = measure_batches(
        start,
        Duration::from_millis(3),
        &iterations,
        || false,
        || batches += 1,
        || clock.next().unwrap(),
    );
    assert_eq!(batches, 2);
    assert_eq!(iterations.load(Ordering::Relaxed), 2 * BATCH_ITERATIONS);
    assert_eq!(elapsed, Duration::from_millis(4));
}

#[test]
fn cancellation_published_during_the_clock_read_prevents_the_next_batch() {
    let start = Instant::now();
    let token = Cancellation::default();
    let iterations = AtomicU64::new(0);
    let elapsed = measure_batches(
        start,
        Duration::from_millis(10),
        &iterations,
        || token.is_cancelled(),
        || panic!("a batch started after cancellation was published"),
        || {
            token.cancel();
            start
        },
    );
    assert_eq!(elapsed, Duration::ZERO);
    assert_eq!(iterations.load(Ordering::Relaxed), 0);
}

/// Model a slow counter read and a read across the deadline. Reject both so neither
/// can look like a full, fast interval. Use the midpoint for a sound observation.
#[test]
fn progress_and_samples_share_a_consistent_counter_observation() {
    let start = Instant::now();
    let at = |ms| start + Duration::from_millis(ms);
    let duration = Duration::from_secs(3);
    assert_eq!(
        counter_observation(start, duration, at(1000), at(1500)),
        None
    );
    assert_eq!(
        counter_observation(start, duration, at(2999), at(3000)),
        None
    );
    assert_eq!(
        counter_observation(start, duration, at(1000), at(1002)),
        Some(at(1001))
    );
}

#[test]
fn the_first_cancellation_request_is_sticky_across_clones() {
    let token = Cancellation::default();
    assert_eq!(token.requested_at(), None);
    let before = Instant::now();
    token.clone().cancel();
    let first = token.requested_at().unwrap();
    assert!(first >= before && first <= Instant::now());
    token.cancel();
    assert_eq!(token.requested_at(), Some(first));
}

/// Pin the start, deadline and in-flight batch boundaries using synthetic clock
/// readings so cancellation cannot shorten completed work or count idle shutdown.
#[test]
fn memory_elapsed_uses_the_request_time_for_early_and_late_cancellation() {
    let origin = Instant::now();
    let start = origin + Duration::from_millis(10);
    let window = Duration::from_millis(75);
    let early = start + Duration::from_millis(25);
    let late = start + Duration::from_millis(200);
    assert_eq!(window_elapsed(None, window, Some(origin), 0.0), 0.0);
    assert_eq!(window_elapsed(Some(start), window, Some(origin), 0.0), 0.0);
    assert_eq!(
        window_elapsed(Some(start), window, Some(early), 0.01),
        0.025
    );
    assert_eq!(window_elapsed(Some(start), window, Some(early), 0.03), 0.03);
    assert_eq!(
        window_elapsed(Some(start), window, Some(late), 0.001),
        0.075
    );
    assert_eq!(window_elapsed(Some(start), window, None, 0.08), 0.08);
}

/// Merge a two-microsecond last batch into the previous memory interval to prevent
/// an inflated rate from changing the stability verdict.
#[test]
fn a_short_tail_does_not_make_a_steady_run_appear_unstable() {
    for benchmark in crate::MEMORY_BENCHMARKS {
        let mut result = BenchmarkResult::failed(benchmark, Options::default(), String::new());
        result.elapsed_seconds = 2.001001;
        result.iterations = 16_008;
        result.samples = vec![
            Sample {
                elapsed_seconds: 1.0,
                duration_seconds: 1.0,
                iterations: 8_000,
                iterations_per_second: 8_000.0,
            },
            Sample {
                elapsed_seconds: 2.000999,
                duration_seconds: 1.000999,
                iterations: 8_000,
                iterations_per_second: 8_000.0 / 1.000999,
            },
        ];
        finish_window(&mut result, false, None);
        finish_result(&mut result, false, false);
        assert_eq!(result.samples.len(), 2);
        assert_eq!(result.samples[1].iterations, 8_008);
        assert_eq!(result.samples[1].elapsed_seconds, result.elapsed_seconds);
        assert!(result.variation_percent.unwrap() < 0.001);
        assert!(!result.unstable);
    }
}

/// A one-second tail with a nanosecond offset still counts as a separate observation.
/// Keeping it exposes the real slowdown despite floating point conversion.
#[test]
fn a_full_second_tail_contributes_to_stability_at_the_nanosecond_boundary() {
    for benchmark in crate::MEMORY_BENCHMARKS {
        let first_seconds = Duration::from_nanos(1_000_000_003).as_secs_f64();
        let mut result = BenchmarkResult::failed(benchmark, Options::default(), String::new());
        result.elapsed_seconds = Duration::from_nanos(2_000_000_003).as_secs_f64();
        result.iterations = 100_000;
        result.samples.push(Sample {
            elapsed_seconds: first_seconds,
            duration_seconds: first_seconds,
            iterations: 80_000,
            iterations_per_second: 80_000.0 / first_seconds,
        });
        finish_window(&mut result, false, None);
        finish_result(&mut result, false, false);
        assert_eq!(result.samples.len(), 2);
        assert_eq!(result.samples[1].iterations, 20_000);
        assert!(result.variation_percent.unwrap() > 59.0);
        assert!(result.unstable);
    }
}
