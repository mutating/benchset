use super::*;

/// A converted double is copied once, preserving bits, borrowed input and output bounds.
/// Null readers/outputs must not invoke the callback or change the destination;
/// an aliased input/output verifies that reading finishes before writing starts.
#[test]
fn double_copy_preserves_bits_and_borrowed_ownership() {
    #[repr(C)]
    struct Input {
        bits: u64,
        calls: usize,
    }
    unsafe extern "C" fn read(user: *mut c_void) -> f64 {
        let input = &mut *user.cast::<Input>();
        input.calls += 1;
        let bits = input.bits;
        input.bits = bits.wrapping_add(1);
        f64::from_bits(bits)
    }
    static NULL_CALLS: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
    unsafe extern "C" fn read_null(user: *mut c_void) -> f64 {
        assert!(user.is_null());
        NULL_CALLS.fetch_add(1, Ordering::Relaxed);
        -0.0
    }
    unsafe {
        let mut input = Input { bits: 1, calls: 0 };
        let mut untouched = 42.0;
        assert_eq!(
            benchset_copy_double(None, ptr::null_mut(), &mut untouched),
            0
        );
        assert_eq!(untouched, 42.0);
        assert_eq!(
            benchset_copy_double(None, ptr::null_mut(), ptr::null_mut()),
            0
        );
        assert_eq!(
            benchset_copy_double(
                Some(read),
                (&mut input as *mut Input).cast(),
                ptr::null_mut()
            ),
            0
        );
        assert_eq!(input.calls, 0);
        assert_eq!(input.bits, 1);
        for bits in [
            0,
            1,
            0x8000_0000_0000_0000,
            0x7fef_ffff_ffff_ffff,
            0x7ff0_0000_0000_0001,
            0xfff0_0000_0000_0001,
            0x7ff8_0000_0000_0001,
            0x7ff0_0000_0000_0000,
        ] {
            let mut input = Input { bits, calls: 0 };
            let mut output = [0x1234_u64, 0x5678, 0x9abc];
            assert_eq!(
                benchset_copy_double(
                    Some(read),
                    (&mut input as *mut Input).cast(),
                    output.as_mut_ptr().add(1).cast()
                ),
                1
            );
            assert_eq!(output, [0x1234, bits, 0x9abc]);
            assert_eq!(input.calls, 1);
            assert_eq!(input.bits, bits.wrapping_add(1));
            input.calls = 0;
            input.bits = bits;
            let pointer = &mut input as *mut Input;
            assert_eq!(
                benchset_copy_double(
                    Some(read),
                    pointer.cast(),
                    ptr::addr_of_mut!((*pointer).bits).cast()
                ),
                1
            );
            assert_eq!(input.calls, 1);
            assert_eq!(input.bits, bits);
        }
        NULL_CALLS.store(0, Ordering::Relaxed);
        assert_eq!(
            benchset_copy_double(Some(read_null), ptr::null_mut(), &mut untouched),
            1
        );
        assert_eq!(untouched.to_bits(), (-0.0_f64).to_bits());
        assert_eq!(NULL_CALLS.load(Ordering::Relaxed), 1);
    }
}
use crate::{Phase, Sample};
use std::ffi::CStr;
use std::mem::{size_of, MaybeUninit};

/// Only inspect bytes initialized by write_bytes; no invalid pointer is dereferenced
/// and no padding of an initialized Rust value is read.
pub(super) unsafe fn unchanged<T>(invoke: impl FnOnce(*mut T) -> i32) {
    let mut storage = MaybeUninit::<T>::uninit();
    let out = storage.as_mut_ptr();
    let bytes = out.cast::<u8>();
    bytes.write_bytes(0xa5, size_of::<T>());
    assert_eq!(invoke(out), 0);
    for index in 0..size_of::<T>() {
        assert_eq!(bytes.add(index).read(), 0xa5, "output byte {index} changed");
    }
}

impl<T> RunHandle<T> {
    /// Panic while holding the result lock so getters must recover the stored value.
    pub(super) fn poison_result(&self) {
        let caught = catch_unwind(AssertUnwindSafe(|| {
            let _guard = self.result.lock().unwrap();
            panic!("poison result storage");
        }));
        assert!(caught.is_err() && self.result.is_poisoned());
    }
}

/// Start each successful read with invalid values so an unwritten field cannot
/// inherit a plausible zero or the result of the previous call.
#[track_caller]
pub(super) fn read_measurement(get: impl FnOnce(*mut CMeasurement, u32) -> i32) -> CMeasurement {
    let mut view = CMeasurement {
        mode: u32::MAX,
        target_met: u32::MAX,
        measurement_seconds: f64::NAN,
        max_deviation_percent: f64::NAN,
        confidence_percent: f64::NAN,
    };
    assert_eq!(get(&mut view, size_of::<CMeasurement>() as u32), 1);
    view
}

struct Owned(*mut Handle);
impl Owned {
    fn new() -> Self {
        let value = benchset_create();
        assert!(!value.is_null());
        Self(value)
    }

    #[track_caller]
    unsafe fn measurement(&self) -> CMeasurement {
        read_measurement(|out, size| benchset_measurement(self.0, out, size))
    }
}
impl Drop for Owned {
    fn drop(&mut self) {
        unsafe { benchset_free(self.0) }
    }
}
fn config() -> Config {
    let mut value = MaybeUninit::uninit();
    assert_eq!(unsafe { benchset_default_config(value.as_mut_ptr()) }, 1);
    unsafe { value.assume_init() }
}

/// Free must destroy the owned handle, not merely discard its raw address.
/// Its existing cancellation Arc supplies a destruction witness without a
/// global allocator hook or any read through the pointer after it is freed.
#[test]
fn free_releases_the_handles_owned_state() {
    for used in [false, true] {
        unsafe {
            let handle = benchset_create();
            assert!(!handle.is_null());
            if used {
                assert_eq!(
                    benchset_run(handle, std::ptr::null(), None, std::ptr::null_mut()),
                    Status::Failed as u32
                );
            }
            let witness = std::sync::Arc::downgrade(&(*handle).cancellation.0);
            assert_eq!(witness.strong_count(), 1);
            benchset_free(handle);
            assert!(witness.upgrade().is_none());
        }
    }
}
unsafe fn result(handle: *const Handle) -> CResult {
    let mut out = MaybeUninit::uninit();
    assert_eq!(benchset_result(handle, out.as_mut_ptr()), 1);
    out.assume_init()
}
unsafe fn reason(handle: *const Handle) -> String {
    let reason = benchset_reason(handle);
    assert!(!reason.is_null());
    CStr::from_ptr(reason).to_str().unwrap().into()
}

#[test]
fn defaults_versions_and_layout() {
    let c = config();
    assert_eq!(benchset_abi_version(), ABI_VERSION);
    assert_eq!(
        unsafe { CStr::from_ptr(benchset_version()) }
            .to_str()
            .unwrap(),
        crate::VERSION
    );
    assert_eq!(
        (c.abi_version, c.struct_size, c.benchmark, c.reserved),
        (1, 32, 1, 0)
    );
    assert_eq!((c.warmup_seconds, c.measurement_seconds), (120.0, 60.0));
    assert_eq!(
        (
            size_of::<Config>(),
            size_of::<CProgress>(),
            size_of::<CResult>(),
            size_of::<CSample>()
        ),
        (32, 40, 88, 32)
    );
}

#[test]
fn nullable_arguments_and_getters_before_run_preserve_outputs() {
    unsafe {
        let h = Owned::new();
        let mut r = CResult {
            status: 999,
            ..CResult::default()
        };
        let mut s = CSample {
            iterations: 999,
            ..CSample::default()
        };
        assert_eq!(benchset_default_config(ptr::null_mut()), 0);
        assert_eq!(
            benchset_run(ptr::null_mut(), ptr::null(), None, ptr::null_mut()),
            2
        );
        for handle in [ptr::null(), h.0 as *const Handle] {
            assert_eq!(benchset_result(handle, &mut r), 0);
            assert_eq!(benchset_sample(handle, 0, &mut s), 0);
            assert!(benchset_reason(handle).is_null());
        }
        assert_eq!(r.status, 999);
        assert_eq!(s.iterations, 999);
        assert_eq!(benchset_result(h.0, ptr::null_mut()), 0);
        assert_eq!(benchset_sample(h.0, 0, ptr::null_mut()), 0);
        benchset_cancel(ptr::null_mut());
        benchset_free(ptr::null_mut());
        assert_eq!(benchset_run(h.0, ptr::null(), None, ptr::null_mut()), 2);
        assert_eq!(reason(h.0), "config is null");
    }
}

#[test]
fn config_prefix_is_checked_before_tail_and_invalid_handles_are_single_use() {
    unsafe {
        #[repr(C)]
        struct Prefix {
            abi: u32,
            size: u32,
        }
        let prefix = Prefix {
            abi: ABI_VERSION,
            size: 8,
        };
        let h = Owned::new();
        assert_eq!(
            benchset_run(
                h.0,
                (&prefix as *const Prefix).cast(),
                None,
                ptr::null_mut()
            ),
            2
        );
        assert!(reason(h.0).contains("incompatible"));
        let first_reason = benchset_reason(h.0);
        assert_eq!(benchset_run(h.0, &config(), None, ptr::null_mut()), 2);
        assert_eq!(benchset_reason(h.0), first_reason);
        assert!(reason(h.0).contains("incompatible"));
    }
}

#[test]
fn invalid_config_matrix() {
    let mut cases = Vec::new();
    for abi in [0, 2, u32::MAX] {
        cases.push((
            Config {
                abi_version: abi,
                ..config()
            },
            "incompatible",
        ));
    }
    for size in [0, 31, 33, u32::MAX] {
        cases.push((
            Config {
                struct_size: size,
                ..config()
            },
            "incompatible",
        ));
    }
    for benchmark in [0, 5, u32::MAX] {
        cases.push((
            Config {
                benchmark,
                ..config()
            },
            "unknown benchmark",
        ));
    }
    cases.push((
        Config {
            reserved: 1,
            ..config()
        },
        "reserved",
    ));
    for seconds in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY, -1.0, f64::MAX] {
        cases.push((
            Config {
                warmup_seconds: seconds,
                ..config()
            },
            "durations",
        ));
        cases.push((
            Config {
                measurement_seconds: seconds,
                ..config()
            },
            "durations",
        ));
    }
    for seconds in [0.0, -0.0] {
        cases.push((
            Config {
                measurement_seconds: seconds,
                ..config()
            },
            "durations",
        ));
    }
    cases.push((
        Config {
            measurement_seconds: 1e-12,
            ..config()
        },
        "must be positive",
    ));
    for (c, expected) in cases {
        let h = Owned::new();
        unsafe {
            assert_eq!(benchset_run(h.0, &c, None, ptr::null_mut()), 2);
            assert!(reason(h.0).contains(expected), "{}", reason(h.0));
            let r = result(h.0);
            assert_eq!(r.status, 2);
            assert_eq!(r.score, 0.0);
            assert_eq!(r.sample_count, 0);
            assert_eq!(r.has_variation, 0);
        }
    }
}

struct Context {
    handle: *mut Handle,
    thread: std::thread::ThreadId,
    same_thread: bool,
    events: Vec<CProgress>,
    cancel: bool,
}
unsafe extern "C" fn callback(p: *const CProgress, user: *mut c_void) {
    let context = &mut *user.cast::<Context>();
    let p = &*p;
    context.same_thread &= context.thread == std::thread::current().id();
    context.events.push(CProgress {
        phase: p.phase,
        workers: p.workers,
        fraction: p.fraction,
        phase_elapsed_seconds: p.phase_elapsed_seconds,
        phase_duration_seconds: p.phase_duration_seconds,
        iterations: p.iterations,
    });
    if context.cancel && p.phase == Phase::Measurement as u32 {
        benchset_cancel(context.handle);
    }
}

#[test]
fn controlled_callback_preserves_every_progress_field() {
    let phases = [
        Phase::Warmup,
        Phase::Measurement,
        Phase::Completed,
        Phase::Cancelled,
        Phase::Failed,
    ];
    unsafe {
        let h = Owned::new();
        let mut context = Context {
            handle: h.0,
            thread: std::thread::current().id(),
            same_thread: true,
            events: vec![],
            cancel: false,
        };
        assert_eq!(
            execute_ffi(
                h.0,
                &config(),
                Some(callback),
                (&mut context as *mut Context).cast(),
                &mut |benchmark, options, _, notify| {
                    for phase in phases {
                        notify(Progress {
                            phase,
                            workers: u32::MAX,
                            fraction: 0.12345678901234567,
                            phase_elapsed_seconds: 1.2345678901234567,
                            phase_duration_seconds: 2.345678901234567,
                            iterations: u64::MAX,
                        });
                    }
                    BenchmarkResult::failed(benchmark, options, "test fixture".into())
                },
            ),
            Status::Failed as u32
        );
        assert!(context.same_thread);
        assert_eq!(context.events.len(), phases.len());
        for (actual, expected_phase) in context.events.iter().zip([1, 2, 3, 4, 5]) {
            assert_eq!(
                (
                    actual.phase,
                    actual.workers,
                    actual.fraction,
                    actual.phase_elapsed_seconds,
                    actual.phase_duration_seconds,
                    actual.iterations,
                ),
                (
                    expected_phase,
                    u32::MAX,
                    0.12345678901234567,
                    1.2345678901234567,
                    2.345678901234567,
                    u64::MAX
                )
            );
        }
    }
}

#[test]
fn live_callbacks_results_samples_precancel_and_single_use() {
    let _serial = crate::tests::TEST_LOCK.lock().unwrap();
    unsafe {
        for benchmark in [1, 2] {
            for cancel in [false, true] {
                let h = Owned::new();
                let c = Config {
                    benchmark,
                    warmup_seconds: -0.0,
                    measurement_seconds: 0.04,
                    ..config()
                };
                let mut context = Context {
                    handle: h.0,
                    thread: std::thread::current().id(),
                    same_thread: true,
                    events: vec![],
                    cancel,
                };
                let status = benchset_run(
                    h.0,
                    &c,
                    Some(callback),
                    (&mut context as *mut Context).cast(),
                );
                assert_eq!(status, u32::from(cancel));
                assert!(context.same_thread);
                assert_eq!(context.events[0].phase, 2);
                assert_eq!(
                    context.events.last().unwrap().phase,
                    if cancel { 4 } else { 3 }
                );
                let r = result(h.0);
                assert_eq!(r.benchmark, benchmark);
                assert_eq!(r.abi_version, 1);
                assert_eq!(r.status, status);
                assert_eq!(context.events.last().unwrap().iterations, r.iterations);
                if !cancel {
                    assert!(r.score > 0.0);
                    assert_eq!(r.sample_count, 1);
                    assert_eq!(reason(h.0), "");
                    let mut sample = MaybeUninit::uninit();
                    assert_eq!(benchset_sample(h.0, 0, sample.as_mut_ptr()), 1);
                    let sample = sample.assume_init();
                    assert_eq!(sample.iterations, r.iterations);
                    assert_eq!(sample.duration_seconds, r.elapsed_seconds);
                    assert_eq!(sample.elapsed_seconds, r.elapsed_seconds);
                    assert_eq!(sample.iterations_per_second, r.score);
                } else {
                    assert_eq!(r.score, 0.0);
                    assert_eq!(reason(h.0), "cancelled");
                }
                let old_reason = benchset_reason(h.0);
                assert_eq!(benchset_run(h.0, &c, None, ptr::null_mut()), 2);
                assert_eq!(result(h.0).status, status);
                assert_eq!(benchset_reason(h.0), old_reason);
                let mut sample = CSample {
                    iterations: 999,
                    ..CSample::default()
                };
                for index in [r.sample_count, u64::MAX] {
                    assert_eq!(benchset_sample(h.0, index, &mut sample), 0);
                }
                assert_eq!(sample.iterations, 999);
            }
        }
        let h = Owned::new();
        benchset_cancel(h.0);
        assert_eq!(
            benchset_run(
                h.0,
                &Config {
                    warmup_seconds: 0.0,
                    measurement_seconds: 0.03,
                    ..config()
                },
                None,
                ptr::null_mut()
            ),
            1
        );
        assert_eq!(reason(h.0), "cancelled before starting");
        // Completed run with no callback exercises the optional function path.
        let h = Owned::new();
        assert_eq!(
            benchset_run(
                h.0,
                &Config {
                    warmup_seconds: 0.0,
                    measurement_seconds: 0.03,
                    ..config()
                },
                None,
                ptr::null_mut()
            ),
            0
        );
    }
}

/// A constructor panic returns a null handle. A panicking runner still publishes
/// the selected benchmark and the original duration bits after lock poisoning.
#[test]
fn panic_boundary_create_and_poison_recovery() {
    assert!(create_handle::<Handle>(|| panic!("constructor fault")).is_null());
    unsafe {
        let h = Owned::new();
        (*h.0).poison_result();
        let config = Config {
            benchmark: Benchmark::MultiCore as u32,
            warmup_seconds: -0.0,
            measurement_seconds: 0.12345678901234567,
            ..config()
        };
        assert_eq!(
            execute_ffi(
                h.0,
                &config,
                None,
                ptr::null_mut(),
                &mut |_, _, _, _| panic!("runner fault")
            ),
            2
        );
        assert_eq!(reason(h.0), "native benchmark panicked");
        let result = result(h.0);
        assert_eq!(result.status, 2);
        assert_eq!(result.benchmark, config.benchmark);
        assert_eq!(
            result.warmup_seconds.to_bits(),
            config.warmup_seconds.to_bits()
        );
        assert_eq!(
            result.measurement_seconds.to_bits(),
            config.measurement_seconds.to_bits()
        );
        assert_eq!(benchset_sample(h.0, 0, ptr::null_mut()), 0);
        let mut out = MaybeUninit::uninit();
        assert_eq!(benchset_sample(h.0, 0, out.as_mut_ptr()), 0);
    }
}

/// Publish synthetic results to check exact C field and sample transport.
/// A 64-bit sample index must never alias the first sample on 32-bit targets.
#[test]
fn complete_result_mapping_unicode_nul_and_large_unsigned_fields() {
    unsafe {
        for status in [Status::Completed, Status::Cancelled, Status::Failed] {
            for variation in [None, Some(0.0), Some(12.345678901234567)] {
                let h = Owned::new();
                assert_eq!(
                    execute_ffi(
                        h.0,
                        &config(),
                        None,
                        ptr::null_mut(),
                        &mut |benchmark, options, _, _| {
                            let mut r = BenchmarkResult::failed(
                                benchmark,
                                options,
                                "проверка\0reason".into(),
                            );
                            r.status = status;
                            r.score = if status == Status::Completed {
                                Some(123.5)
                            } else {
                                None
                            };
                            r.workers = u32::MAX;
                            r.elapsed_seconds = 4.0;
                            r.iterations = u64::MAX;
                            r.checksum = u64::MAX - 1;
                            r.variation_percent = variation;
                            r.unstable = true;
                            r.samples = vec![
                                Sample {
                                    elapsed_seconds: 1.0,
                                    duration_seconds: 1.0,
                                    iterations: u64::MAX,
                                    iterations_per_second: 42.123456789012345,
                                },
                                Sample {
                                    elapsed_seconds: 4.0,
                                    duration_seconds: 3.0,
                                    iterations: 7,
                                    iterations_per_second: 123.98765432109876,
                                },
                            ];
                            r
                        }
                    ),
                    status as u32
                );
                let r = result(h.0);
                assert_eq!(r.status, status as u32);
                assert_eq!(
                    (r.workers, r.iterations, r.checksum),
                    (u32::MAX, u64::MAX, u64::MAX - 1)
                );
                assert_eq!(
                    (r.score, r.elapsed_seconds, r.variation_percent),
                    (
                        if status == Status::Completed {
                            123.5
                        } else {
                            0.0
                        },
                        4.0,
                        variation.unwrap_or(0.0)
                    )
                );
                assert_eq!(
                    (r.unstable, r.has_variation, r.sample_count),
                    (1, u32::from(variation.is_some()), 2)
                );
                assert_eq!(reason(h.0), "проверка reason");
                unchanged(|out| benchset_sample(h.0, 1_u64 << 32, out));
                for (index, expected) in [
                    (1.0, 1.0, u64::MAX, 42.123456789012345),
                    (4.0, 3.0, 7, 123.98765432109876),
                ]
                .into_iter()
                .enumerate()
                {
                    let mut out = MaybeUninit::uninit();
                    assert_eq!(benchset_sample(h.0, index as u64, out.as_mut_ptr()), 1);
                    let s = out.assume_init();
                    assert_eq!(
                        (
                            s.elapsed_seconds,
                            s.duration_seconds,
                            s.iterations,
                            s.iterations_per_second
                        ),
                        expected
                    );
                }
            }
        }
    }
}

/// Exercise the new C getter on both handle kinds, including a pre-cancelled unlimited run.
/// Poison the result lock deliberately to verify that recovery preserves the saved settings.
#[test]
fn automatic_handles_keep_the_original_config_layout_and_add_result_metadata() {
    use crate::tests::TEST_LOCK;
    let _serial = TEST_LOCK.lock().unwrap();
    unsafe {
        let mut c = config();
        let original_size = c.struct_size;
        assert_eq!(benchset_default_auto_config(ptr::null_mut()), 0);
        assert_eq!(benchset_default_auto_config(&mut c), 1);
        assert_eq!(c.struct_size, original_size);
        assert_eq!((c.warmup_seconds, c.measurement_seconds), (0.0, 120.0));
        let mut target = benchset_default_auto_target();
        assert_eq!(target, AutoTarget::default());
        assert_eq!(super::config::benchset_auto_error(target), 0);
        target.confidence_percent = 91.25;
        target.max_deviation_percent = 3.75;
        let size = size_of::<CMeasurement>() as u32;
        for auto in [true, false] {
            let h = if auto {
                Owned(benchset_create_auto(target))
            } else {
                Owned::new()
            };
            unchanged(|out| benchset_measurement(h.0, out, size));
            c.measurement_seconds = 0.05;
            assert_eq!(benchset_run(h.0, &c, None, ptr::null_mut()), 0);
            unchanged(|out| benchset_measurement(h.0, out, size - 1));
            let view = h.measurement();
            assert_eq!(view.mode, u32::from(auto));
            assert_eq!(view.measurement_seconds, 0.05);
            assert_eq!(view.target_met, 0);
            assert_eq!(view.confidence_percent, if auto { 91.25 } else { 0.0 });
            assert_eq!(view.max_deviation_percent, if auto { 3.75 } else { 0.0 });
        }
        let handle = Owned(benchset_create_auto(target));
        c.measurement_seconds = 0.0;
        benchset_cancel(handle.0);
        assert_eq!(
            benchset_run(handle.0, &c, None, ptr::null_mut()),
            Status::Cancelled as u32
        );
        (*handle.0).poison_result();
        assert_eq!(handle.measurement().measurement_seconds, 0.0);
    }
}

/// Neither a null pointer nor an incompatible prefix supplies readable durations.
/// Each handle must report its own defaults without starting any work.
#[test]
fn unreadable_config_uses_the_handles_defaults() {
    unsafe {
        let mut invalid = config();
        invalid.abi_version += 1;
        for pointer in [ptr::null(), &invalid as *const Config] {
            for (handle, warmup, limit) in [
                (
                    Owned(benchset_create_auto(AutoTarget::default())),
                    0.0,
                    120.0,
                ),
                (Owned::new(), 120.0, 60.0),
            ] {
                assert_eq!(
                    benchset_run(handle.0, pointer, None, ptr::null_mut()),
                    Status::Failed as u32
                );
                let saved = result(handle.0);
                assert_eq!(
                    (saved.warmup_seconds, saved.measurement_seconds),
                    (warmup, limit)
                );
                assert_eq!(saved.elapsed_seconds, 0.0);
            }
        }
    }
}

/// A rejected auto target must retain the caller's fractional limit and the
/// specific validation error even when no benchmark was started. Also check
/// that a positive limit rounding to zero cannot create an unlimited handle.
#[test]
fn invalid_auto_target_preserves_the_requested_window() {
    unsafe {
        let mut c = config();
        c.warmup_seconds = 0.25;
        c.measurement_seconds = 0.1;
        let h = Owned(benchset_create_auto(AutoTarget {
            confidence_percent: 100.0,
            ..AutoTarget::default()
        }));
        assert_eq!(
            benchset_run(h.0, &c, None, ptr::null_mut()),
            Status::Failed as u32
        );
        assert_eq!(
            reason(h.0),
            "confidence_percent must be finite and strictly between 0 and 100"
        );
        let view = h.measurement();
        assert_eq!(view.mode, 1);
        assert_eq!(view.measurement_seconds, 0.1);
        assert_eq!(view.confidence_percent, 100.0);

        c.measurement_seconds = 1e-10;
        let tiny = Owned(benchset_create_auto(AutoTarget::default()));
        assert_eq!(
            benchset_run(tiny.0, &c, None, ptr::null_mut()),
            Status::Failed as u32
        );
        assert_eq!(reason(tiny.0), "measurement duration must be positive");
    }
}

/// Reject an invalid warmup without suggesting that a valid unlimited
/// deadline must be positive. The legacy diagnostic stays specific to fixed runs.
#[test]
fn bad_warmup_does_not_reject_an_unlimited_deadline() {
    unsafe {
        let mut c = config();
        c.warmup_seconds = -1.0;
        c.measurement_seconds = 0.0;
        let handle = Owned(benchset_create_auto(AutoTarget::default()));
        assert_eq!(
            benchset_run(handle.0, &c, None, ptr::null_mut()),
            Status::Failed as u32
        );
        assert!(reason(handle.0).contains("warmup >= 0"));
        assert!(reason(handle.0).contains("0 means unlimited"));
        assert_eq!(result(handle.0).measurement_seconds, 0.0);
    }
}
