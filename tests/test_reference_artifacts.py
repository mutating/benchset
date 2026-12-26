"""Execute public consumers of the actual, unpacked release formats.

These checks intentionally use fresh directories and short measurement windows.
They do not rely on the external calibration experiment or the checkout's
bundled native library.
"""

from __future__ import annotations

import inspect
import io
import json
import locale
import math
import os
import platform
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import venv
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

import pytest

from scripts.check_source_install import (
    INSTALLED_API_CHECK,
    INSTALLED_API_CHECK_ARGUMENT,
    verify_cli,
)

if TYPE_CHECKING:
    import benchset

ROOT = Path(__file__).resolve().parents[1]


def test_artifact_checks_collect_with_only_pytest_installed(tmp_path: Path) -> None:
    from importlib.metadata import distribution  # noqa: PLC0415

    from packaging.requirements import Requirement  # noqa: PLC0415

    source, dependencies = tmp_path / 'source', tmp_path / 'pytest-only'
    source.mkdir()
    dependencies.mkdir()
    # Collect in a clean checkout with only pytest and its own dependencies.
    # Importing the installed package must wait until a consumer actually runs.
    for directory in ('benchset', 'scripts'):
        shutil.copytree(ROOT / directory, source / directory,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '_native'))
    (source / 'tests').mkdir()
    for name in ('__init__.py', 'helpers.py', 'test_reference_artifacts.py'):
        shutil.copy2(ROOT / 'tests' / name, source / 'tests' / name)
    for name in ('README.md', 'Cargo.toml', 'pyproject.toml'):
        shutil.copy2(ROOT / name, source / name)

    pending, copied = ['pytest'], set()
    while pending:
        name = pending.pop()
        if name in copied:
            continue
        copied.add(name)
        package = distribution(name)
        for requirement in map(Requirement, package.requires or ()):
            if requirement.marker is None or requirement.marker.evaluate({'extra': ''}):
                pending.append(requirement.name)
        for path in package.files or ():
            if '..' in path.parts or path.suffix == '.pyc':
                continue
            destination = dependencies / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(package.locate_file(path)), destination)

    program = '''
import importlib.metadata
import sys
sys.path[:0] = sys.argv[1:3]
try:
    importlib.metadata.version('benchset')
except importlib.metadata.PackageNotFoundError:
    pass
else:
    raise AssertionError('the isolated checkout unexpectedly has benchset metadata')
import pytest
status = pytest.main(['-q', 'tests/test_reference_artifacts.py', '--collect-only'])
assert status == 0, status
assert 'benchset' not in sys.modules
'''
    result = subprocess.run([sys.executable, '-I', '-S', '-c', program, str(source), str(dependencies)],
                            cwd=source, capture_output=True, encoding='utf-8', check=False, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'test_unpacked_native_zip_links_its_public_header_and_library' in result.stdout


def execute(arguments: List[str], cwd: Path, environment: Dict[str, str]) -> str:
    result = subprocess.run(arguments, cwd=cwd, env=dict(environment, PYTHONIOENCODING='utf-8'),
                            capture_output=True, encoding='utf-8', check=False, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_artifact_capture_uses_utf8_without_changing_the_callers_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(subprocess, '_text_encoding', lambda: 'ascii', raising=False)
    monkeypatch.setattr(locale, 'getpreferredencoding', lambda _setlocale=True: 'ascii')
    environment = dict(os.environ, PYTHONIOENCODING='utf-8:strict')
    before = environment.copy()
    assert execute([sys.executable, '-c', 'print(chr(0x3c0))'], tmp_path, environment) == '\u03c0\n'
    assert environment == before


@pytest.mark.parametrize('configuration', [(encoding, count, invalid)
    for encoding in ('ascii', 'cp1251', 'utf-8') for count, invalid in ((0, False), (1, False), (2, False), (2, True))])
def test_source_install_cli_capture_matches_its_echo_stream(  # noqa: PLR0915 - one installed CLI process across its preparation and verification steps
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, configuration: Tuple[str, int, bool],
) -> None:
    """Validate the isolated install commands as well as decoded CLI output.

    Every install/API/dependency check must propagate failure, both CLI entry
    points must run outside the checkout, and inherited Cargo directories must
    be hidden so this gate actually exercises automatic toolchain bootstrap.
    Running the entry point also prevents a removed main call from silently
    disabling CI; a malformed child result must fail before it is echoed.
    """
    encoding, completed_count, invalid_output = configuration
    original_run = subprocess.run
    captured: List[subprocess.CompletedProcess] = []
    calls: List[Tuple[List[str], Dict[str, Any]]] = []
    tool_paths = [tmp_path / name for name in ('other-tools', 'cargo-tools', 'windows-cargo-tools')]
    for path in tool_paths:
        path.mkdir()
    (tool_paths[1] / 'cargo').touch()
    (tool_paths[2] / 'cargo.exe').touch()
    monkeypatch.setenv('PATH', os.pathsep.join(map(str, tool_paths)))
    program = 'COMPLETED_COUNT = ' + str(completed_count) + '''
from benchset import BenchmarkResult, BenchmarkRunner, cli
import pytest
from tests.helpers import mock_suite
patch = pytest.MonkeyPatch()
mock_suite(patch)
calls = 0
def completed(_self, name, *, warmup_seconds, measurement_seconds, **_options):
    global calls
    calls += 1
    if calls > COMPLETED_COUNT:
        return BenchmarkResult(name, reason='measurement window was too short to complete any work', workers=1,
                               warmup_seconds=warmup_seconds, measurement_seconds=measurement_seconds)
    return BenchmarkResult(name, status='completed', score=1, pi_equivalent=1, workers=1,
                           warmup_seconds=warmup_seconds, measurement_seconds=measurement_seconds)
BenchmarkRunner.run = completed
raise SystemExit(cli.main(['--warmup=0', '--duration=.05']))
'''

    def run_step(arguments: List[str], **options: Any) -> subprocess.CompletedProcess:
        calls.append((arguments, options.copy()))
        if options.get('capture_output'):
            options['env'] = dict(options['env'], PYTHONPATH=str(ROOT))
            result = original_run([sys.executable, '-c', program], **options)
            if invalid_output:
                result.stdout = result.stdout.replace(' x pi', ' x other').replace(' \u00d7 pi', ' \u00d7 other')
            captured.append(result)
            return result
        return subprocess.CompletedProcess(arguments, 0)

    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding=encoding)
    errors = io.StringIO()
    with monkeypatch.context() as scoped:
        scoped.setenv('PYTHONIOENCODING', 'utf-8')
        scoped.setattr(sys, 'stdout', stream)
        scoped.setattr(sys, 'stderr', errors)
        scoped.setattr(subprocess, '_text_encoding', lambda: 'ascii', raising=False)
        scoped.setattr(locale, 'getpreferredencoding', lambda _setlocale=True: 'ascii')
        scoped.setattr(subprocess, 'run', run_step)
        scoped.setattr(shutil, 'which', lambda *_args, **_kwargs: None)
        scoped.setattr(sys, 'path', sys.path.copy())
        if invalid_output:
            with pytest.raises(RuntimeError, match='invalid completed result'):
                runpy.run_path(str(ROOT / 'scripts/check_source_install.py'), run_name='__main__')
        else:
            runpy.run_path(str(ROOT / 'scripts/check_source_install.py'), run_name='__main__')
        stream.flush()
    text = buffer.getvalue().decode(encoding)
    stream.detach()
    if invalid_output:
        assert len(captured) == 1
        assert len(calls) == 4
        assert not text
        assert not errors.getvalue()
        return
    assert len(captured) == 2
    assert text.count('1 \u00d7 pi' if encoding == 'utf-8' else '1 x pi') == (6 if completed_count == 2 else completed_count * 2)
    assert errors.getvalue().count('measurement window was too short to complete any work') == (0 if completed_count == 2 else 2)
    assert len(calls) == 6
    venv = Path(calls[0][0][-1])
    python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    console = venv / ('Scripts/benchset.exe' if os.name == 'nt' else 'bin/benchset')
    assert calls[0] == ([sys.executable, '-m', 'venv', str(venv)], {'check': True})
    assert calls[1][0] == [str(python), '-m', 'pip', 'install', str(ROOT)]
    assert calls[2][0] == [str(python), '-c', INSTALLED_API_CHECK_ARGUMENT]
    assert calls[2][0][-1].isascii()
    assert calls[3][0] == [str(console), '--warmup', '0', '--duration', '0.05']
    assert calls[4][0] == [str(python), '-m', 'benchset', '--warmup', '0', '--duration', '0.05']
    assert calls[5][0] == [str(python), '-m', 'pip', 'check']
    for index, (_arguments, options) in enumerate(calls[1:], 1):
        assert options['cwd'] == venv.parent
        assert options['env']['PATH'] == str(tool_paths[0])
        assert options['env']['PYTHONIOENCODING'] == encoding
        assert options['check'] is (index not in (3, 4))


@pytest.fixture(scope='module')
def source_snapshot(tmp_path_factory: pytest.TempPathFactory) -> Path:
    source = tmp_path_factory.mktemp('reference-source') / 'source'
    source.mkdir()
    for name in ('benchset', 'native', 'include', 'scripts', 'examples'):
        shutil.copytree(ROOT / name, source / name,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.so', '*.dll', '*.dylib'))
    for name in ('Cargo.toml', 'Cargo.lock', 'rust-toolchain.toml', 'pyproject.toml',
                 'setup.py', 'MANIFEST.in', 'README.md', 'LICENSE'):
        shutil.copy2(ROOT / name, source / name)
    return source


@pytest.fixture(scope='module')
def rust_tools() -> Tuple[Dict[str, str], str, str]:
    from scripts.build_backend import rust_environment  # noqa: PLC0415

    architecture = 'aarch64' if platform.machine().lower() in ('aarch64', 'arm64') else 'x86_64'
    system = {'darwin': 'apple-darwin', 'linux': 'unknown-linux-gnu', 'win32': 'pc-windows-msvc'}[sys.platform]
    target = architecture + '-' + system
    environment = rust_environment(ROOT, target)
    environment['PYTHONIOENCODING'] = 'utf-8'
    # Archive builds keep Cargo outputs inside their independent source trees.
    # Do not let the checkout's coverage startup register copies as separate runtime
    # sources; the real checkout is fully instrumented by the parent test run.
    for variable in ('CARGO_TARGET_DIR', 'PYTHONPATH', 'COVERAGE_PROCESS_START', 'COVERAGE_FILE'):
        environment.pop(variable, None)
    cargo = shutil.which('cargo', path=environment.get('PATH'))
    assert cargo is not None
    return environment, cargo, target


def test_artifact_build_environment_isolates_outputs_without_changing_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cargo = tmp_path / ('cargo.exe' if os.name == 'nt' else 'cargo')
    cargo.touch()
    cargo.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path))
    inherited = {
        'CARGO_TARGET_DIR': str(tmp_path / 'shared-target'),
        'PYTHONPATH': str(tmp_path / 'checkout'),
        'COVERAGE_PROCESS_START': str(tmp_path / 'coverage.ini'),
        'COVERAGE_FILE': str(tmp_path / '.coverage'),
    }
    for variable, value in inherited.items():
        monkeypatch.setenv(variable, value)

    environment, selected_cargo, _target = inspect.unwrap(rust_tools)()

    assert Path(selected_cargo).samefile(cargo)
    assert all(variable not in environment for variable in inherited)
    assert all(os.environ[variable] == value for variable, value in inherited.items())


def assert_packaged_headers(directory: Path) -> None:
    """The public C header and its Clang module must travel together."""
    for name in ('include/benchset.h', 'include/module.modulemap'):
        assert (directory / name).read_bytes() == (ROOT / name).read_bytes()


def test_unpacked_crate_builds_and_runs_a_public_rust_consumer(
    source_snapshot: Path, rust_tools: Tuple[Dict[str, str], str, str], tmp_path: Path,
) -> None:
    """Compile shipped Rust APIs as an external crate, including the suite fields.

    In-crate tests can access private fields. External progress/sample readers
    protect diagnostics, cancellation, defaults and suite types from accidental
    visibility loss while also checking their useful runtime relationships.
    """
    environment, cargo, _target = rust_tools
    # The separate snapshot includes uncommitted feature work, but excludes all
    # native build products. Cargo's include list determines the shipped files.
    execute([cargo, 'package', '--locked', '--offline', '--allow-dirty', '--no-verify'],
            source_snapshot, environment)
    archive = next((source_snapshot / 'target/package').glob('*.crate'))
    unpacked_directory = tmp_path / 'crate-π-🍓'
    unpacked_directory.mkdir()
    with tarfile.open(archive) as package:
        package.extractall(unpacked_directory)
    unpacked = next(unpacked_directory.glob('benchset-*'))
    assert_packaged_headers(unpacked)
    calibration = json.loads((unpacked / 'native/reference-calibration.json').read_text(encoding='utf-8'))
    assert calibration
    execute([cargo, 'test', '--lib', '--locked', '--offline', '--', '--test-threads=1'],
            unpacked, environment)
    consumer = tmp_path / 'consumer'
    (consumer / 'src').mkdir(parents=True)
    documented_version = re.search(r'^benchset = "([^"]+)"', (unpacked / 'README.md').read_text(encoding='utf-8'), re.MULTILINE)
    assert documented_version is not None
    (consumer / 'Cargo.toml').write_text(
        '[package]\nname = "reference-consumer"\nversion = "0.0.0"\nedition = "2021"\n'
        '[dependencies]\nbenchset = { path = ' + json.dumps(str(unpacked), ensure_ascii=False)
        + ', version = ' + json.dumps(documented_version.group(1)) + ' }\n',
        encoding='utf-8',
    )
    # Extend the published example with a suite check that does no benchmark work.
    example = (unpacked / 'examples/native/rust.rs').read_text(encoding='utf-8')
    suite_check = '''fn inspect_progress(progress: benchset::Progress) {
    let phase: benchset::Phase = progress.phase;
    assert!(progress.workers >= 1);
    assert!((0.0..=1.0).contains(&progress.fraction));
    assert!(progress.phase_elapsed_seconds >= 0.0);
    assert!(progress.phase_duration_seconds >= 0.0);
    println!("Progress {:?}: {}", phase, progress.iterations);
}
fn inspect_sample(sample: &benchset::Sample) {
    assert!(sample.elapsed_seconds >= 0.0 && sample.duration_seconds > 0.0);
    assert_eq!(sample.iterations_per_second, sample.iterations as f64 / sample.duration_seconds);
}
fn main() {
    assert_eq!(benchset::BENCHMARKS.map(|benchmark| benchmark.name()), ["single_core", "multi_core"]);
    assert_eq!(Options::default().warmup.as_secs_f64(), benchset::DEFAULT_WARMUP_SECONDS);
    assert_eq!(Options::default().measurement.as_secs_f64(), benchset::DEFAULT_MEASUREMENT_SECONDS);
    let docs = benchset::benchmarks_docs();
    assert_eq!(docs.len(), 4);
    for name in ["single_core", "multi_core", "memory_bandwidth", "memory_latency"] {
        assert_eq!(docs[name].keys().copied().collect::<Vec<_>>(), ["EN", "RU"]);
    }
    assert!(docs["memory_latency"]["EN"].contains("dependent read"));
    assert!(docs["memory_latency"]["RU"].contains("зависимого чтения"));

    let stop = Cancellation::default();
    let mut active_docs = None;
    let documented_suite = benchset::run_all(
        Options { warmup: Duration::from_secs(10), measurement: Duration::from_millis(50) },
        &stop,
        |benchmark, progress| {
            if matches!(progress.phase, benchset::Phase::Warmup | benchset::Phase::Measurement) {
                assert_eq!(benchmark, Benchmark::SingleCore);
                active_docs = Some(&docs[benchmark.name()]);
                stop.cancel();
            }
        },
    );
    assert_eq!(documented_suite.results.len(), 1);
    let child = &documented_suite.results[0];
    assert_eq!(child.status, Status::Cancelled);
    assert_eq!(active_docs, Some(child.docs));
    assert_eq!(child.docs, &docs["single_core"]);

    let cancelled = Cancellation::default();
    assert!(!cancelled.is_cancelled());
    cancelled.cancel();
    assert!(cancelled.clone().is_cancelled());
    // Public calibration fields must remain accessible outside the crate even
    // when ffi.rs can still read them through pub(crate) visibility.
    let machine: &benchset::ReferenceMachine = &benchset::PI_REFERENCE_MACHINE;
    assert_eq!(machine.cpu_architecture, "aarch64");
    let reference: &benchset::ReferenceRun = &benchset::PI_REFERENCE_RUN;
    assert_eq!(reference.started_at_unix_seconds, 1792767590.517391);
    assert_eq!(reference.start_temperature_c, 41.35);
    assert_eq!(reference.end_temperature_c, 66.65);
    let entries: &[benchset::ReferenceBenchmarkResult] = reference.results;
    assert_eq!(entries.iter().map(|entry| (entry.benchmark, entry.score)).collect::<Vec<_>>(),
               vec![("single_core", 47231.227029007096), ("multi_core", 181953.17419139884)]);
    let suite: benchset::SuiteResult = benchset::run_all(
        Options { warmup: Duration::ZERO, measurement: Duration::ZERO },
        &Cancellation::default(), |_, _| {},
    );
    let results: Vec<benchset::BenchmarkResult> = suite.results;
    let scores: benchset::AggregatedScores = suite.aggregated_scores;
    let full_pi: Option<f64> = scores.pi_equivalent;
    assert_eq!(results.len(), 1);
    assert_eq!(results[0].status, Status::Failed);
    assert!(full_pi.is_none());
    assert!(benchset::SuiteResult::new(results).aggregated_scores.pi_equivalent.is_none());

    let memory = &benchset::PI_MEMORY_REFERENCE_RUN;
    let workloads = benchset::MEMORY_BENCHMARKS;
    assert_eq!(workloads.map(|benchmark| benchmark.name()), ["memory_bandwidth", "memory_latency"]);
    assert_eq!(workloads.map(|benchmark| benchmark.unit()), ["GB/s", "ns/access"]);
    assert_eq!(memory.results.len(), workloads.len());
    let mut memory_results = Vec::new();
    for (benchmark, entry) in workloads.into_iter().zip(memory.results) {
        assert_eq!(benchmark.name(), entry.benchmark);
        assert_eq!(benchmark.reference_score(), entry.score);
        assert!(std::ptr::eq(benchmark.reference_run(), memory));
        let result = run(benchmark, Options { warmup: Duration::ZERO, measurement: Duration::from_millis(250) },
                         &Cancellation::default(), inspect_progress);
        assert_eq!(result.status, Status::Completed, "{}", result.reason);
        assert_eq!(result.benchmark, benchmark);
        assert_eq!(result.docs, &docs[benchmark.name()]);
        assert!(std::ptr::eq(result.reference_run, memory));
        assert!(std::ptr::eq(result.reference_machine, machine));
        let rate = result.iterations as f64 / result.elapsed_seconds;
        let score = result.score.unwrap();
        if benchmark == Benchmark::MemoryBandwidth {
            assert_eq!(score, rate * 393_216.0 / 1e9);
            assert_eq!(result.pi_equivalent, Some(score / entry.score));
        } else {
            assert_eq!(result.workers, 1);
            assert_eq!(score, 1e9 / (rate * 1024.0));
            assert_eq!(result.pi_equivalent, Some(entry.score / score));
        }
        assert!(result.iterations > 0);
        assert_eq!(result.samples.iter().map(|sample| sample.iterations).sum::<u64>(), result.iterations);
        for sample in &result.samples { inspect_sample(sample); }
        memory_results.push(result);
    }
    assert!(benchset::SuiteResult::new(memory_results).aggregated_scores.pi_equivalent.is_none());
    println!("Public Rust memory consumer verified");
'''
    assert example.count('fn main() {') == 1
    diagnostics = '''
    assert_eq!(result.benchmark, Benchmark::SingleCore);
    assert_eq!(result.version, benchset::VERSION);
    assert!(result.workers >= 1);
    assert_eq!((result.warmup_seconds, result.measurement_seconds), (0.1, 0.2));
    assert_eq!(result.samples.iter().map(|sample| sample.iterations).sum::<u64>(), result.iterations);
    for sample in &result.samples { inspect_sample(sample); }
    if let Some(variation) = result.variation_percent { assert!(variation.is_finite() && variation >= 0.0); }
    assert!(!result.unstable || result.variation_percent.is_some());
    println!("Checksum {}", result.checksum);
'''
    client = example.replace('fn main() {', suite_check, 1).replace('_| {}', 'progress| inspect_progress(progress)')
    client = client.replace('    drop(result);', diagnostics + '    drop(result);')
    (consumer / 'src/main.rs').write_text(client, encoding='utf-8')
    output = execute([cargo, 'run', '--offline', '--quiet'], consumer, environment)
    assert 'Public Rust memory consumer verified' in output
    assert 'Reference: Raspberry Pi 5 Model B Rev 1.0' in output
    if 'status: Completed,' in output:
        assert 'pi_equivalent: Some(' in output
    else:
        assert 'status: Failed,' in output
        assert 'reason: "measurement window was too short to complete any work"' in output
        assert 'score: None,' in output
        assert 'pi_equivalent: None,' in output


def test_documented_cancellation_boundary_matches_runner_lifetime() -> None:
    from benchset import BenchmarkResult, BenchmarkRunner, Progress  # noqa: PLC0415
    from tests.helpers import assert_runner_reusable  # noqa: PLC0415

    runner = BenchmarkRunner()
    immediate_reuse: List[BenchmarkResult] = []

    def cancel(progress: Progress) -> None:
        if progress.phase == 'warmup':
            runner.cancel()
            # cancel() has returned, but the active run still owns the runner.
            immediate_reuse.append(runner.run('single_core', warmup_seconds=0, measurement_seconds=0.01))

    result = runner.run('single_core', warmup_seconds=10, measurement_seconds=1, on_progress=cancel)
    assert result.status == 'cancelled'
    assert immediate_reuse
    assert all(value.reason == 'this runner is already running' for value in immediate_reuse)
    assert_runner_reusable(runner)
    # The documented completion boundary must name the awaited call explicitly.
    documentation = ' '.join((ROOT / 'README.md').read_text(encoding='utf-8').split())
    assert 'After `run()` returns, all native workers are joined' in documentation


def test_documentation_checks_ignore_the_default_file_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    original_read_text = Path.read_text

    def read_text(path: Path, encoding: Optional[str] = None, errors: Optional[str] = None) -> str:
        # Exercise the actual file decoder even when this interpreter uses UTF-8 mode.
        return original_read_text(path, encoding='ascii' if encoding is None else encoding, errors=errors)

    monkeypatch.setattr(Path, 'read_text', read_text)
    test_documented_cancellation_boundary_matches_runner_lifetime()


@pytest.mark.parametrize('encoding', ['utf-8', 'ascii', 'cp1251'])
@pytest.mark.parametrize('include_summary', [False, True])
def test_installed_cli_verifier_accepts_supported_stream_encodings(
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...], encoding: str, include_summary: bool,
) -> None:
    """Accept the whole rendered suite, including its summary, in supported encodings.

    Individual records alone cannot reveal a verifier that misreads a valid
    aggregate summary as an extra sample row from the installed CLI.
    """
    from benchset import SuiteResult  # noqa: PLC0415

    text = '\n'.join(render_installed_cli_result(result, encoding) for result in installed_cli_results)
    if include_summary:
        text += render_installed_cli_result(SuiteResult.from_results(installed_cli_results), encoding)
    assert ('\u00d7 pi' if encoding == 'utf-8' else 'x pi') in text
    verify_cli(text)


def render_installed_cli_result(
    result: Union[benchset.BenchmarkResult, benchset.SuiteResult], encoding: str = 'utf-8',
) -> str:
    """Render either result form with the real CLI writer and stream encoding."""
    from benchset import SuiteResult, cli  # noqa: PLC0415

    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding=encoding, newline='\n')
    if isinstance(result, SuiteResult):
        cli.render_suite(result, stream)
    else:
        cli.render(result, stream)
    stream.flush()
    text = buffer.getvalue().decode(encoding)
    stream.detach()
    return text


@pytest.fixture
def installed_cli_results() -> Tuple[benchset.BenchmarkResult, ...]:
    from benchset import PI_REFERENCE_RUN, BenchmarkResult, Sample  # noqa: PLC0415

    return tuple(BenchmarkResult(
        reference.benchmark, status='completed', score=2000,
        pi_equivalent=2000 / reference.score, warmup_seconds=0, measurement_seconds=0.05,
        elapsed_seconds=0.05, workers=1, iterations=100, checksum=7,
        samples=(Sample(0.05, 0.05, 100, 2000),),
    ) for reference in PI_REFERENCE_RUN.results)


@pytest.mark.parametrize(('benchmark', 'unit'), [
    ('memory_bandwidth', 'GB/s'), ('memory_latency', 'ns/access'),
])
def test_installed_cli_verifier_requires_selected_memory_benchmark_and_unit(
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...], benchmark: str, unit: str,
) -> None:
    result = replace(installed_cli_results[0], benchmark=benchmark, unit=unit)
    output = render_installed_cli_result(result)
    verify_cli(output, benchmark=benchmark)
    with pytest.raises(RuntimeError, match='invalid result fields'):
        verify_cli(render_installed_cli_result(replace(result, unit='iterations/s')), benchmark=benchmark)
    with pytest.raises(RuntimeError, match='suite summary'):
        verify_cli(output + 'Full Pi equivalent : 1 x pi\n', benchmark=benchmark)


@pytest.mark.parametrize('control', ['\r', '\x1b'])
def test_installed_cli_verifier_rejects_controls_inside_a_suite_summary(
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...], control: str,
) -> None:
    """Reject terminal controls before a summary can hide them from record parsing.

    Each stream has only one kind of control character; accepting it would hide
    accidental terminal-mode output in an otherwise valid installed CLI run.
    """
    from benchset import SuiteResult  # noqa: PLC0415

    summary = render_installed_cli_result(SuiteResult.from_results(installed_cli_results))
    output = '\n'.join(render_installed_cli_result(result) for result in installed_cli_results)
    output += summary.replace(' : ', ' : ' + control, 1)
    with pytest.raises(RuntimeError):
        verify_cli(output)


@pytest.mark.parametrize('completed_count', [0, 1, 2])
def test_installed_cli_verifier_accepts_windows_line_endings(
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...], completed_count: int,
) -> None:
    """Normalize CRLF in complete success/no-work streams, including the summary."""
    from benchset import SuiteResult  # noqa: PLC0415

    results = installed_cli_results[:completed_count]
    output = '\n'.join(render_installed_cli_result(result)
                       for result in installed_cli_results[:completed_count])
    errors = ''
    if completed_count < 2:
        failed = replace(installed_cli_results[completed_count], status='failed',
                         reason='measurement window was too short to complete any work',
                         score=None, pi_equivalent=None, iterations=0, checksum=0, samples=())
        errors = render_installed_cli_result(failed)
        results += (failed,)
    summary = render_installed_cli_result(SuiteResult.from_results(results))
    if completed_count < 2:
        errors += summary
    else:
        output += summary
    verify_cli(output.replace('\n', '\r\n'), errors.replace('\n', '\r\n'), int(completed_count < 2))


@pytest.mark.parametrize('encoding', ['utf-8', 'ascii', 'cp1251'])
@pytest.mark.parametrize('completed_count', [0, 1, 2])
@pytest.mark.parametrize('zero_sample', [False, True])
def test_installed_cli_verifier_accepts_only_completed_prefix_or_exact_no_work(
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...], encoding: str, completed_count: int, zero_sample: bool,
) -> None:
    """Accept complete CLI streams for success or an honest stopped no-work suite.

    A failure summary belongs on stderr after the failed record; omitting it
    from fixtures can hide rejection of valid output on slow or loaded hosts.
    """
    from benchset import Sample, SuiteResult  # noqa: PLC0415

    results = installed_cli_results[:completed_count]
    output = '\n'.join(render_installed_cli_result(result, encoding)
                       for result in installed_cli_results[:completed_count])
    errors = ''
    if completed_count < 2:
        failed = replace(
            installed_cli_results[completed_count], status='failed',
            reason='measurement window was too short to complete any work',
            score=None, pi_equivalent=None, iterations=0, checksum=0,
            samples=(Sample(0.05, 0.05, 0, 0),) if zero_sample else (),
        )
        errors = render_installed_cli_result(failed, encoding)
        results += (failed,)
    summary = render_installed_cli_result(SuiteResult.from_results(results), encoding)
    if completed_count < 2:
        errors += summary
    else:
        output += summary
    verify_cli(output, errors, int(completed_count < 2))


@pytest.mark.parametrize('mutation', [
    'generic failure', 'nonzero iterations', 'present ratio', 'present score',
    'present variation', 'unstable', 'nonzero sample', 'wrong status',
    'wrong order', 'wrong duration', 'wrong warmup', 'extra stderr',
    'failure exit zero', 'failure exit two', 'success exit one', 'success exit minus one',
    'missing success', 'continued after failure',
])
def test_installed_cli_verifier_rejects_other_failures_and_invalid_stop_behavior(
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...], mutation: str,
) -> None:
    from benchset import Sample  # noqa: PLC0415

    first, second = installed_cli_results
    failed = replace(second, status='failed', reason='measurement window was too short to complete any work',
                     score=None, pi_equivalent=None, iterations=0, checksum=0, samples=())
    variants = {
        'generic failure': replace(failed, reason='unexpected native failure'),
        'nonzero iterations': replace(failed, iterations=1),
        'present ratio': replace(failed, pi_equivalent=0.0),
        'present score': replace(failed, score=0.0),
        'present variation': replace(failed, variation_percent=0.0),
        'unstable': replace(failed, unstable=True),
        'nonzero sample': replace(failed, samples=(Sample(0.05, 0.05, 1, 20),)),
        'wrong status': replace(failed, status='cancelled'),
        'wrong order': replace(failed, benchmark='single_core'),
        'wrong duration': replace(failed, measurement_seconds=0.06),
        'wrong warmup': replace(failed, warmup_seconds=0.01),
    }
    failed = variants.get(mutation, failed)
    output, errors, code = render_installed_cli_result(first), render_installed_cli_result(failed), 1
    if mutation == 'extra stderr':
        errors += 'unexpected native failure\n'
    elif mutation == 'failure exit zero':
        code = 0
    elif mutation == 'failure exit two':
        code = 2
    elif mutation in ('success exit one', 'success exit minus one'):
        output, errors = output + '\n' + render_installed_cli_result(second), ''
        if mutation == 'success exit minus one':
            code = -1
    elif mutation == 'missing success':
        errors, code = '', 0
    elif mutation == 'continued after failure':
        output += '\n' + render_installed_cli_result(second)
    with pytest.raises(RuntimeError):
        verify_cli(output, errors, code)


@pytest.mark.parametrize(('field', 'value'), [
    ('Reference machine', 'another reference'), ('Unit', 'operations'),
    ('Workers', '0'), ('Workers', '-1'), ('Workers', 'unknown'),
    ('Warmup seconds', '0.1'), ('Measurement seconds', '0.06'),
    ('Status', 'failed'), ('Success', 'False'),
    ('Pi equivalent', '1 x other'), ('Pi equivalent', '1'),
    ('Pi equivalent', '0 x pi'), ('Pi equivalent', '-1 x pi'),
    ('Pi equivalent', 'nan x pi'), ('Pi equivalent', 'inf x pi'),
    ('Version', None), ('duplicate', None), ('extra', None),
])
def test_installed_cli_verifier_rejects_corrupted_completed_result_fields(
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...], field: str, value: Optional[str],
) -> None:
    """Reject plausible CLI regressions before declaring an installed build healthy.

    Correct stop behavior is insufficient when a completed record loses fields,
    duplicates a key, changes its reference/unit, or emits a nonpositive/nonfinite
    multiplier. Only the selected field changes so another error cannot mask it.
    """
    first, second = installed_cli_results
    section = render_installed_cli_result(first)
    if field == 'duplicate':
        section = section.replace('Samples:\n', 'Version : duplicate\nSamples:\n')
    elif field == 'extra':
        section = section.replace('Samples:\n', 'Unexpected : value\nSamples:\n')
    else:
        pattern = r'^\s*' + re.escape(field) + r'\s+ : .*\n'
        section, count = re.subn(pattern, '' if value is None else field + ' : ' + value + '\n',
                                section, count=1, flags=re.MULTILINE)
        assert count == 1
    with pytest.raises(RuntimeError):
        verify_cli(section + '\n' + render_installed_cli_result(second))


@pytest.mark.parametrize(('elapsed', 'duration', 'iterations', 'rate'), [
    (-1, 1, 0, 0), (0, 0, 0, 0), (0, -1, 0, 0),
    (0, 1, -1, 0), (0, 1, 0, -1), (0, 1, 0, 1),
    (float('nan'), 1, 0, 0), (0, float('nan'), 0, 0),
    (0, 1, 0, float('nan')), (0, 1, 0, float('inf')),
])
@pytest.mark.parametrize('damaged_index', [0, 1, 2])
def test_installed_cli_verifier_requires_zero_work_samples_with_valid_time_windows(  # noqa: PLR0913 — Independent components and history positions.
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...],
    elapsed: float, duration: float, iterations: int, rate: float, damaged_index: int,
) -> None:
    """Allow an honest short-window failure without accepting malformed sample data.

    Each case changes one sample component, protecting the time/rate conditions
    individually rather than rejecting only a row whose every value is wrong.
    Put that row at every position so checking only the last sample cannot hide
    malformed earlier history behind a valid final sample.
    """
    from benchset import Sample  # noqa: PLC0415

    first, second = installed_cli_results
    samples = [Sample(0.01, 0.01, 0, 0), Sample(0.02, 0.01, 0, 0), Sample(0.05, 0.03, 0, 0)]
    samples[damaged_index] = Sample(elapsed, duration, iterations, rate)
    failed = replace(second, status='failed', reason='measurement window was too short to complete any work',
                     score=None, pi_equivalent=None, iterations=0, checksum=0, samples=tuple(samples))
    with pytest.raises(RuntimeError):
        verify_cli(render_installed_cli_result(first), render_installed_cli_result(failed), 1)


@pytest.mark.parametrize('damage', ['wrong header', 'missing rows'])
def test_installed_cli_verifier_requires_a_recognizable_nonempty_sample_table(
    installed_cli_results: Tuple[benchset.BenchmarkResult, ...], damage: str,
) -> None:
    """Require both a known table header and data rows for a reported no-work sample.

    Start with a valid failure record and change only its table structure so
    invalid numeric values cannot mask either missing structural requirement.
    """
    from benchset import Sample  # noqa: PLC0415

    first, second = installed_cli_results
    failed = replace(second, status='failed', reason='measurement window was too short to complete any work',
                     score=None, pi_equivalent=None, iterations=0, checksum=0,
                     samples=(Sample(0.05, 0.05, 0, 0),))
    prefix, samples = render_installed_cli_result(failed).split('Samples:\n', 1)
    rows = samples.splitlines()
    if damage == 'wrong header':
        rows[0] = 'unrecognized | sample | table | header'
    else:
        rows = rows[:1]
    with pytest.raises(RuntimeError):
        verify_cli(render_installed_cli_result(first), prefix + 'Samples:\n' + '\n'.join(rows) + '\n', 1)


@pytest.mark.parametrize(('failure', 'target'), [
    ('no work', None),
    ('generic failure', 'single_core'), ('nonzero work', 'multi_core'),
    ('generic failure', 'memory_bandwidth'), ('nonzero work', 'memory_latency'),
])
def test_installed_api_check_visits_all_workloads_and_accepts_only_exact_no_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str, target: Optional[str],
) -> None:
    import ctypes  # noqa: PLC0415

    import benchset  # noqa: PLC0415

    calls: List[str] = []

    def execute(name: str, **_options: object) -> benchset.BenchmarkResult:
        if name == 'unknown':
            return benchset.BenchmarkResult(name, reason='unknown benchmark: unknown')
        calls.append(name)
        reason = ('unexpected native failure' if name == target and failure == 'generic failure'
                  else 'measurement window was too short to complete any work')
        return benchset.BenchmarkResult(name, reason=reason, iterations=int(name == target and failure == 'nonzero work'))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(benchset, 'run', execute)
    # Also restore the temporary import guard if a consumer assertion fails.
    monkeypatch.setattr(ctypes, 'CDLL', ctypes.CDLL)
    workloads = ['single_core', 'multi_core', 'memory_bandwidth', 'memory_latency']
    if target is None:
        original = benchset.BenchmarkRunner.run

        def start_in_measurement(runner: benchset.BenchmarkRunner, name: str, **options: Any) -> benchset.BenchmarkResult:
            options.update(warmup_seconds=0, measurement_seconds=10)
            return original(runner, name, **options)

        monkeypatch.setattr(benchset.BenchmarkRunner, 'run', start_in_measurement)
        scope: Dict[str, Any] = {}
        exec(INSTALLED_API_CHECK_ARGUMENT, scope)
        assert calls == workloads
        assert scope['events'][0].phase == 'measurement'
    else:
        with pytest.raises(AssertionError):
            exec(INSTALLED_API_CHECK_ARGUMENT, {})
        assert calls == workloads[:max(2, workloads.index(target) + 1)]


def test_installed_api_check_rejects_empty_progress_docs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import ctypes  # noqa: PLC0415

    from benchset._native import CProgress, Native  # noqa: PLC0415

    original = Native.progress

    def erase_docs(name: str, value: CProgress) -> benchset.Progress:
        event = original(name, value)
        event.docs.clear()
        return event

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Native, 'progress', staticmethod(erase_docs))
    monkeypatch.setattr(ctypes, 'CDLL', ctypes.CDLL)
    scope: Dict[str, Any] = {}
    with pytest.raises(AssertionError):
        exec(INSTALLED_API_CHECK, scope)
    assert scope['cancelled'].status == 'cancelled'
    assert scope['events']
    assert all(not event.docs for event in scope['events'])


@pytest.fixture
def bumped_source_snapshot(source_snapshot: Path, tmp_path: Path) -> Path:
    from scripts.version import read_version  # noqa: PLC0415

    versioned_source = tmp_path / 'versioned-source'
    shutil.copytree(source_snapshot, versioned_source, ignore=shutil.ignore_patterns('target', 'build', 'dist'))
    configuration = versioned_source / 'pyproject.toml'
    original_version = read_version(versioned_source)
    # A real future bump starts by editing only the canonical Python manifest.
    configuration.write_text(configuration.read_text(encoding='utf-8').replace(
        'version = "' + original_version + '"', 'version = "9.8.7"', 1,
    ), encoding='utf-8')
    return versioned_source


@pytest.mark.parametrize('hook', [
    'get_requires_for_build_sdist', 'prepare_metadata_for_build_wheel', 'prepare_metadata_for_build_editable',
])
def test_python_build_hooks_synchronize_versions_before_metadata(
    bumped_source_snapshot: Path, rust_tools: Tuple[Dict[str, str], str, str], tmp_path: Path, hook: str,
) -> None:
    from scripts.version import sync_version  # noqa: PLC0415

    environment, _cargo, _target = rust_tools
    metadata = tmp_path / 'metadata'
    metadata.mkdir()
    program = 'from scripts import build_backend; build_backend.' + hook
    program += '(' + repr(str(metadata)) + ')' if hook.startswith('prepare_') else '()'
    execute([sys.executable, '-c', program], bumped_source_snapshot, environment)
    assert sync_version(bumped_source_snapshot, check=True) == '9.8.7'
    if hook.startswith('prepare_'):
        description = next(metadata.glob('*.dist-info/METADATA')).read_text(encoding='utf-8')
        assert '\nVersion: 9.8.7\n' in description


@pytest.mark.parametrize('script', ['build_native.py', 'package_native.py'])
def test_native_build_entrypoints_synchronize_before_invoking_cargo(
    bumped_source_snapshot: Path, rust_tools: Tuple[Dict[str, str], str, str], script: str,
) -> None:
    from scripts.version import sync_version  # noqa: PLC0415

    environment, _cargo, target = rust_tools
    command = [sys.executable, 'scripts/' + script]
    if script == 'package_native.py':
        command.extend(['--target', target])
    execute(command, bumped_source_snapshot, environment)
    assert sync_version(bumped_source_snapshot, check=True) == '9.8.7'
    filename = 'benchset.dll' if sys.platform == 'win32' else (
        'libbenchset.dylib' if sys.platform == 'darwin' else 'libbenchset.so'
    )
    library = bumped_source_snapshot / (
        'benchset/_native' if script == 'build_native.py' else 'release-artifacts/' + target + '/lib'
    ) / filename
    program = ('import ctypes; lib = ctypes.CDLL(' + repr(str(library)) + '); '
               'lib.benchset_version.restype = ctypes.c_char_p; assert lib.benchset_version() == b"9.8.7"')
    execute([sys.executable, '-c', program], bumped_source_snapshot, environment)


def test_sdist_builds_an_installable_wheel_with_api_and_both_cli_entrypoints(
    bumped_source_snapshot: Path, rust_tools: Tuple[Dict[str, str], str, str], tmp_path: Path,
) -> None:
    """Build real distributions outside the checkout and replace stale source metadata.

    Poisoning the checked snapshot ensures the installed wheel consumes freshly
    compiled Rust data rather than merely shipping a matching historical copy.
    """
    environment, _cargo, _target = rust_tools
    (bumped_source_snapshot / 'benchset/_metadata.json').write_text('{"stale": true}\n', encoding='utf-8')
    sdists = tmp_path / 'sdists'
    execute([sys.executable, '-m', 'build', '--sdist', '--outdir', str(sdists)],
            bumped_source_snapshot, environment)
    archive = next(sdists.glob('*.tar.gz'))
    assert archive.name == 'benchset-9.8.7.tar.gz'
    unpacked = tmp_path / 'unpacked'
    unpacked.mkdir()
    with tarfile.open(archive) as package:
        package.extractall(unpacked)
    source = next(unpacked.iterdir())
    assert_packaged_headers(source)
    assert (source / 'native/build.rs').is_file()
    assert (source / 'native/src/catalog.rs').is_file()
    assert (source / 'benchset/_metadata.json').is_file()
    calibration = json.loads((source / 'native/reference-calibration.json').read_text(encoding='utf-8'))
    wheels = tmp_path / 'wheels'
    # Build from the unpacked sdist, whose manifest may differ from the checkout.
    execute([sys.executable, '-m', 'build', '--wheel', '--outdir', str(wheels), str(source)],
            tmp_path, environment)
    wheel = next(wheels.glob('*.whl'))
    assert wheel.name.startswith('benchset-9.8.7-')
    with zipfile.ZipFile(wheel) as package:
        assert {'benchset/py.typed', 'benchset/reference.py', 'benchset/models.py',
                'benchset/_metadata.py', 'benchset/_metadata.json'} <= set(package.namelist())
        metadata = json.loads(package.read('benchset/_metadata.json'))
        assert metadata['reference_machine']['cpu_cores'] == 4
        assert metadata['memory_reference_run'] == calibration['memory']['run']
        assert metadata['benchmarks_docs'] == json.loads(
            (ROOT / 'benchset/_metadata.json').read_text(encoding='utf-8'),
        )['benchmarks_docs']
    virtualenv = tmp_path / 'venv'
    venv.EnvBuilder(with_pip=True, symlinks=os.name != 'nt').create(virtualenv)
    python = virtualenv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    console = virtualenv / ('Scripts/benchset.exe' if os.name == 'nt' else 'bin/benchset')
    execute([str(python), '-m', 'pip', 'install', str(wheel)], tmp_path, environment)
    consumer = tmp_path / 'consumer'
    consumer.mkdir()
    # Every subprocess runs outside both source trees with no PYTHONPATH.
    execute([str(python), '-c', INSTALLED_API_CHECK_ARGUMENT], consumer, environment)
    installed_path = execute([str(python), '-c', 'import benchset; print(benchset.__file__)'],
                             consumer, environment).strip()
    assert virtualenv.resolve() in Path(installed_path).resolve().parents
    for invocation in ([str(console)], [str(python), '-m', 'benchset']):
        assert execute([*invocation, '--version'], consumer, environment) == '9.8.7\n'
        for benchmark, duration in ((None, '0.05'), ('memory_bandwidth', '0.25'), ('memory_latency', '0.25')):
            selection = [] if benchmark is None else ['--bench', benchmark]
            result = subprocess.run([*invocation, *selection, '--warmup', '0', '--duration', duration],
                                    cwd=consumer, env=environment, capture_output=True,
                                    encoding='utf-8', check=False, timeout=300)
            if benchmark is not None:
                assert result.returncode == 0, result.stderr
            verify_cli(result.stdout, result.stderr, result.returncode, float(duration), benchmark=benchmark)
    execute([str(python), '-m', 'pip', 'check'], consumer, environment)


@pytest.mark.parametrize('legacy_pip', [False, pytest.param(True, marks=pytest.mark.skipif(
    sys.version_info[:2] != (3, 8), reason='The pip bundled with Windows Python 3.8 predates PEP 660',
))])
def test_editable_install_builds_the_native_version_from_pyproject(
    bumped_source_snapshot: Path, rust_tools: Tuple[Dict[str, str], str, str], tmp_path: Path, legacy_pip: bool,
) -> None:
    environment, _cargo, _target = rust_tools
    virtualenv = tmp_path / 'editable-venv'
    venv.EnvBuilder(with_pip=True, symlinks=os.name != 'nt').create(virtualenv)
    python = virtualenv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if legacy_pip:
        execute([str(python), '-m', 'pip', 'install', 'pip==21.1.1'], tmp_path, environment)
    for expected_version in ('9.8.7', '9.8.8'):
        if expected_version == '9.8.8':
            configuration = bumped_source_snapshot / 'pyproject.toml'
            configuration.write_text(configuration.read_text(encoding='utf-8').replace(
                'version = "9.8.7"', 'version = "9.8.8"', 1,
            ), encoding='utf-8')
        execute([str(python), '-m', 'pip', 'install', '--editable', str(bumped_source_snapshot)], tmp_path, environment)
        execute([str(python), '-c', '''
from benchset import __version__
from benchset._native import Native
assert __version__ == ''' + repr(expected_version) + '''
assert Native().lib.benchset_version() == ''' + repr(expected_version.encode('ascii')) + '\n'], tmp_path, environment)


@pytest.fixture(scope='module')
def native_bundle(source_snapshot: Path, rust_tools: Tuple[Dict[str, str], str, str],
                  tmp_path_factory: pytest.TempPathFactory) -> Path:
    environment, _cargo, target = rust_tools
    execute([sys.executable, 'scripts/package_native.py', '--target', target], source_snapshot, environment)
    archive = source_snapshot / 'release-artifacts' / ('benchset-' + target + '.zip')
    directory = tmp_path_factory.mktemp('native-bundle')
    with zipfile.ZipFile(archive) as package:
        package.extractall(directory)
    assert_packaged_headers(directory)
    assert json.loads((directory / 'native/reference-calibration.json').read_text(encoding='utf-8'))
    return directory


@pytest.mark.skipif(sys.platform != 'darwin', reason='Mach-O install names and code signing')
@pytest.mark.parametrize('target', ['aarch64-apple-darwin', 'x86_64-apple-darwin'])
def test_macos_native_zip_has_expected_exports_install_name_and_signature(
    source_snapshot: Path, rust_tools: Tuple[Dict[str, str], str, str], tmp_path: Path, target: str,
) -> None:
    environment, _cargo, _host = rust_tools
    execute([sys.executable, 'scripts/package_native.py', '--target', target], source_snapshot, environment)
    archive = source_snapshot / 'release-artifacts' / ('benchset-' + target + '.zip')
    with zipfile.ZipFile(archive) as package:
        package.extractall(tmp_path)
    library = tmp_path / 'lib/libbenchset.dylib'
    identity = execute(['otool', '-D', str(library)], tmp_path, dict(os.environ))
    assert identity.splitlines()[1:] == ['@rpath/libbenchset.dylib']
    execute(['codesign', '--verify', '--strict', str(library)], tmp_path, dict(os.environ))

    architecture = 'arm64' if target.startswith('aarch64-') else 'x86_64'
    # A plain #include still compiles if the archive loses its Clang module.
    for suffix in ('c', 'cpp', 'm'):
        directive = '@import CBenchset;' if suffix == 'm' else '#pragma clang module import CBenchset'
        (tmp_path / ('consumer.' + suffix)).write_text(
            directive + '\nint main(void) { return benchset_abi_version() != BENCHSET_ABI_VERSION; }\n',
            encoding='utf-8',
        )
    execute(['clang', '-arch', architecture, '-fmodules', '-fcxx-modules', '-fmodules-cache-path=modules', '-Iinclude',
             '-fsyntax-only', 'consumer.c', 'consumer.cpp', 'consumer.m'], tmp_path, environment)

    library = tmp_path / 'lib/libbenchset.a'
    # Inspect the exported machine-code symbols. Rust's archive also ships
    # auxiliary bitcode that an older Apple LLVM reader cannot parse.
    symbols = execute(['nm', '--no-llvm-bc', '-arch', architecture, '-gU', str(library)],
                      tmp_path, environment)
    exported = {line.split()[-1] for line in symbols.splitlines() if line.split()}
    for name in ('benchset_reference_machine', 'benchset_reference_run',
                 'benchset_reference_result', 'benchset_result_v2', 'benchset_result_v3',
                 'benchset_reference_run_for', 'benchset_reference_result_for',
                 'benchset_benchmark_unit', 'benchset_benchmark_match_catalog',
                 'benchset_benchmarks_docs', 'benchset_benchmark_docs',
                 'benchset_result_v4', 'benchset_suite_result_v2', 'benchset_run_all_observed'):
        assert '_' + name in exported, (architecture, name)


def test_unpacked_native_zip_links_its_public_header_and_library(
    native_bundle: Path, tmp_path: Path,
) -> None:
    """Run native consumers and verify the C example reports real progress and Pi units.

    Linking alone cannot detect a correct callback/result displayed with the
    wrong percentage or ratio. The comparison permits the example's deliberate
    decimal rounding, and honest no-work runs retain their exact failure reason.
    """
    from tests.test_reference_native import compile_and_run_consumer  # noqa: PLC0415

    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    lookup = re.search(r'`(benchset_reference_result_for\(result\.[^`\n]+\))`', readme)
    assert lookup is not None
    documented_example = tmp_path / 'documented-lookup.c'
    documented_example.write_text('''
#include "benchset.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

int main(void) {
    BenchsetConfig config;
    assert(benchset_default_config(&config));
    config.benchmark = BENCHSET_MEMORY_LATENCY;
    config.measurement_seconds = 0;
    BenchsetHandle *handle = benchset_create();
    assert(handle);
    assert(benchset_run(handle, &config, NULL, NULL) == BENCHSET_FAILED);
    BenchsetResultV4 result;
    assert(benchset_result_v4(handle, &result, sizeof(result)));
    benchset_free(handle);
    uint64_t index = 0;
    BenchsetReferenceBenchmarkResult entry;
    assert(''' + lookup.group(1) + ''');
    assert(strcmp(entry.benchmark, "memory_bandwidth") == 0);
    puts("Documented V4 lookup passed");
    return 0;
}
''', encoding='utf-8')

    extra: Tuple[str, ...]
    # Keep the matrix in one test so xdist also builds this native ZIP only once.
    for linkage in ('dynamic', 'static'):
        if linkage == 'static':
            filename = 'benchset.lib' if os.name == 'nt' else 'libbenchset.a'
            # System dependencies of Rust's static standard library; the dynamic
            # library already records its own dependencies.
            extra = () if os.name == 'nt' else (
                ('-liconv',) if sys.platform == 'darwin' else ('-ldl', '-lpthread', '-lm', '-lrt', '-lutil')
            )
        else:
            filename = 'benchset.dll' if os.name == 'nt' else (
                'libbenchset.dylib' if sys.platform == 'darwin' else 'libbenchset.so'
            )
            extra = ()
        for source, message in (
            ('tests/native/reference.c', 'C ABI 1 reference smoke passed'),
            ('tests/native/reference.cpp', 'C++ ABI 1 reference smoke passed'),
            ('tests/native/suite.c', 'C full suite smoke passed'),
            ('tests/native/legacy_v1.c', 'legacy ABI 1 consumer remains compatible'),
            ('tests/native/legacy_v2.c', 'legacy V2 result consumer remains compatible'),
            (str(documented_example), 'Documented V4 lookup passed'),
            ('examples/native/c.c', 'Reference: Raspberry Pi 5 Model B Rev 1.0 (pi)'),
        ):
            directory = tmp_path / linkage / Path(source).name
            directory.mkdir(parents=True)
            label = linkage + ' ' + source
            try:
                result = compile_and_run_consumer(
                    ROOT / source, native_bundle / 'include', native_bundle / 'lib' / filename, directory,
                    extra_link_args=extra,
                    allow_no_work=source == 'examples/native/c.c',
                )
            except AssertionError as error:
                raise AssertionError(label + ': ' + str(error)) from error
            assert message in result.stdout, label + ': ' + result.stdout
            if source == 'examples/native/c.c':
                frames = re.findall(r'^phase=(\d+) progress=([\d.]+)%$', result.stdout, re.MULTILINE)
                assert frames
                assert all(0 <= float(percent) <= 100 for _phase, percent in frames)
                assert int(frames[-1][0]) == (3 if result.returncode == 0 else 5)
                if result.returncode == 0:
                    assert float(frames[-1][1]) == 100
                    record = re.search(r'benchset \S+: ([\d.eE+-]+) iterations/s, ([\d.eE+-]+) x pi', result.stdout)
                    assert record is not None
                    score, equivalent = map(float, record.groups())
                    assert score > 0
                    assert equivalent > 0
                    assert math.isclose(equivalent, score / 47231.227029007096,
                                        rel_tol=5e-6, abs_tol=0.000501 / 47231.227029007096)
