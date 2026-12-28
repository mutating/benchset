use super::*;
use crate::{run_suite_with, SuiteResult};

#[repr(C)]
pub struct CAggregatedScores {
    pub pi_equivalent: f64,
    pub has_pi_equivalent: u32,
}

#[repr(C)]
pub struct CSuiteResult<T = CResultV3> {
    pub results: *const T,
    pub result_count: u64,
    pub aggregated_scores: CAggregatedScores,
}

#[repr(C)]
pub struct CSuiteProgress {
    pub benchmark: u32,
    pub progress: CProgress,
}

pub type SuiteCallback = Option<unsafe extern "C" fn(*const CSuiteProgress, *mut c_void)>;
pub type ResultCallback = Option<unsafe extern "C" fn(u32, *const Handle, *mut c_void) -> u32>;
pub type ConfigCallback = Option<unsafe extern "C" fn(u32, *mut Config, *mut c_void) -> u32>;

pub struct StoredSuite {
    result: SuiteResult,
    children: Vec<(CString, CMeasurement)>,
    views: Vec<CResultV3>,
    documented_views: Vec<CResultV4>,
}

impl StoredSuite {
    fn new(result: SuiteResult, children: Vec<(CString, CMeasurement)>) -> Self {
        let views: Vec<_> = result.results.iter().map(linked_result).collect();
        let documented_views = views
            .iter()
            .copied()
            .zip(crate::BENCHMARKS)
            .map(|(view, benchmark)| documented_result(view, Some(benchmark)))
            .collect();
        Self {
            result,
            children,
            views,
            documented_views,
        }
    }

    fn view<T>(&self, entries: &[T]) -> CSuiteResult<T> {
        let equivalent = self.result.aggregated_scores.pi_equivalent;
        CSuiteResult {
            results: entries.as_ptr(),
            result_count: entries.len() as u64,
            aggregated_scores: CAggregatedScores {
                pi_equivalent: equivalent.unwrap_or(0.0),
                has_pi_equivalent: u32::from(equivalent.is_some()),
            },
        }
    }
}

// SAFETY: Views point only to immutable global calibration and documentation.
// Their backing vectors belong to this record and are published under the mutex.
unsafe impl Send for StoredSuite {}

pub type SuiteHandle = RunHandle<StoredSuite>;

#[no_mangle]
pub extern "C" fn benchset_suite_create() -> *mut SuiteHandle {
    new_handle(None)
}

#[no_mangle]
pub extern "C" fn benchset_suite_create_auto(target: AutoTarget) -> *mut SuiteHandle {
    new_handle(Some(target))
}

/// Config.benchmark is ignored; all other config validation is shared with run.
#[no_mangle]
pub unsafe extern "C" fn benchset_run_all(
    handle: *mut SuiteHandle,
    config: *const Config,
    callback: SuiteCallback,
    user: *mut c_void,
) -> u32 {
    unsafe { run_all_native(handle, config, callback, None, None, user) }
}

/// Publish borrowed child snapshots before the next benchmark starts.
#[no_mangle]
pub unsafe extern "C" fn benchset_run_all_observed(
    handle: *mut SuiteHandle,
    config: *const Config,
    callback: SuiteCallback,
    on_result: ResultCallback,
    user: *mut c_void,
) -> u32 {
    unsafe { run_all_native(handle, config, callback, on_result, None, user) }
}

/// Configure each borrowed child copy before validation, or abort without a child result.
#[no_mangle]
pub unsafe extern "C" fn benchset_run_all_configured(
    handle: *mut SuiteHandle,
    config: *const Config,
    callback: SuiteCallback,
    on_result: ResultCallback,
    on_config: ConfigCallback,
    user: *mut c_void,
) -> u32 {
    unsafe { run_all_native(handle, config, callback, on_result, on_config, user) }
}

// Keep suite handles and their published views in the library image that owns them.
unsafe fn run_all_native(
    handle: *mut SuiteHandle,
    config: *const Config,
    callback: SuiteCallback,
    on_result: ResultCallback,
    on_config: ConfigCallback,
    user: *mut c_void,
) -> u32 {
    let runner: &mut RustRunner<'_> = &mut |b, o, c, p| run(b, o, c, p);
    unsafe { execute_suite_ffi(handle, config, callback, on_result, on_config, user, runner) }
}

unsafe fn execute_suite_ffi(
    handle: *mut SuiteHandle,
    config: *const Config,
    callback: SuiteCallback,
    on_result: ResultCallback,
    on_config: ConfigCallback,
    user: *mut c_void,
    runner: &mut RustRunner<'_>,
) -> u32 {
    let Some(handle) = (unsafe { handle.as_ref() }) else {
        return Status::Failed as u32;
    };
    execute_suite(
        handle,
        || unsafe { read_config(config) },
        |benchmark, progress| {
            if let Some(callback) = callback {
                let progress = CSuiteProgress {
                    benchmark: benchmark as u32,
                    progress: c_progress(progress),
                };
                unsafe { callback(&progress, user) };
            }
        },
        |benchmark, child| {
            on_result.map_or(true, |callback| {
                (unsafe { callback(benchmark as u32, child, user) }) == 0
            })
        },
        |benchmark, config| {
            on_config.map_or(true, |callback| {
                (unsafe { callback(benchmark as u32, config, user) }) != 0
            })
        },
        runner,
    )
}

fn execute_suite(
    handle: &SuiteHandle,
    mut snapshot: impl FnMut() -> ConfigSnapshot,
    mut notify: impl FnMut(Benchmark, Progress),
    mut observe: impl FnMut(Benchmark, &Handle) -> bool,
    mut configure: impl FnMut(Benchmark, &mut Config) -> bool,
    runner: &mut RustRunner<'_>,
) -> u32 {
    if handle.used.swap(true, Ordering::AcqRel) {
        return Status::Failed as u32;
    }
    let mut children = Vec::new();
    let mut configuration_aborted = false;
    let result = run_suite_with(|benchmark| {
        let config = match snapshot() {
            Ok(mut config) => {
                if !configure(benchmark, &mut config) {
                    configuration_aborted = true;
                    return None;
                }
                config.benchmark = benchmark as u32;
                check_config_prefix(config.abi_version, || config.struct_size).map(|()| config)
            }
            invalid => invalid,
        };
        let current = Handle::new(handle.target, handle.cancellation.clone());
        execute(
            &current,
            Some(benchmark),
            &mut || config,
            &mut |progress| notify(benchmark, progress),
            runner,
        );
        let proceed = observe(benchmark, &current);
        let stored = current.result.into_inner().unwrap().unwrap();
        children.push((stored.reason, stored.measurement));
        Some((stored.result, proceed))
    });
    let status = if configuration_aborted {
        Status::Failed as u32
    } else {
        result
            .results
            .last()
            .map_or(Status::Failed, |result| result.status) as u32
    };
    *handle.result.lock().unwrap_or_else(|e| e.into_inner()) =
        Some(StoredSuite::new(result, children));
    status
}

#[no_mangle]
pub unsafe extern "C" fn benchset_suite_cancel(handle: *mut SuiteHandle) {
    if let Some(handle) = unsafe { handle.as_ref() } {
        handle.cancellation.cancel();
    }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_suite_result(
    handle: *const SuiteHandle,
    out: *mut CSuiteResult,
    size: u32,
) -> i32 {
    unsafe { copy_result_view(handle, out, size, |s| Some(s.view(&s.views))) }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_suite_result_v2(
    handle: *const SuiteHandle,
    out: *mut CSuiteResult<CResultV4>,
    size: u32,
) -> i32 {
    unsafe { copy_result_view(handle, out, size, |s| Some(s.view(&s.documented_views))) }
}

fn suite_entry<T>(entries: &[T], index: u64) -> Option<&T> {
    usize::try_from(index).ok().and_then(|i| entries.get(i))
}

#[no_mangle]
pub unsafe extern "C" fn benchset_suite_result_at(
    handle: *const SuiteHandle,
    index: u64,
    out: *mut CResultV3,
    size: u32,
) -> i32 {
    unsafe { copy_result_view(handle, out, size, |s| suite_entry(&s.views, index).copied()) }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_suite_measurement_at(
    handle: *const SuiteHandle,
    index: u64,
    out: *mut CMeasurement,
    size: u32,
) -> i32 {
    unsafe {
        copy_result_view(handle, out, size, |s| {
            suite_entry(&s.children, index).map(|(_, measurement)| *measurement)
        })
    }
}

#[no_mangle]
pub unsafe extern "C" fn benchset_suite_sample(
    handle: *const SuiteHandle,
    result_index: u64,
    sample_index: u64,
    out: *mut CSample,
) -> i32 {
    if handle.is_null() || out.is_null() {
        return 0;
    }
    let handle = unsafe { &*handle };
    let stored = handle.result.lock().unwrap_or_else(|e| e.into_inner());
    let Some(sample) = stored
        .as_ref()
        .and_then(|s| s.result.results.get(result_index as usize))
        .and_then(|r| r.samples.get(sample_index as usize))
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
pub unsafe extern "C" fn benchset_suite_reason(
    handle: *const SuiteHandle,
    index: u64,
) -> *const c_char {
    let Some(handle) = (unsafe { handle.as_ref() }) else {
        return ptr::null();
    };
    let stored = handle.result.lock().unwrap_or_else(|e| e.into_inner());
    stored
        .as_ref()
        .and_then(|s| s.children.get(index as usize))
        .map_or(ptr::null(), |(reason, _)| reason.as_ptr())
}

#[no_mangle]
pub unsafe extern "C" fn benchset_suite_free(handle: *mut SuiteHandle) {
    if !handle.is_null() {
        let handle = unsafe { Box::from_raw(handle) };
        drop(handle);
    }
}

#[cfg(test)]
#[allow(unsafe_op_in_unsafe_fn)]
#[path = "suite_ffi_tests.rs"]
mod tests;

#[cfg(test)]
#[allow(unsafe_op_in_unsafe_fn)]
#[path = "observed_suite_tests.rs"]
mod observed_tests;

#[cfg(test)]
#[allow(unsafe_op_in_unsafe_fn)]
#[path = "configured_suite_tests.rs"]
mod configured_tests;
