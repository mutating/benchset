use super::*;

pub(super) fn duration_error(warmup: f64, measurement: f64) -> u32 {
    if !crate::nonnegative(warmup) {
        2
    } else if !crate::positive(measurement) {
        3
    } else {
        0
    }
}

/// Length-delimited UTF-8 keeps unknown names, including embedded NUL, unknown.
#[no_mangle]
pub unsafe extern "C" fn benchset_benchmark_id(name: *const u8, size: u64) -> u32 {
    if name.is_null() || size > isize::MAX as u64 {
        return 0;
    }
    let name = unsafe { std::slice::from_raw_parts(name, size as usize) };
    std::str::from_utf8(name)
        .ok()
        .and_then(Benchmark::from_name)
        .map_or(0, |benchmark| benchmark as u32)
}

#[no_mangle]
pub extern "C" fn benchset_benchmark_unit(benchmark: u32) -> *const c_char {
    Benchmark::from_id(benchmark)
        .map_or(ptr::null(), |benchmark| benchmark.unit_c().as_ptr().cast())
}

#[repr(C)]
pub struct CBenchmarkDocs {
    pub en: *const c_char,
    pub ru: *const c_char,
}

#[repr(C)]
pub struct CBenchmarkDocsEntry {
    pub benchmark: u32,
    pub name: *const c_char,
    pub docs: CBenchmarkDocs,
}

// SAFETY: The catalog only contains pointers to immutable static strings.
unsafe impl Sync for CBenchmarkDocsEntry {}

const fn docs_entry(benchmark: Benchmark) -> CBenchmarkDocsEntry {
    let [en, ru] = benchmark.docs_c();
    CBenchmarkDocsEntry {
        benchmark: benchmark as u32,
        name: benchmark.name_c().as_ptr().cast(),
        docs: CBenchmarkDocs {
            en: en.as_ptr().cast(),
            ru: ru.as_ptr().cast(),
        },
    }
}

static DOCS_CATALOG: [CBenchmarkDocsEntry;
    crate::BENCHMARKS.len() + crate::MEMORY_BENCHMARKS.len()] = [
    docs_entry(crate::BENCHMARKS[0]),
    docs_entry(crate::BENCHMARKS[1]),
    docs_entry(crate::MEMORY_BENCHMARKS[0]),
    docs_entry(crate::MEMORY_BENCHMARKS[1]),
];

#[no_mangle]
pub unsafe extern "C" fn benchset_benchmarks_docs(count: *mut u64) -> *const CBenchmarkDocsEntry {
    if !count.is_null() {
        unsafe { count.write(DOCS_CATALOG.len() as u64) };
    }
    DOCS_CATALOG.as_ptr()
}

#[no_mangle]
pub extern "C" fn benchset_benchmark_docs(benchmark: u32) -> *const CBenchmarkDocs {
    benchmark_docs(benchmark)
}

pub(super) fn benchmark_docs(benchmark: u32) -> *const CBenchmarkDocs {
    DOCS_CATALOG
        .iter()
        .find(|entry| entry.benchmark == benchmark)
        .map_or(ptr::null(), |entry| &entry.docs)
}

pub type NameMatcher = Option<unsafe extern "C" fn(*const u8, u64, *mut c_void) -> i32>;

/// Compare CPU suite names. Execution retains the multi-core fallback.
#[no_mangle]
pub unsafe extern "C" fn benchset_benchmark_match(
    matcher: NameMatcher,
    user: *mut c_void,
    execution: u32,
) -> u32 {
    let cpu = crate::BENCHMARKS;
    let (count, fallback) = if execution == 0 {
        (cpu.len(), 0)
    } else {
        (cpu.len() - 1, cpu[cpu.len() - 1] as u32)
    };
    unsafe { match_benchmarks(cpu.into_iter().take(count), matcher, user, fallback) }
}

/// Match a name against every supported benchmark and return its exact ID.
#[no_mangle]
pub unsafe extern "C" fn benchset_benchmark_match_catalog(
    matcher: NameMatcher,
    user: *mut c_void,
) -> u32 {
    unsafe { match_benchmarks(crate::catalog(), matcher, user, 0) }
}

unsafe fn match_benchmarks(
    candidates: impl Iterator<Item = Benchmark>,
    matcher: NameMatcher,
    user: *mut c_void,
    fallback: u32,
) -> u32 {
    let Some(matcher) = matcher else { return 0 };
    for benchmark in candidates {
        let name = benchmark.name().as_bytes();
        match unsafe { matcher(name.as_ptr(), name.len() as u64, user) } {
            value if value > 0 => return benchmark as u32,
            0 => {}
            _ => return 0,
        }
    }
    fallback
}

#[no_mangle]
pub extern "C" fn benchset_duration_error(warmup: f64, measurement: f64) -> u32 {
    duration_error(warmup, measurement)
}

#[no_mangle]
pub extern "C" fn benchset_auto_error(target: AutoTarget) -> u32 {
    target.error()
}

#[no_mangle]
pub extern "C" fn benchset_validation_error(benchmark: u32, warmup: f64, measurement: f64) -> u32 {
    if Benchmark::from_id(benchmark).is_none() {
        1
    } else {
        duration_error(warmup, measurement)
    }
}

/// Messages belong to the core; bindings only select their parameter spelling.
#[no_mangle]
pub extern "C" fn benchset_validation_message(error: u32, cli: u32) -> *const c_char {
    let message: &[u8] = match (error, cli != 0) {
        (1, _) => b"unknown benchmark\0",
        (2, false) => b"warmup_seconds must be finite and nonnegative\0",
        (3, false) => b"measurement_seconds must be finite and positive\0",
        (2, true) => b"--warmup must be finite and nonnegative\0",
        (3, true) => b"--duration must be finite and positive\0",
        (4, false) => b"max_deviation_percent must be finite and strictly between 0 and 100\0",
        (4, true) => b"--max-deviation-percent must be finite and strictly between 0 and 100\0",
        (5, false) => b"confidence_percent must be finite and strictly between 0 and 100\0",
        (5, true) => b"--confidence-percent must be finite and strictly between 0 and 100\0",
        (6, false) => b"max_measurement_seconds must be finite and positive or None\0",
        (6, true) => b"--max-duration must be finite and positive or none\0",
        _ => b"\0",
    };
    message.as_ptr().cast()
}

#[cfg(test)]
#[allow(unsafe_op_in_unsafe_fn)]
#[path = "config_ffi_tests.rs"]
mod tests;
