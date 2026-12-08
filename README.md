![logo](https://raw.githubusercontent.com/mutating/benchset/develop/docs/assets/logo_1.svg)

Sustained CPU and memory benchmarks with an embeddable Rust core, a public C
ABI, a Python library, a CLI, and a macOS Swift package.

Rust is the single source of benchmark behavior: workloads, timing, validation,
suite order and early stopping, scores and aggregation all live in the native
core. Python and Swift are thin bindings to its C ABI. They handle language
types, callbacks, signals and native-handle lifetimes without reimplementing
benchmark rules. The C ABI supports both static and dynamic linking.

Rust defines benchmark names, English and Russian workload documentation, default durations and
calibration. Native builds export those definitions to the Python package's
`_metadata.json`. This snapshot keeps imports, metadata inspection and CLI
help available without loading the native library.

The CPU suite contains **`single_core`** (one computational worker) and
**`multi_core`** (all available computational workers). Both execute the same
fixed mixed workload and return a score in **completed iterations per second**.
Higher is faster. Each completed result also includes a **Pi equivalent**:
its throughput divided by the same benchmark's sustained Raspberry Pi 5 score.
`0.5` means half the Pi's throughput, `1.0` equal throughput, and `2.0` twice
the Pi's throughput. The CLI prints both iterations/s and `Pi equivalent`.
The full suite also returns **aggregated scores**. Its **Full Pi equivalent** is
the geometric mean of the individual Pi equivalents, with equal weights.
See [Full-suite score](#full-suite-score) for the formula, availability rules
and the field to read in each interface.

**`memory_bandwidth`** measures sequential memory bandwidth in GB/s, and
**`memory_latency`** measures dependent memory access in ns/access. Select
either one by name. [Memory benchmarks](#memory-benchmarks) describes their
working sets and Pi equivalents.

This README describes the current source tree. For changes not yet published,
use `pip install .` or the local Rust/Swift dependencies described below.

## Install and run

```sh
pip install benchset
benchset
benchset --bench single_core
benchset --bench multi_core --warmup 120 --duration 60
benchset --bench memory_bandwidth
benchset --bench memory_latency
python -m benchset --warmup 0 --duration 1
```

The last command is a smoke test, not a sustained performance measurement.
Supported wheels include the native library: Rust is not required at runtime
or to install a wheel. `pip install .` and source distributions build the Rust
core automatically. If Cargo is not on PATH, the build downloads the pinned Rust
version with [rustup](https://rust-lang.github.io/rustup/installation/other.html)
into a private user cache and reuses it on later builds. No shell profile or
system PATH changes are made, and no manual environment setup is required.
The first such build needs internet access. Source compilation still requires
the platform linker/SDK: macOS Command Line Tools, a Linux C toolchain, or
Windows MSVC Build Tools with the Windows SDK. Prebuilt wheels need none of
these build tools.

| CLI option | Default | Meaning |
|---|---:|---|
| `--bench` | all | `all` runs the CPU suite in order. Any of the four benchmarks can be selected by name. |
| `--warmup` | 120 | Seconds of continuous workload excluded from the score; zero is allowed |
| `--duration` | 60 | Seconds of measurement after warmup; must be positive |
| `-h`, `--help` | | Show options, defaults, examples and Pi equivalent interpretation |
| `--version` | | Show the library/benchmark version |

`--bench` is the public spelling of the selector. CLI settings are read through
`skelet`; configuration files and environment settings are not used.
Options accept both `--duration 0.5` and `--duration=0.5`, in any order;
durations accept decimal and scientific notation. A supplied option requires
a value. Repeating an option uses its last value.

A default full suite takes approximately six minutes. Each benchmark has its
own warmup. Warmup transitions directly into measurement without stopping the
workload. Terminal progress is shown on stdout only when attached to a TTY.
Completed result fields, including all measurement samples, are printed to
stdout. Failed/cancelled results go to stderr. Exit codes: 0 completed, 1
execution failure, 2 invalid CLI arguments, 130 interrupted/cancelled. The
suite stops after a failed or cancelled benchmark.
Duration validation loads the Rust library. If loading fails, that error takes
precedence over invalid duration values and the CLI exits with code 1.
Argument syntax, `--help` and `--version` do not require loading the library.
Each result is flushed immediately, including when stdout is redirected.
Progress fits the terminal width and is cleared before the result. Output
uses `× pi` and `—` when the stream supports them, with `x pi` and `-` as
fallbacks for restrictive encodings. Streams configured with `backslashreplace`
may emit Unicode escape sequences instead. A closed stdout pipe exits with
code 1 without a traceback.

For example, a completed result at half the reference throughput includes
these lines (illustrative values; other fields and samples are omitted):

```text
Benchmark                  : single_core
Score                      : 23,615.614
Unit                       : iterations/s
Reference machine          : Raspberry Pi 5 Model B Rev 1.0 (pi)
Pi equivalent              : 0.5 × pi
```

The multiplier uses the full-precision native score, before display rounding.
An unavailable multiplier is displayed as `—` (`-` in the fallback format).

## Full-suite score

Run the complete CPU suite to obtain its overall score:

| Interface | Run the suite | Read the Full Pi equivalent |
|---|---|---|
| CLI | `benchset` or `benchset --bench all` | Final `Full Pi equivalent` line |
| Python | `suite = run_all(...)` (module-level function) | `suite.aggregated_scores.pi_equivalent` |
| Rust | `let suite = benchset::run_all(options, &cancellation, callback);` | `suite.aggregated_scores.pi_equivalent` |
| Swift | `let suite = try runner.runAll(...)` | `suite.aggregatedScores.piEquivalent` |
| C / C++ | `benchset_run_all(...)`, then `benchset_suite_result(...)` | `suite.aggregated_scores.pi_equivalent` when `has_pi_equivalent != 0` |

For each benchmark, let `r = score / that_benchmark_reference_score`.
For positive ratios, the full score is `exp(sum(ln(r)) / benchmark_count)`.
With the current two benchmarks this is mathematically
`sqrt(r_single_core * r_multi_core)`. Each benchmark has equal weight,
independently of its worker count or measurement duration. The resulting
multiplier is dimensionless; individual `score` fields remain iterations/s.

The Rust core uses natural logarithms and `exp` on the original,
unrounded double-precision ratios. Log space avoids intermediate overflow or
underflow from multiplying ratios. Any consistent logarithm base and its
inverse give the same mathematical result; ordinary floating-point rounding
still applies. For example, `0.5` and `2.0` produce exactly `1.0`, and `1.0`
and `4.0` produce `2.0`. The first example's CLI summary is:

```text
Full Pi equivalent : 1 × pi
```

A full score requires exactly `single_core` then `multi_core`, both with
`completed` status and a present, finite, nonnegative Pi equivalent. Completed
unstable results participate. After validating the complete set, any zero ratio
makes the full score `0.0`. Zero is a valid score: check `is not None` in Python,
`Some` in Rust, `if let` in Swift, or the presence flag in C.
Native numeric validation rejects NaN and infinities without adding floating-point
exception flags; flags already set by the caller are preserved. Native validation
classifies the stored numeric value even when the FPU flushes subnormal numbers
to zero; this also applies to duration validation in every language.

An incomplete, failed or cancelled suite has no aggregate: `None` in
Python/Rust, `nil` in Swift, or a zero presence flag in C. When a benchmark
fails or is cancelled, a returned suite retains the completed prefix and the
first unsuccessful result. Results assembled by callers must also have the
complete order, without duplicates or
extra entries. Use `SuiteResult.from_results(tuple_of_results)` in Python,
`SuiteResult::new(results)` in Rust, or `SuiteResult(results: results)` in Swift
to calculate the aggregate from their stored individual Pi equivalents.
The Python and Swift factories call the same Rust calculator through the C ABI.
Python's direct `SuiteResult(results, aggregated_scores)` constructor stores
the supplied fields; it does not calculate an aggregate.

The CLI prints the summary on stdout after success or stderr after
failure/cancellation, using `—` (`-` in the fallback format) when unavailable.
An interrupted CLI call suppresses the aggregate even if its final native
result had already completed. Selecting only one benchmark prints no suite
summary. Progress fractions belong to the benchmark currently running and
restart for the next benchmark.

## Python API

Python 3.8–3.15, including free-threaded CPython, is supported. The wrapper uses
standard-library `ctypes` and loads the version-matched bundled native library.
`run`, `run_all` and `SuiteResult.from_results` require that native library,
including when inputs are invalid or an aggregate is unavailable. A library
loading or compatibility error takes precedence over benchmark argument
validation. Argument checks and their diagnostics are supplied by Rust;
Python still performs its ordinary numeric type conversions at the boundary.
Integer subclass ratios are calculated from their `float(...)` conversions;
Python aggregation retains Python comparisons, including their behavior under
the caller's FPU mode and subclass overrides. Each requested `result.success`
value is converted to `bool` once. When aggregating a tuple subclass,
the factory uses its actual stored elements and length, retaining the original
tuple in `suite.results`.

Benchmark names must be strings. A name subclass may customize an unknown-name
diagnostic through Python's string operators; its result must also be a string,
otherwise `TypeError` is raised before any benchmark starts. Compatibility
covers the documented public API, not incidental dependency names imported by
internal modules or the exact time temporary Python objects are finalized.
The CLI does not guarantee context-variable inheritance by its internal threads.

```python
from benchset import run, run_all

result = run('single_core', warmup_seconds=120, measurement_seconds=60)
if result.success:
    print(f'{result.score} {result.unit}, {result.pi_equivalent} x {result.reference_machine.short_name}')
else:
    print(result.status, result.reason)

suite = run_all(warmup_seconds=120, measurement_seconds=60)
results = suite.results  # Tuple[BenchmarkResult, ...]
full_pi = suite.aggregated_scores.pi_equivalent
if full_pi is not None:
    print(f'Full Pi equivalent: {full_pi} x pi')
else:
    for item in results:
        if not item.success:
            print(item.benchmark, item.status, item.reason)
print(result.reference_run.started_at, result.reference_run.results)
```

For a GUI or cancellable task, run a reusable runner on a background thread:

```python
from concurrent.futures import ThreadPoolExecutor
from benchset import BenchmarkRunner

runner = BenchmarkRunner()
with ThreadPoolExecutor(max_workers=1) as pool:
    future = pool.submit(
        runner.run, 'multi_core', warmup_seconds=120, measurement_seconds=60,
        on_progress=lambda p: print(p.phase, p.fraction),
    )
    # A UI handler on another thread may call runner.cancel().
    result = future.result()
```

Callbacks execute on the thread calling `run`, approximately ten times per
second and on observed phase transitions. A very short phase can finish before
the coordinator reports it, so callback sequences may omit that phase.
Callbacks receive one `Progress` object containing the benchmark name, phase,
worker count, overall fraction, phase elapsed/target time and completed
iterations in that phase. Dispatch UI updates to the UI thread yourself and
return promptly. A Python callback exception cancels the workload and produces
a failed result; it does not propagate through C.

The read-only `benchset.BENCHMARKS_DOCS` catalog is available without loading
the native library. Read `BENCHMARKS_DOCS['memory_latency']['RU']` before a run,
`progress.docs['RU']` in the progress callback, or `result.docs['RU']` from a
result. Each progress event and result has its own dictionary with both
`EN` and `RU` for known benchmarks, including failed and cancelled runs.
Runs rejected for an unknown benchmark preserve the caller's name and have
an empty `docs` dictionary.
The `Progress` and `BenchmarkResult` constructors accept `docs` by keyword
when restoring saved snapshot fields.
If a custom name resolves to a workload with different spelling, snapshots
use the workload's catalog name. Manually constructed snapshots and
`dataclasses.replace` look up documentation by the supplied spelling.
Existing dataclass subclasses that define their own field named `docs` share
the new field name. Their positional constructor and pickle field order can
change where that name coincides with the inherited field.
The standard dataclass decorator supports restoring the field order of old
protocol 0 and 1 pickles. Cooperative `__init_subclass__` hooks also prepare
snapshot readers for custom class builders.
Before upgrading, re-export protocol 2 or 3 archives that used the default
allocator with nonempty `__getnewargs_ex__` keyword arguments using protocol
4 or newer. The standard slotted archive stores catalog docs alongside its
historical positional state. A custom `__getstate__` controls which docs are
written to its archive. Use a named `docs` field for structured records.
Restore `docs` explicitly in `__setstate__` when encoding the record as text
or bytes or replacing the description in a custom positional format.

`run_all()` returns a `SuiteResult`, with `results` (a tuple of
individual results in execution order) and `aggregated_scores: AggregatedScores`.
The current aggregate is `pi_equivalent: Optional[float]`; see
[Full-suite score](#full-suite-score) for its calculation and availability.
`dataclasses.asdict(suite)` produces `{"results": ..., "aggregated_scores":
{"pi_equivalent": ...}}`, including the individual results' nested calibration
records. `dataclasses.asdict(result)` also works for a single benchmark.
Consumers that previously iterated over `run_all()` directly should now iterate
over `run_all().results`.

`BenchmarkRunner.cancel()` is thread-safe and requests cancellation without
waiting for the active call to finish. After `run()` returns, all native workers
are joined and the runner can be reused. Concurrent
runs are rejected. The native core enforces one active run per loaded library
instance, including calls from separate Python runners. Separate OS processes
or separately linked copies of the library can still compete for CPU time.

With Python's default SIGINT handler, Ctrl+C during a main-thread call cancels
the native work and raises `KeyboardInterrupt` after cleanup. Custom signal
handlers are preserved. During the first native load, the first deferred
SIGINT goes to the original Python handler, and any later deferred SIGINT
uses the handler active at delivery.

On Linux and macOS, the loader preserves the Unix `SA_RESTART` flag across
temporary handler changes. An audit hook that denies access to `sigaction`
can prevent this. A simultaneous change to the SIGINT disposition between
the native snapshot and Python's handler installation can also reset the flag.
Concurrent changes during native restoration can cause an interrupt in that
window to miss its intended delivery. The loader reconciles policy changes
observed after restoration with the OS.
During snapshot initialization, a `PermissionError` is treated as an audit
refusal unless the traceback identifies a Python signal or tracing callback. A handler that
changes its signal arguments or a restriction on traceback inspection can
prevent that identification.

Source-build publication preserves recognizable signal, audit and tracing
vetoes. Global I/O replacements that imitate those callback argument and
event protocols can also be treated as host callbacks.

## What one iteration does

This is a fixed scalar integer workload, not a prediction of arbitrary
application execution time. Every complete iteration consists of:

1. **Integer arithmetic:** 256 dependent rounds of wrapping 64-bit addition,
   multiplication, XOR, shifts and rotation.
2. **Stateful parsing:** a pass over 4,096 bytes of deterministic structured
   input, using data-dependent transitions, digit accumulation, punctuation,
   signs, exponents and invalid-token handling.
3. **Indexed data access:** 1,024 dependent indexed reads and modifications of
   a 32,768-element `u64` table (256 KiB). The next index depends on the current
   data and accumulator.

The table and parser input belong to each worker. Initialization and allocation
occur before warmup; initialization time is excluded. The initial worker seeds
are fixed and distinct. State continues evolving during warmup and measurement.
Checksums make the computed values observable. The implementation uses explicit
wrapping operations so overflow has identical semantics across builds.

There is one fixed package of each kind per iteration. These are **not equal
percentages of elapsed time or CPU instructions**. The recipe and data sizes
remain identical across machines. Single-core uses one worker; multi-core sums
complete iterations from independent workers without shared data locks in the
measured kernel. Multicore throughput is measured, not extrapolated from the
single-core score.

Normal release compiler optimization is enabled. There is no `target-cpu=native`,
inline assembly, manual SIMD, hardware cryptography or CPU-specific dispatch.
The dependent operations prevent the main loops from becoming independent
vector workloads.

## Memory benchmarks

`memory_bandwidth` streams through three `u64` arrays totaling **192 MiB**
across workers. The runner divides the arrays into disjoint blocks among
available workers, up to 512. Each iteration processes one block of 16,384
elements, reading two words and writing their wrapping sum per element. The
score is the rate of those logical reads and writes in decimal **GB/s**
(393,216 bytes per iteration).

`memory_latency` uses one worker to follow a shuffled cycle of indices at
64-byte intervals in a **128 MiB** table. Each access determines the next index.
One iteration completes 1,024 dependent reads. The score is mean elapsed
nanoseconds per read, in **ns/access**.

These scores describe the fixed access patterns and working sets. How much
traffic reaches DRAM depends on the private and shared caches. With multiple
bandwidth workers, each worker's portion of the 192 MiB can fit in a private
cache. The score counts logical reads and writes at the reported worker count.
Latency includes address translation and the time spent following the chain.
Both benchmarks allocate and initialize their arrays before warmup and use
the same timing, sampling and cancellation API as the CPU benchmarks.

Select them with Python `run('memory_bandwidth', ...)` or
`run('memory_latency', ...)`, Rust `Benchmark::MemoryBandwidth` or
`Benchmark::MemoryLatency`, Swift `.memoryBandwidth` or `.memoryLatency`,
and C `BENCHSET_MEMORY_BANDWIDTH` or `BENCHSET_MEMORY_LATENCY`. Python and
Rust expose the pair as `MEMORY_BENCHMARKS`. The CPU suite and its
`Full Pi equivalent` use `BENCHMARKS` in order.

Memory bandwidth divides measured GB/s by the Pi's GB/s. Memory latency
divides the Pi's ns/access by the measured ns/access. A Pi equivalent above
1.0 therefore indicates faster performance in either test.

## Timing and result interpretation

The default is 120 seconds of continuous warmup followed by 60 seconds of
measurement. Both durations are configurable in Rust, C, Swift, Python and CLI.
This is a starting point for sustained measurements; it cannot guarantee
thermal equilibrium on every device. Stable turbo operation is part of the
measured performance. The library does not change power settings, priorities,
CPU affinity, background activity or cooling conditions.

`multi_core` queries Rust's [`available_parallelism`](https://doc.rust-lang.org/std/thread/fn.available_parallelism.html).
The returned count is recorded in the result. This portable API is an estimate
of process-available parallelism; its documented limitations include Windows
processor groups above 64 logical CPUs and some affinity/quota configurations.
The library does not reserve cores or model sharing between isolates.

The CPU score is `iterations / elapsed_seconds`, using monotonic wall time
after warmup. Workers publish counters in batches of eight iterations. A final
batch can slightly extend the requested interval. The actual measured duration
is included and used as the denominator. Worker setup and teardown are excluded.
Cancellation is checked between batches; completion waits for active workers.

For memory benchmarks, the measurement window starts after all workers finish
their warmup batches. The elapsed time extends to the later of the measurement
deadline and the last measured batch's completion. A cancellation before the
deadline uses the first cancellation request as the end of the window and
includes any measured batches still in flight. Progress and sampling share
a timestamp for the counter snapshot. The coordinator skips a snapshot if
it takes longer than the 10 ms polling interval or crosses the phase deadline.
A final interval shorter than one second is merged into the preceding interval
when one exists, so a single batch does not dominate the stability estimate.

The Python result contains:

| Field | Meaning |
|---|---|
| `benchmark`, `version` | Name and benchmark/library version |
| `docs` | Workload documentation keyed by `EN` and `RU`, also included in `dataclasses.asdict`. |
| `status`, `success`, `reason` | `completed`, `cancelled` or `failed`; explanation on failure |
| `score`, `unit` | `iterations/s`, `GB/s` or `ns/access` by benchmark. Completed results have a score. |
| `pi_equivalent` | Double-precision throughput ratio to the Pi, or Pi latency divided by measured latency |
| `reference_machine`, `reference_run` | Calibration machine and series, present for every result status |
| `workers` | Number of computational workers |
| `warmup_seconds`, `measurement_seconds` | Requested windows |
| `elapsed_seconds`, `iterations` | Actual measured wall time and completed work |
| `checksum` | XOR of final per-worker checksums; diagnostic, not a score |
| `samples` | Measurement intervals of approximately one second, with the final interval handled as described above |
| `variation_percent`, `unstable` | Time-weighted coefficient of variation, and whether it exceeds 10% |

Each sample stores cumulative measured elapsed time, interval duration,
interval iterations and iterations/s. Variation measures the within-run
spread of the sample iteration rates and requires at least two samples.
An unstable run retains its score and completed status; the consumer decides
whether to use it. Cancellation/failure can retain partial diagnostics but
never produces a usable score or Pi equivalent. An unstable completed run
retains its Pi equivalent. Multi-core compares total measured throughput with
the multi-core reference; it does not normalize either score by worker count.

## The Pi reference

The immutable global machine record is `PI_REFERENCE_MACHINE` in Rust/Python
and `piReferenceMachine` in Swift. It describes **Raspberry Pi 5 Model B Rev
1.0**, abbreviated **`pi`**, with **Ubuntu Server 26.04 LTS**, **aarch64**, four
CPU cores and **8 GiB (8,589,934,592 bytes) of installed RAM**. Installed
capacity differs from the OS's usable `MemTotal` (8,317,272,064 bytes during
calibration). The metadata describes the reference machine, independently of
the device running the library.

The public names are:

| Interface | Result multiplier | Reference machine | Reference series |
|---|---|---|---|
| Python | `result.pi_equivalent: Optional[float]` | `result.reference_machine: ReferenceMachine` | `result.reference_run: ReferenceRun` |
| Rust | `result.pi_equivalent: Option<f64>` | `result.reference_machine: &'static ReferenceMachine` | `result.reference_run: &'static ReferenceRun` |
| Swift | `result.piEquivalent: Double?` | `result.referenceMachine: ReferenceMachine` | `result.referenceRun: ReferenceRun` |
| C / C++ V3 | `result.base.pi_equivalent`, when `result.base.has_pi_equivalent != 0` | `result.reference_machine` | `result.reference_run` + `benchset_reference_result_for` |

Every returned result carries the reference machine and the calibration series
for its workload, including unsuccessful results. CPU results use
`PI_REFERENCE_RUN` / Swift `piReferenceRun`, and memory results use
`PI_MEMORY_REFERENCE_RUN` / Swift `piMemoryReferenceRun`.
For Python records built with the base `BenchmarkResult` initializer, omitted
memory metadata follows the benchmark name. Dataclass subclasses that generate
their own initializer use their declared field defaults. Supply `unit` and
`reference_run=PI_MEMORY_REFERENCE_RUN` when constructing a memory record with
one of those initializers.
`dataclasses.asdict(result)` includes both records as
nested data with numeric `started_at_unix_seconds`. Rust fields borrow the
public statics. Swift computed properties return the global structs with ordinary
value semantics. The globals
remain available without running a benchmark. C uses the handle-free
`benchset_reference_run_for` and `benchset_reference_result_for` getters to
select a series by benchmark ID, and `benchset_benchmark_unit` for its unit.
The unqualified run and result getters select the CPU series.

Rust callers that construct `BenchmarkResult` with a struct literal must add
`pi_equivalent`, `reference_machine`, `reference_run` and
`docs: &benchset::benchmarks_docs()[benchmark.name()]`.

Every multiplier is a double-precision value. It is available for completed
results, including unstable ones. Failed/cancelled results have no multiplier:
`None` in Python/Rust, `nil` in Swift, or a zero presence flag in C.

`PI_REFERENCE_RUN` / Swift `piReferenceRun` describes the final six-run
calibration series, starting at its first warmup and ending with the final
measurement, before final cooling. It began on **2026-10-23 at
14:59:50.517391 UTC** (Unix seconds `1792767590.517391`); CPU temperature was
**41.35 °C** at the beginning and **66.65 °C** at the end. Preparation, plateau
profiling and the later cooling period are outside these boundaries. The
reference series ended on 23 October, including in Moscow; the larger session
with preparation and cooling crossed midnight.

Each benchmark had three independent measurements of 300 seconds, with cooling
verified by temperature readings between experiments. The stored score pools
all three measurements as **total iterations / total actual elapsed seconds**;
it is neither the best repeat nor a rounded display value:

| Benchmark | Iterations | Actual measurement seconds | Reference iterations/s |
|---|---:|---:|---:|
| `single_core` | 42,508,112 | 900.000162475 | 47231.227029007096 |
| `multi_core` | 163,757,952 | 900.000523364 | 181953.17419139884 |

The historical calibration used **1248 seconds (20 minutes 48 seconds) of
warmup before every measurement**. This is the conservative 960-second plateau
boundary plus 30%, based on both throughput and thermal establishment. There
was no substantial prolonged throughput decline during profiling. The
library's runtime defaults remain **120 seconds warmup / 60 seconds
measurement**; callers can choose their own windows. The reference warmup is
recorded provenance, not an automatic runtime setting.

The metadata types are `ReferenceMachine`, `ReferenceRun` and
`ReferenceBenchmarkResult` in Rust, Python and Swift. In Rust/Python their
fields are:

- `ReferenceMachine`: `name`, `short_name`, `os_name`, `os_version`,
  `cpu_architecture`, `memory_bytes` and `cpu_cores`.
- `ReferenceRun`: `started_at_unix_seconds`, `start_temperature_c`,
  `end_temperature_c`, `warmup_seconds` and `results`. Temperatures are in
  Celsius; the warmup is in seconds before **each** reference measurement.
- `ReferenceBenchmarkResult`: `benchmark` and `score` in that benchmark's
  primary unit. `results` contains one pooled entry per workload in the series.

Swift uses camelCase fields, such as `shortName`, `startedAtUnixSeconds` and
`startTemperatureC`. Python additionally offers the timezone-aware UTC
`started_at` datetime; Swift offers `startedAt: Date` for the same instant.
The frozen Python records use a tuple for results; Swift returns immutable
value snapshots. Reading the Python globals does not load the native library.
Their values come from the Rust-generated snapshot bundled with the package;
builds refresh it from the same sources used to compile the native library.

[Calibration values and provenance](native/reference-calibration.json) include
the original kernel commit, binary SHA-256, raw pooled totals and series
boundaries. The calibration used the unchanged scalar kernel at commit
`1b6771c1fe47514edfe72384b76a1d595cb2ff10`. Ambient conditions were not
controlled; the measured idle temperature shifted, so later cooling also
accepted a documented stable idle plateau. Ratios describe these workloads
and this reference configuration. The library reads these fixed values
locally; it does not connect to the Pi, query sensors or require the original
experiment directory.

### Memory reference

The memory series ran on the Raspberry Pi 5 at `pi-2.local` on December 6,
2026. It used a release `aarch64-unknown-linux-gnu` shared library built for
the glibc 2.17 baseline of the published ARM64 Linux packages. Each benchmark
had three 60-second measurements, each following a 120-second warmup. The
reference uses pooled work and actual elapsed time across those measurements.

| Benchmark | Workers | Pi 5 reference |
|---|---:|---:|
| `memory_bandwidth` | 4 | 4.120941 GB/s |
| `memory_latency` | 1 | 103.550973 ns/access |

The [calibration record](native/reference-calibration.json) contains
full-precision scores, per-run counters, timing and provenance.

The only editable package version is `[project].version` in `pyproject.toml`.
The version values in `Cargo.toml`, the package's `Cargo.lock` entry and the
Rust/Swift dependency pins below are generated copies. `benchset.__version__`
and result objects read installed Python package metadata through
`importlib.metadata`; no Python source version constant needs updating.
Rust, C and Swift read the version compiled from the generated Cargo metadata.
Python builds (including metadata, sdist, wheel and editable hooks),
`scripts/build_native.py` and `scripts/package_native.py` automatically refresh
these copies before building. Consumers decide which versions and measurement
settings are comparable.

## Embed in Rust

Source consumers need Rust 1.74 or newer. Published native binaries use the
pinned release toolchain described under [Publishing](#publishing).

```toml
[dependencies]
benchset = "0.0.12"
# For changes from a local source checkout, use:
# benchset = { path = "../benchset" }
```

```rust
use benchset::{run, Benchmark, Cancellation, Options};
let cancellation = Cancellation::default();
let result = run(Benchmark::MultiCore, Options::default(), &cancellation,
                 |progress| println!("{:?}: {}", progress.phase, progress.fraction));
println!("{}", result.docs["RU"]);
if let (Some(score), Some(equivalent)) = (result.score, result.pi_equivalent) {
    println!("{score:.3} iterations/s, {equivalent:.3} x {}", result.reference_machine.short_name);
} else {
    println!("{:?}: {}", result.status, result.reason);
}
println!("Reference warmup: {} s", result.reference_run.warmup_seconds);

let suite_cancellation = Cancellation::default();
let suite = benchset::run_all(Options::default(), &suite_cancellation, |benchmark, progress| {
    println!("{}: {}", benchmark.name(), progress.fraction);
});
if let Some(full_pi) = suite.aggregated_scores.pi_equivalent {
    println!("Full Pi equivalent: {full_pi} x pi");
} else {
    println!("Full Pi equivalent unavailable");
}
// suite.results contains the individual BenchmarkResult values in order.
```

The cancellation token can be cloned and cancelled from another thread. Once
cancelled, it stays cancelled; create a fresh token for a subsequent uncancelled
call. The suite uses the same token across both benchmarks. A short runnable
example is in `examples/native/rust.rs`.

The static map is available through `benchset::benchmarks_docs()`, so
`benchset::benchmarks_docs()["multi_core"]["RU"]` works before starting a run.
Use `&benchset::benchmarks_docs()[benchmark.name()]` with the `Benchmark` passed
to the suite progress callback.

## Embed through C ABI

Download the archive for the target OS/architecture from GitHub Releases, or
build locally:

```sh
cargo build --release --locked
```

Artifacts include `.a`/`.lib` for static linking and `.dylib`/`.so`/`.dll` for
dynamic loading. `include/benchset.h` documents structures, status codes and
lifetime rules. `examples/native/c.c` demonstrates configuration and progress.

```c
/* Inside main(); callback/context are supplied by the host application. */
if (benchset_abi_version() != BENCHSET_ABI_VERSION) return 1;
BenchsetConfig config;
if (!benchset_default_config(&config)) return 1;
config.benchmark = BENCHSET_MULTI_CORE;
BenchsetHandle *handle = benchset_create();
if (handle) {
    benchset_run(handle, &config, callback, context);
    BenchsetResultV4 result;
    if (benchset_result_v4(handle, &result, sizeof(result))) {
        const BenchsetReferenceMachine *machine = result.base.reference_machine;
        const BenchsetReferenceRun *reference = result.base.reference_run;
        puts(result.docs->ru);
        printf("Reference: %s, warmup %.0f s\n", machine->name, reference->warmup_seconds);
        if (result.base.base.base.status == BENCHSET_COMPLETED && result.base.base.has_pi_equivalent) {
            printf("%g iterations/s\n", result.base.base.base.score);
        }
        /* The metadata pointers remain valid after benchset_free(handle). */
    }
    benchset_free(handle);
}
```

Call `benchset_cancel(handle)` from another thread or a progress callback.
Handles are single-use. Result/sample getters are used after `benchset_run`
returns. The reason string is borrowed until the handle is freed; the version
string is valid for the loaded library's lifetime. Progress pointers are
borrowed only during the callback. Do not free a handle while it is in use or
throw/unwind through a C callback. Invalid configuration produces a failed result.

For a full suite, create a `BenchsetSuiteHandle` with `benchset_suite_create()`
and call `benchset_run_all(handle, &config, callback, context)`. The benchmark
selector is ignored; warmup and measurement settings apply to each benchmark.
The callback receives `BenchsetSuiteProgress`, containing the benchmark ID and
its progress. `benchset_run_all` returns the final individual result's status.
After the call, `benchset_suite_result(handle, &suite, sizeof(suite))`
fills a `BenchsetSuiteResult` with `results`, `result_count` and
`aggregated_scores`, returning 1 on success or 0 if the getter fails.
The immutable result array is borrowed until the handle is freed.
Use `benchset_suite_result_v2` with `BenchsetSuiteResultV2` to read an array of
`BenchsetResultV4` entries, each with its own `docs` pointer.
Check `suite.aggregated_scores.has_pi_equivalent` before reading its
`pi_equivalent` value. Read individual results with `benchset_suite_result_at`
(V3 format), and diagnostics with `benchset_suite_sample` and
`benchset_suite_reason`. Use `benchset_suite_cancel` and `benchset_suite_free`
for cancellation and cleanup. The same single-use and lifetime rules apply.

`benchset_run_all_observed` additionally accepts a result callback for streaming
each result before the next benchmark starts. Its child handle is borrowed only
during that callback; copy diagnostics through the single-benchmark getters.
Returning any nonzero value stops further benchmarks. Python and Swift bindings
use this entry point; suite ordering and stopping remain in Rust.

For example, using the initialized `config` above and no progress callback:

```c
BenchsetSuiteHandle *suite_handle = benchset_suite_create();
if (!suite_handle) return 1;
benchset_run_all(suite_handle, &config, NULL, NULL);
BenchsetSuiteResult suite;
if (benchset_suite_result(suite_handle, &suite, sizeof(suite)) &&
    suite.aggregated_scores.has_pi_equivalent != 0) {
    printf("Full Pi equivalent: %.12g x pi\n", suite.aggregated_scores.pi_equivalent);
} else {
    printf("Full Pi equivalent unavailable\n");
}
benchset_suite_free(suite_handle);
```

The C ABI version remains 1. The additive, size-checked
`benchset_reference_machine`, `benchset_reference_run_for` and indexed
`benchset_reference_result_for` getters need no handle. Their
immutable strings remain valid for the loaded library's lifetime. Pass the
exact output structure size to these getters, `benchset_result_v2` and
`benchset_result_v3`;
failure returns zero and leaves the output unchanged. Any nonzero
`has_pi_equivalent` flag means present, including a multiplier of `0.0`.
Existing ABI-1 configurations and the original 88-byte `BenchsetResult`
layout/getter retain their behavior, so existing consumers continue to run.
New consumers check `benchset_abi_version()` and use the extended result getter
to access the multiplier. V2 and V3 name additive result formats; they use the
same ABI-1 configuration. Older libraries can report ABI 1 while lacking the
new getters, so the Python wrapper checks its required symbols before allocating
a handle.

`BenchsetResultV3` adds a complete `BenchsetResultV2 base` followed by const
`reference_machine` and `reference_run` pointers. Both pointers are non-null
for every available result. They and their strings remain immutable and valid
after `benchset_free(handle)`, until the library is unloaded. Do not use the
freed handle or its reason string. The ABI version remains 1, and the V1
(88-byte) and V2 (104-byte) structures and getters retain their layouts and
behavior. V3 is 120 bytes on
the supported 64-bit platforms.

The C metadata types are `BenchsetReferenceMachine`, `BenchsetReferenceRun`
and `BenchsetReferenceBenchmarkResult`. `BenchsetReferenceRun.result_count`
gives the length of the series. For the `BenchsetResultV4 result` shown above,
retrieve its entries with
`benchset_reference_result_for(result.base.base.base.benchmark, index, &entry, sizeof(entry))`.
Indices are zero-based. The unqualified reference run and result getters read
the CPU series.

Use `benchset_benchmark_id` for UTF-8 names or `benchset_benchmark_match_catalog`
for a caller-supplied comparison. Either lookup returns the ID to use in
`BenchsetConfig`. `benchset_benchmark_match` handles the CPU suite and falls back
to `multi_core` in execution mode.

`benchset_benchmarks_docs(&count)` returns the catalog as an array of
`BenchsetBenchmarkDocsEntry` records with benchmark names, IDs and docs.
`benchset_benchmark_docs(benchmark)` looks up the same docs by ID and returns
`NULL` for an unknown ID. The `en` and `ru` fields contain UTF-8 strings.
A V4 result's `docs` points to its workload's catalog entry even on
cancellation or failure. A rejected request with an unknown workload has a
null `docs` pointer.
When a configured suite rejects the copied ABI header, its V4 result carries
the selected workload and its docs. Legacy views retain the historical
`BENCHSET_SINGLE_CORE` fallback in this case.
Catalog entries and their strings are valid for the loaded library's lifetime.

When statically linking Rust into a foreign application, system libraries may
also be required. Obtain their list with
`cargo rustc --release -- --print=native-static-libs`. Dynamic consumers must
ship the matching platform library with their application. Source consumers
control their compiler/toolchain settings; use our release artifacts for a
consistent build policy. The macOS dynamic library uses the install name
`@rpath/libbenchset.dylib`; add its directory to your application's runtime
search path (for example, `-Wl,-rpath,/path/to/benchset/lib` when linking).

## Embed in Swift on macOS

In Xcode, add `https://github.com/mutating/benchset.git` as a package dependency
and select a released version. Release tags contain a `Package.swift` that
downloads the universal ARM64/Intel static XCFramework from that version's
GitHub Release and verifies its SHA-256 checksum. The Swift wrapper lives in
the same repository. Rust is not required by the consumer.

For a Swift manifest, add:

```swift
.package(url: "https://github.com/mutating/benchset.git", .exact("0.0.12"))
```

Add `.product(name: "Benchset", package: "benchset")` to your target's
dependencies. Pinning a version also pins the benchmark implementation.
For unreleased changes, build the Apple package from source as shown below
and use `.package(path: "../benchset")` instead.

For offline use, download and extract **`Benchset-Swift.zip`** from the release
and add the extracted directory as a local package. It contains the wrapper,
local manifest and XCFramework. Development branches use the local artifact
path and need the build step below; release tags use the remote binary target.

```swift
import Benchset
let runner = BenchmarkRunner()
// Execute from a background queue; dispatch progress updates to the UI queue.
let result = try runner.run(.multiCore, warmupSeconds: 120, measurementSeconds: 60) {
    progress in print(progress.fraction)
}
if let text = result.workloadDocs["RU"] { print(text) }
if let score = result.score, let equivalent = result.piEquivalent {
    print("\(score) \(result.unit), \(equivalent) x \(result.referenceMachine.shortName)")
} else {
    print(result.status, result.reason as Any)
}
print(result.referenceRun.startedAt, result.referenceRun.warmupSeconds)
let suite = try runner.runAll(warmupSeconds: 120, measurementSeconds: 60) { benchmark, progress in
    print(benchmarkDocs(for: benchmark)["RU"] ?? "", progress.fraction)
}
if let fullPi = suite.aggregatedScores.piEquivalent {
    print("Full Pi equivalent: \(fullPi) x pi")
} else {
    print("Full Pi equivalent unavailable")
}
// suite.results contains the individual BenchmarkResult values in order.
// Another thread may call runner.cancel() while run or runAll is active.
```

The global `benchmarksDocs` dictionary is keyed by benchmark name and language.
Read `benchmarksDocs["multi_core"]?["RU"]` before a run or pass the current
`Benchmark` to `benchmarkDocs(for:)` in the suite progress callback.

`runAll` keeps the runner reserved across both benchmarks; cancellation also
applies between benchmarks through the native suite's cancellation token.
Both Swift `runAll` and Python `run_all` call the Rust suite runner through C.
Native failure/cancellation returns the
results obtained so far with a `nil` aggregate. Wrapper errors such as allocation
failure or an unavailable native result throw `BenchsetError`; that call returns
no `SuiteResult`.

To build the Apple package from source:

```sh
rustup target add aarch64-apple-darwin x86_64-apple-darwin
python scripts/package_native.py --target aarch64-apple-darwin --apple
swift build
```

This requires a macOS SDK and `lipo`. The packager generates the XCFramework
with standard bundle metadata and C headers; no Xcode project is required.
The Swift test suite uses Swift Testing (Swift 6 or newer). Run it with
`python scripts/check_native_coverage.py swift`; it also works with current
Command Line Tools, without full Xcode. The test executable targets macOS 13
while the library keeps the deployment target declared in `Package.swift`.

## Platforms and development

Release builds target macOS ARM64/Intel, Linux x86-64/ARM64 with glibc, and
Windows x86-64 MSVC. Native baseline targets are macOS 11 ARM64 / 10.12 Intel,
Linux glibc 2.17 and Windows 10, following ordinary Rust target requirements.
Older-OS execution still needs platform testing; the installed Python version
or a host application may impose a newer minimum. Linux musl and Windows ARM64
are not part of the initial prebuilt matrix.

```sh
python -m venv .venv
# Activate the virtual environment using your shell's normal command.
pip install -r requirements_dev.txt 'skelet>=0.0.21' wheel setuptools
pip install -e .
python -m pytest tests
python -m build
# Native development commands additionally require Cargo on PATH:
python scripts/build_native.py
cargo test --locked -- --test-threads=1
```

The editable install builds the native library and installs Python dependencies
and package metadata. `scripts/build_native.py` rebuilds the library beside the
Python source; it requires Cargo on PATH and does not install Python package
metadata. Imports still need that metadata because the version is read through
`importlib.metadata`. After changing the package version, reinstall the Python
package so its metadata and native library agree. Python-only development can
use `pip install -e .` to build with the private Rust bootstrap; it does not put
Cargo on the shell's PATH for standalone native commands.

Build and native packaging commands honor `CARGO_TARGET_DIR`; relative paths
are resolved against the project directory. The frozen-crate verification uses
the same Cargo output directory.

Release wheels are platform-specific but interpreter-independent
(`py3-none-<platform>`). The sdist includes the native source. Tests validate
correctness, result accounting, progress, cancellation and API/CLI behavior;
they do not enforce speed thresholds in CI.

`python -m pytest tests/test_reference_artifacts.py` also builds and runs
consumers of unpacked crates, source distributions, wheels and native ZIPs
outside the checkout. The consumers exercise both memory workloads through
Rust, C, C++, Python and both CLI entry points. Build the Apple package first
to run the memory workloads from its unpacked Swift package and check both
XCFramework architectures. All smoke measurements use short explicit windows.
The [Pi equivalent test plan](tests/pi-equivalent-plan.md) records both
rounds of independent test reviews and their deduplicated scenarios.

## Test coverage

The [test matrix](tests/coverage-plan.md) combines five independent reviews and
covers measurement accounting, statistical boundaries, cancellation, reentry,
callback failures, C ABI validation, ownership and CLI behavior. Tests use
controlled initialization failures instead of exhausting machine resources.
Full-suite tests also cover complete ordering, geometric means of unrounded
ratios, zero/invalid/extreme values, early stopping, serialization and the
aggregate's presence in each public interface.
The [core centralization regression matrix](tests/core-centralization-plan.md)
maps the shared-core contracts to characterization tests and directed mutations.

Python coverage includes statements and branches, including CLI subprocesses;
CI installs a coverage startup hook for those subprocesses. Rust and Swift each
have independent 100% line/function/region/instantiation gates. Their current
LLVM reports do not provide branch counters, so no separate native branch
percentage is claimed. Only benchmark runtime and wrappers are counted;
build/release utilities and tests are outside those coverage percentages.

```bash
rustup component add llvm-tools-preview
python scripts/check_native_coverage.py rust
python scripts/check_native_coverage.py swift
```

Build the local XCFramework first as described above before the Swift command.
The checker uses the pinned Rust toolchain's LLVM tools; `--llvm-tools DIR`
can point to those tools when they are unpacked separately. Reports are written
to `target/coverage/{rust,swift}`. CI runs Rust coverage on Linux, Windows and
both Mac architectures, and Swift coverage on both Mac architectures.

## Publishing

All distributions are released from this repository by
`.github/workflows/release.yml`. A push to `main` checks the common package
version. An unreleased version is built and published automatically; a version
whose managed GitHub Release is already published is skipped. To release a new
version, change only `[project].version` in `pyproject.toml`, commit it and push
to `main`. Use an `X.Y.Z` version. Builds automatically synchronize the Cargo
manifest, lockfile entry and README dependency pins; no separate version command
is needed. The prepared release commit freezes those generated values for all
published source archives and tags. `python scripts/version.py --check` remains
an optional diagnostic; it does not have to pass on an unbuilt checkout after a
version edit.

For a local native build after editing the version, use
`python scripts/build_native.py`; for native/Swift archives use
`python scripts/package_native.py --target <target>` (add `--apple` for the
universal Swift package). Cargo reads its package version before `build.rs`
runs, so direct `cargo build`/`cargo package` use the already-generated manifest.
Published crates contain that manifest and still build without Python. Do not
create or move release tags manually.

The workflow performs these steps:

1. Test the Python API/CLI and release tooling on Linux, macOS and Windows;
   test Rust and build/install wheels across all five platform targets.
2. Build native archives, the offline Swift package and the universal
   XCFramework. Release compilation uses Rust **1.94.1** throughout, including
   the Linux containers; update the pin and package version together when
   changing the release toolchain.
3. Compute the XCFramework archive checksum and create a detached release
   commit containing generated version values and `Package.swift`. Its parent
   is the tested canonical source commit; unrelated source changes are rejected.
   `main` keeps its local development manifest.
4. Build the sdist and crate from that exact release commit, then retain the
   complete, checksummed release bundle as a GitHub Actions artifact.
5. Push `v<version>` at the prepared commit and populate a draft GitHub Release
   with the wheels, sources, native archives and checksum manifest.
6. Publish to PyPI and crates.io, then publish the populated GitHub Release.
   The Swift dependency URL is this repository and the same version tag.

The tag and publications happen in the same workflow run: tags pushed using
`GITHUB_TOKEN` do not trigger another release run. Only the publication job
uses the `release` GitHub environment, OIDC `id-token: write` and
`contents: write`; no additional Swift repository or personal token is needed.
Repository tag rules must allow this workflow to create the version tag.
The Git repository and release assets must be accessible to Swift consumers.

One-time publisher setup:

* **PyPI:** configure the Trusted Publisher for owner `mutating`, repository
  `benchset`, workflow filename `release.yml` and environment `release`.
  An already configured publisher with these values continues to work.
* **crates.io:** sign in with GitHub, verify the account email, and create an
  API token with publishing permission. Store it as the **repository secret**
  `CARGO_REGISTRY_TOKEN`. Missing credentials stop publication before a tag is
  created. Rust consumers do not need an account. See the
  [Cargo publishing guide](https://doc.rust-lang.org/cargo/reference/publishing.html).

To validate packaging without publishing, run the **Release** workflow
manually with `publish` left unchecked. To retry an incomplete release, run it
from `main` with `publish` checked, or rerun the failed publication job. If its
managed tag already exists, the workflow retrieves the original frozen bundle
using the workflow run ID recorded in the release commit; it does not rebuild
or move the tag. Uploaded PyPI/crates.io files are skipped only after their
checksums match. GitHub asset replacement is limited to the draft release.
Once all channels succeed, another push of the same version performs no uploads.

Frozen Actions bundles are retained for 90 days (subject to repository retention
settings). Resume an incomplete publication while its original bundle is
available. Code changes after a frozen release require a new version; a retry
continues to publish the original source snapshot. Concurrent release runs are
serialized. Local builds and build-only workflow runs do not publish anything.
