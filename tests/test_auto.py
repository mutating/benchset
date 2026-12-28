"""Precision-controlled runs across the Python and CLI boundaries."""

import copy
import copyreg
import ctypes
import io
import json
import math
import pickle
import subprocess
import sys
from dataclasses import (
    FrozenInstanceError,
    asdict,
    dataclass,
    field,
    make_dataclass,
    replace,
)
from functools import partial, wraps
from inspect import getfullargspec, signature
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Type
from unittest.mock import create_autospec, patch

import pytest

from benchset import (
    BENCHMARKS,
    DEFAULT_AUTO_MAX_SECONDS,
    DEFAULT_CONFIDENCE_PERCENT,
    DEFAULT_MAX_DEVIATION_PERCENT,
    DEFAULT_WARMUP_SECONDS,
    MEMORY_BENCHMARKS,
    BenchmarkResult,
    BenchmarkRunner,
    Progress,
    Sample,
    api,
    cli,
    run,
    run_all,
)
from benchset._native import CSuiteResult, Native, _Auto
from tests.helpers import LEGACY_RESULT_FIELDS, legacy_result_args


def test_fixed_mode_keeps_requested_duration_separate_from_elapsed() -> None:
    """Keep numeric requests independent of elapsed time and free of automatic targets, including after edits."""
    result = run('single_core', warmup_seconds=0, measurement_seconds=.1)
    assert result.success
    assert result.mode == result.measurement_seconds == .1
    assert result.elapsed_seconds >= .1
    assert result.max_deviation_percent is result.confidence_percent is result.target_met is None
    assert replace(result, measurement_seconds=3).mode == 3
    assert run('bad').mode == 60
    assert BenchmarkResult('single_core', measurement_seconds=1.25).mode == 1.25


def test_snapshot_constructors_skip_discovery_only_when_they_accept_docs() -> None:
    """Stock snapshots already handle docs, so creating or copying them needs no search for a generated initializer.

    Reject that search on the ordinary path, then replace the result constructor
    with one lacking docs to check that a forwarded row still gets adapted.
    """
    docs = {'EN': 'custom'}
    with patch('benchset.models._generated_initializer', side_effect=AssertionError('unnecessary lookup')):
        result = BenchmarkResult('single_core', mode='auto')
        progress = Progress('single_core', 'measurement', 1, 0., 0., 1., 0)
        assert replace(result).mode == 'auto'
        assert Progress(**asdict(progress)).docs == progress.docs

    original = BenchmarkResult.__init__

    def custom(self: BenchmarkResult, benchmark: str) -> None:
        original(self, benchmark)

    with patch.object(BenchmarkResult, '__init__', custom):
        assert BenchmarkResult('single_core', docs=docs).docs == docs


def test_fixed_handle_needs_no_auto_buffer_and_keeps_its_mode() -> None:
    """Cancel before starting to publish a fixed result without running workers.

    The fixed reader should skip the automatic buffer. A reader configured
    for auto must still honor the mode stored on that same native handle.
    """
    fixed = Native()
    handle = fixed.create()
    try:
        fixed.cancel(handle)
        with patch('benchset._native.CMeasurement', side_effect=AssertionError('unexpected auto buffer')):
            result = fixed.execute(handle, 'single_core', 0, 7, None)
        assert (result.status, result.mode) == ('cancelled', 7)
        assert Native(_Auto()).result(handle, 'single_core', []) == result
    finally:
        fixed.free(handle)


@dataclass(frozen=True)
class _TaggedResult(BenchmarkResult):
    tag: str = 'original'


@pytest.mark.parametrize('model', [BenchmarkResult, _TaggedResult])
@pytest.mark.parametrize('met', [True, False, None])
def test_replace_preserves_automatic_measurement_and_allows_explicit_changes(
    model: Type[BenchmarkResult], met: Optional[bool],
) -> None:
    """Copy both base and derived automatic records before and after pickling. Editing a copy must leave the source intact."""
    item = model('memory_latency', status='cancelled' if met is None else 'completed',
                 measurement_seconds=0, elapsed_seconds=7.25, mode='auto',
                 max_deviation_percent=2.5, confidence_percent=99, target_met=met)
    clone = replace(item, reason='saved')
    assert type(clone) is model
    assert asdict(clone) == {**asdict(item), 'reason': 'saved'}
    restored: BenchmarkResult = pickle.loads(pickle.dumps(item))
    edited = replace(restored, max_deviation_percent=4, confidence_percent=90, target_met=False)
    assert asdict(edited) == {
        **asdict(item), 'max_deviation_percent': 4, 'confidence_percent': 90, 'target_met': False,
    }
    assert (item.max_deviation_percent, item.confidence_percent, item.target_met) == (2.5, 99, met)


class _InheritedResult(BenchmarkResult):
    pass


@pytest.mark.parametrize('model', [BenchmarkResult, _TaggedResult, _InheritedResult])
def test_replace_can_switch_policy(model: Type[BenchmarkResult]) -> None:
    """Switch modes without retaining targets or a verdict. Subclass equality can omit these fields."""
    fixed = model('single_core', measurement_seconds=20)
    automatic = replace(fixed, mode='auto', confidence_percent=99, max_deviation_percent=3, target_met=True)
    assert (automatic.mode, automatic.confidence_percent, automatic.max_deviation_percent, automatic.target_met) == ('auto', 99, 3, True)
    expected = replace(fixed, measurement_seconds=30)
    switched = replace(automatic, mode=30, measurement_seconds=30)
    assert switched == expected
    assert switched.mode == expected.mode == 30
    assert switched.max_deviation_percent is switched.confidence_percent is switched.target_met is None


@pytest.mark.parametrize('name', [*BENCHMARKS, *MEMORY_BENCHMARKS])
def test_short_auto_run_reports_the_limit_without_claiming_precision(name: str) -> None:
    """Cap every workload before five samples to check elapsed time, events, serialization and a usable unqualified score."""
    events: List[Progress] = []
    result = run(name, measurement_seconds='auto', max_measurement_seconds=.15, on_progress=events.append)
    assert result.success, result.reason
    assert result.warmup_seconds == 0
    assert result.mode == 'auto'
    assert result.measurement_seconds == .15
    assert result.elapsed_seconds >= .15
    assert result.max_deviation_percent == DEFAULT_MAX_DEVIATION_PERCENT == 5
    assert result.confidence_percent == DEFAULT_CONFIDENCE_PERCENT == 95
    assert result.target_met is False
    assert result.score is not None
    assert result.pi_equivalent is not None
    assert [e.phase for e in events if e.phase != 'measurement'] == ['completed']
    assert events[-1].fraction == 1.0
    assert events[-1].phase_elapsed_seconds == result.elapsed_seconds
    assert all(e.phase_duration_seconds == .15 for e in events)
    assert sum(s.iterations for s in result.samples) == result.iterations
    assert sum(s.duration_seconds for s in result.samples) == pytest.approx(result.elapsed_seconds)
    data = asdict(result)
    assert data['mode'] == 'auto'
    assert data['target_met'] is False
    assert asdict(pickle.loads(pickle.dumps(result))) == data
    assert asdict(replace(result)) == data
    assert BenchmarkResult(**vars(result)) == result


@pytest.mark.parametrize('unlimited', [True, False])
def test_automatic_settings_are_retained_even_when_cancelled(unlimited: bool) -> None:
    """Cancel at the first event to check that optional warmup and an unlimited deadline are distinct and reusable."""
    events: List[Progress] = []
    runner = BenchmarkRunner()

    def cancel(progress: Progress) -> None:
        events.append(progress)
        runner.cancel()

    if unlimited:
        result = runner.run('single_core', measurement_seconds='auto', max_measurement_seconds=None,
                            on_progress=cancel)
        assert events[0].phase == 'measurement'
        assert events[0].fraction == 0.0
        assert result.measurement_seconds == 0
    else:
        result = runner.run('single_core', measurement_seconds='auto', warmup_seconds=120, on_progress=cancel)
        assert events[0].phase == 'warmup'
        assert result.measurement_seconds == DEFAULT_AUTO_MAX_SECONDS == 120
        assert result.elapsed_seconds == 0
    assert result.mode == 'auto'
    assert result.status == 'cancelled'
    assert result.target_met is result.score is result.pi_equivalent is None
    assert runner.run('single_core', warmup_seconds=0, measurement_seconds=.1).success


def test_unlimited_suite_keeps_cancellation_when_validating_the_child() -> None:
    """Cancel the public suite via its runner so child validation sees a normal cancellation.

    An unlimited window uses zero in the native configuration. Checking it
    as a fixed duration would replace the cancelled child with a failure.
    """
    runner = BenchmarkRunner()
    with patch.object(api, 'BenchmarkRunner', return_value=runner):
        suite = run_all(measurement_seconds='auto', max_measurement_seconds=None,
                        on_progress=lambda _: runner.cancel())
    child, = suite.results
    assert (child.status, child.mode, child.measurement_seconds) == ('cancelled', 'auto', 0)
    assert child.target_met is None


def test_auto_suite_uses_a_fresh_window_for_each_child_and_preserves_aggregation() -> None:
    """Verify both suite children receive fresh limits and the same targets, so a missed target still permits aggregation."""
    suite = run_all(measurement_seconds='auto', warmup_seconds=.02, max_measurement_seconds=.1,
                    max_deviation_percent=2.5, confidence_percent=99)
    assert tuple(item.benchmark for item in suite.results) == BENCHMARKS
    for item in suite.results:
        assert item.success
        assert item.mode == 'auto'
        assert item.warmup_seconds == .02
        assert item.measurement_seconds == .1
        assert item.elapsed_seconds >= .1
        assert (item.max_deviation_percent, item.confidence_percent) == (2.5, 99)
        assert item.target_met is False
    assert suite.aggregated_scores.pi_equivalent is not None
    assert asdict(suite)['results'][1]['confidence_percent'] == 99


def test_automatic_mode_reaches_a_precision_decision_before_a_long_deadline() -> None:
    """Use a permissive target to trigger a real early stop. Cross-check the reported time against progress and throughput."""
    events: List[Progress] = []
    result = run('single_core', measurement_seconds='auto', max_measurement_seconds=15,
                 max_deviation_percent=99, confidence_percent=1, on_progress=events.append)
    assert result.success
    assert result.target_met is True
    assert 5 <= result.elapsed_seconds < 15
    assert all(s.duration_seconds >= 1 for s in result.samples)
    assert result.score == result.iterations / result.elapsed_seconds
    assert events[-1].fraction == 1
    assert events[-1].phase == 'completed'
    assert events[-1].phase_elapsed_seconds == result.elapsed_seconds
    assert [p.fraction for p in events] == sorted(p.fraction for p in events)


@pytest.mark.parametrize('field', ['max_deviation_percent', 'confidence_percent', 'max_measurement_seconds'])
@pytest.mark.parametrize('value', [-math.inf, -1.0, 0., math.nan, math.inf])
def test_invalid_auto_settings_are_failed_snapshots_without_work(field: str, value: float) -> None:
    """Reject invalid targets and limits before work starts, retaining the failed request.

    A zero limit misread as unlimited could run indefinitely. Raising in
    the callback cancels the suite. Keep the event because the binding
    turns callback exceptions into failed results too.
    """
    events: List[Progress] = []

    def reject_progress(event: Progress) -> None:
        events.append(event)
        raise AssertionError('invalid settings started a benchmark')

    result = run_all(measurement_seconds='auto', on_progress=reject_progress, **{field: value}).results[0]
    assert not events
    assert result.elapsed_seconds == 0
    assert result.status == 'failed'
    assert field in (result.reason or '')
    assert result.mode == 'auto'
    assert result.confidence_percent is not None
    assert result.max_deviation_percent is not None
    assert result.target_met is result.score is None


def test_auto_failure_metadata_and_precedence() -> None:
    """Preserve existing name and warmup error precedence and reject automatic-only flags on a numeric run."""
    result = run('unknown', measurement_seconds='auto', confidence_percent=100)
    assert result.mode == 'auto'
    assert result.confidence_percent == 100
    assert result.reason == 'unknown benchmark: unknown'
    assert result.docs == {}
    assert result.measurement_seconds == 120
    assert run('single_core', measurement_seconds='auto', warmup_seconds=-1).reason == (
        'warmup_seconds must be finite and nonnegative'
    )
    with pytest.raises(ValueError, match='auto'):
        run('single_core', measurement_seconds=1, confidence_percent=90)


@pytest.mark.parametrize('suite', [False, True])
def test_callback_failure_cancels_unlimited_auto_runs(suite: bool) -> None:
    """Throw from progress to prove that a callback can stop even an unlimited run without a spurious score."""
    def fail(_progress: Progress) -> None:
        raise RuntimeError('stop here')

    if suite:
        result = run_all(measurement_seconds='auto', max_measurement_seconds=None, on_progress=fail)
        assert len(result.results) == 1
        assert result.aggregated_scores.pi_equivalent is None
        item = result.results[0]
    else:
        item = run('memory_latency', measurement_seconds='auto', max_measurement_seconds=None, on_progress=fail)
    assert item.status == 'failed'
    assert 'stop here' in (item.reason or '')
    assert item.mode == 'auto'
    assert item.measurement_seconds == 0
    assert item.target_met is item.pi_equivalent is None


@pytest.mark.parametrize('suite', [False, True])
@pytest.mark.parametrize(('getter', 'reason'), [
    ('benchset_measurement', 'native measurement settings are unavailable'),
    ('benchset_sample', 'native sample is unavailable'),
    ('benchset_result_v2', 'native library did not return a result'),
])
def test_auto_getter_failure_is_reported_with_the_requested_settings(
    monkeypatch: pytest.MonkeyPatch, suite: bool, getter: str, reason: str,
) -> None:
    """Fail each native getter after real work. Compare failed snapshots with the terminal event to catch lost time."""
    events: List[Progress] = []

    def missing(auto: Optional[_Auto] = None) -> Native:
        native = Native(auto)
        monkeypatch.setattr(native.lib, getter, lambda *_args: 0)
        return native

    monkeypatch.setattr(api, 'Native', missing)
    if suite:
        result = run_all(measurement_seconds='auto', max_measurement_seconds=.05, on_progress=events.append).results[0]
    else:
        result = run('single_core', measurement_seconds='auto', max_measurement_seconds=.05, on_progress=events.append)
    assert result.status == 'failed'
    assert result.reason == reason
    assert result.elapsed_seconds == events[-1].phase_elapsed_seconds >= .05
    assert result.score is result.target_met is None
    assert result.mode == 'auto'
    assert result.confidence_percent == 95


@pytest.mark.parametrize(('option', 'value'), [
    ('--max-duration', '0'), ('--max-duration', 'inf'),
    ('--confidence-percent', '100'), ('--confidence-percent', 'oops'),
    ('--max-deviation-percent', '101'), ('--max-deviation-percent', 'nan'),
    ('--warmup', '-1'),
])
def test_cli_rejects_invalid_automatic_settings(option: str, value: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Parsing alone and running must report the same invalid option, with warmup taking precedence over the limit."""
    args = ['--duration=auto', option, value]
    if option == '--warmup':
        args.append('--max-duration=0')
    assert cli.main(args) == 2
    output = capsys.readouterr()
    assert not output.out
    assert option in output.err.split('error:')[-1]
    with pytest.raises(SystemExit) as exit_status:
        cli.settings(args)
    assert exit_status.value.code == 2
    assert capsys.readouterr() == output


def test_auto_cli_selection_and_unlimited_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check CLI default selection and emulate a terminal to verify that an unlimited run shows elapsed seconds."""
    config = cli.settings(['--duration=auto', '--max-duration=none', '--warmup=2.5'])
    assert config.warmup == 2.5
    assert config.auto_options() == _Auto(None, 5, 95)
    auto = cli.settings(['--duration', 'auto'])
    assert auto.warmup == 0
    assert auto.auto_options() == _Auto()
    assert cli.settings(['--duration=auto', '--duration=.1']).duration == .1
    assert cli.main(['--max-duration=.1']) == 2
    stream = io.StringIO()
    monkeypatch.setattr(cli.sys, 'stdout', stream)
    progress = cli._Progress()
    progress.terminal = True
    progress(Progress('single_core', 'measurement', 1, 0., 1.3, 0., 100))
    assert '1.3s' in stream.getvalue()


@pytest.mark.parametrize('limit', ['none', '10'])
def test_cli_reports_warmup_progress_with_and_without_limit(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    """Simulate terminal warmup halfway through a run's first phase.

    Unlimited runs have zero overall fraction, so the CLI must show time.
    A finite limit should keep the overall percentage on the same event.
    """
    def run_sample(_runner: BenchmarkRunner, name: str, **options: Any) -> BenchmarkResult:
        options['on_progress'](Progress(name, 'warmup', 1, 0.0 if limit == 'none' else .25, 5, 10, 100))
        return BenchmarkResult(name, status='cancelled')

    stream = io.StringIO()
    monkeypatch.setattr(stream, 'isatty', lambda: True)
    monkeypatch.setattr(cli.sys, 'stdout', stream)
    monkeypatch.setattr(BenchmarkRunner, 'run', run_sample)
    cli.main(['--bench=single_core', '--duration=auto', '--warmup=10', '--max-duration', limit])
    assert ('warmup 5.0s' if limit == 'none' else 'warmup  25.0%') in stream.getvalue()


@pytest.mark.parametrize(('option', 'label'), [
    ('--max-duration', 'Measurement limit seconds'),
    ('--max-deviation-percent', 'Max deviation percent'),
    ('--confidence-percent', 'Confidence percent'),
])
def test_embedded_cli_parses_auto_limit_only_once(option: str, label: str) -> None:
    """Consume each caller-defined numeric string once, before launching the CLI worker.

    A second conversion raises outside the old worker cleanup guard. Run the
    reproducer in a child with a timeout so that a stuck CLI cannot hang pytest.
    Allow time for interpreter startup on a busy benchmark host.
    """
    script = """
import sys
from benchset import cli
class Seconds(str):
    calls = 0
    def __float__(self):
        self.calls += 1
        if self.calls > 1:
            raise ValueError('limit already read')
        return .05
limit = Seconds('1')
status = cli.main(['--bench=single_core', '--duration=auto', '--max-duration=.1', sys.argv[1], limit])
assert limit.calls == 1
raise SystemExit(status)
"""
    child = subprocess.run([sys.executable, '-c', script, option], capture_output=True, text=True, timeout=20, check=False)
    assert child.returncode == 0, child.stderr
    assert f'{label:<27}: 0.05' in child.stdout


def _report_fields(report: str) -> Dict[str, str]:
    """Read the key-value rows of a single report before its sample table."""
    rows = report.partition('Samples:')[0].splitlines()
    return {key.rstrip(): value for key, value in (row.split(' : ', 1) for row in rows)}


@pytest.mark.parametrize('benchmark', ['single_core', 'all'])
def test_auto_cli_renders_precision_and_actual_time(benchmark: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Check each CLI report separately so later rows cannot hide missing fields or rounded confidence values."""
    assert cli.main(['--bench', benchmark, '--duration=auto', '--max-duration=.102345678',
                     '--max-deviation-percent=2.12345678', '--confidence-percent', '99.9999991']) == 0
    output = capsys.readouterr()
    assert not output.err
    reports = output.out.rstrip('\n').split('\n\n')
    names = BENCHMARKS if benchmark == 'all' else (benchmark,)
    if benchmark == 'all':
        assert reports.pop().startswith('Full Pi equivalent : ')
    assert len(reports) == len(names)
    for name, report in zip(names, reports):
        fields = _report_fields(report)
        assert fields['Benchmark'] == name
        assert fields['Mode'] == 'auto'
        assert fields['Measurement limit seconds'] == '0.102345678'
        assert float(fields['Actual measurement seconds']) >= .1
        assert fields['Warmup seconds'] == '0'
        assert fields['Max deviation percent'] == '2.12345678'
        assert fields['Confidence percent'] == '99.9999991'
        assert fields['Target met'] == 'False'


def test_pre_auto_archives_derive_mode_from_the_stored_measurement() -> None:
    """Remove the new keys before pickling to reproduce a legacy dictionary and recover its requested duration."""
    result = BenchmarkResult('single_core', measurement_seconds=7.25)
    for key in ('mode', 'max_deviation_percent', 'confidence_percent', 'target_met'):
        vars(result).pop(key, None)
    restored = pickle.loads(pickle.dumps(result))
    assert restored.mode == 7.25
    assert restored.confidence_percent is restored.max_deviation_percent is restored.target_met is None
    assert asdict(restored)['mode'] == 7.25
    assert BenchmarkResult.mode == 60


def test_manual_auto_result_has_renderable_defaults() -> None:
    """Render a manually created unlimited snapshot to verify sensible default percentages without a precision verdict."""
    item = BenchmarkResult('memory_latency', mode='auto', measurement_seconds=0)
    assert item.max_deviation_percent == 5
    assert item.confidence_percent == 95
    output = io.StringIO()
    cli.render(item, output)
    assert 'Measurement limit seconds  : none' in output.getvalue()
    assert 'Target met                 : —' in output.getvalue()
    assert 'Confidence percent         : 95\n' in output.getvalue()


def test_mixed_reentry_does_not_switch_the_active_handles_policy() -> None:
    """A nested fixed run must validate its own duration before reporting a busy automatic runner.

    Try both lengths inside the same callback. A borrowed auto validator
    would accept zero as its unlimited sentinel and hide the input error.
    """
    runner = BenchmarkRunner()
    nested: List[BenchmarkResult] = []

    def progress(_value: Progress) -> None:
        if not nested:
            for duration in (0., .1):
                nested.append(runner.run('multi_core', warmup_seconds=0, measurement_seconds=duration))

    result = runner.run('single_core', measurement_seconds='auto', max_measurement_seconds=.1, on_progress=progress)
    assert result.mode == 'auto'
    assert result.success
    invalid, busy = nested
    assert invalid.reason == 'measurement_seconds must be finite and positive'
    assert busy.reason == 'this runner is already running'
    assert (invalid.mode, busy.mode) == (0., .1)
    assert invalid.confidence_percent is busy.confidence_percent is None


if sys.version_info >= (3, 10):
    @dataclass(frozen=True, slots=True)
    class _OldResult(BenchmarkResult):
        tag: str = 'client'

    @dataclass(frozen=True, slots=True)
    class _OwnDocsResult(BenchmarkResult):
        docs: Any = 'client'
        tag: str = 'client'
elif TYPE_CHECKING:
    _OldResult: Any
    _OwnDocsResult: Any


@pytest.mark.skipif(sys.version_info < (3, 10), reason='dataclass slots require Python 3.10')
@pytest.mark.parametrize('own_docs', [True, False])
def test_pre_auto_slotted_archive_keeps_consumer_fields(monkeypatch: pytest.MonkeyPatch, own_docs: bool) -> None:
    """Restore a legacy positional pickle, including consumer docs when the client owned that slot.

    Supplying the original list from the stock reducer reproduces the on-disk field
    order of the old class without requiring a second installed package.
    """
    model = _OwnDocsResult if own_docs else _OldResult
    item = model('single_core', measurement_seconds=7.25, tag='old')
    archived = list(legacy_result_args(item))
    if own_docs:
        archived.append(item.docs)
    archived.append(item.tag)
    with monkeypatch.context() as patch:
        patch.setattr(model, '__getstate__', lambda _snapshot: archived)
        patch.setattr(model, '__reduce_ex__', object.__reduce_ex__)
        legacy = pickle.dumps(item)
    restored = pickle.loads(legacy)
    assert restored.mode == 7.25
    assert restored.tag == 'old'
    if own_docs:
        assert restored.docs == 'client'
    assert restored.max_deviation_percent is restored.confidence_percent is restored.target_met is None


def test_client_field_positions_and_defaults_survive_policy_name_collisions() -> None:
    """Replay an old positional call, including a client mode and verdict, then copy it.

    The client declares unrelated fields between the colliding names. This exposes
    changes to their positions even when a keyword-only construction would pass.
    """
    model = make_dataclass('Client', [('sequence', int, 1), ('mode', int, 7),
                                      ('cycles', int, 2), ('target_met', bool, True)],
                           bases=(BenchmarkResult,), frozen=True)
    legacy = BenchmarkResult('single_core', measurement_seconds=7.25)
    arguments = legacy_result_args(legacy)
    snapshot = model(*arguments, 3, 9, 8, False)
    assert legacy_result_args(snapshot) == arguments
    assert (snapshot.sequence, snapshot.mode, snapshot.cycles, snapshot.target_met) == (3, 9, 8, False)
    assert replace(snapshot, mode=12).mode == 12
    assert model('single_core').target_met is True


def test_client_percentages_are_independent_of_catalog_defaults() -> None:
    """Leave same-named client values intact when normalizing fixed and automatic snapshots."""
    model = make_dataclass('Client', [('max_deviation_percent', int, 7), ('confidence_percent', int, 83)],
                           bases=(BenchmarkResult,), frozen=True)
    fixed = model('single_core', measurement_seconds=7, max_deviation_percent=2)
    assert (fixed.mode, fixed.max_deviation_percent, fixed.confidence_percent) == (7, 2, 83)
    automatic = model('single_core', mode='auto', confidence_percent=None)
    assert (automatic.mode, automatic.max_deviation_percent, automatic.confidence_percent) == ('auto', 7, None)


@pytest.mark.parametrize('inherited', [False, True])
def test_client_documentation_does_not_disable_policy_handling(inherited: bool) -> None:
    """Keep client docs and timing through direct and inherited constructors and replace.

    An explicit empty slots tuple works even on Python 3.8. Creating a child
    before the first instance tests whether the inherited constructor and its
    field metadata are available without initializing the parent first.
    """
    parent = make_dataclass('Documented', [('docs', str, 'manual')], bases=(BenchmarkResult,),
                            namespace={'__slots__': ()}, frozen=True)
    model: Any = type('Child', (parent,), {}) if inherited else parent
    fixed = model('single_core', measurement_seconds=7)
    assert (fixed.mode, fixed.docs) == (7, 'manual')
    auto = model('single_core', mode='auto', docs='own', confidence_percent=97)
    clone = replace(auto, reason='saved')
    assert (clone.mode, clone.docs, clone.confidence_percent, clone.max_deviation_percent) == ('auto', 'own', 97, 5)


def test_existing_client_methods_and_properties_are_not_overwritten() -> None:
    """Construct a pre-auto client with a method and read-only property named like the added fields.

    Building the type dynamically tests runtime compatibility independently of
    static checkers that already know the newer base annotations.
    """
    client: Any = type('Client', (BenchmarkResult,), {
        'mode': lambda _self: 'custom', 'target_met': property(lambda _self: 7),
    })
    models: List[Any] = [client, dataclass(frozen=True)(type('Derived', (client,), {}))]
    for model in models:
        snapshot = model('single_core', measurement_seconds=3)
        assert snapshot.mode() == 'custom'
        assert snapshot.target_met == 7
        assert replace(snapshot, reason='saved').mode() == 'custom'


@pytest.mark.parametrize('auto', [False, True])
@pytest.mark.parametrize('summary', ['missing', 'count', 'empty', 'exception'])
def test_failed_suite_summary_preserves_completed_times(
    monkeypatch: pytest.MonkeyPatch, summary: str, auto: bool,
) -> None:
    """Break the summary after real child measurements or simulate no delivered results.

    Compare each duration with its own terminal event, even if the getter raises an OS error. The last child carries
    the failure so callers cannot mistake an unreadable aggregate for success.
    """
    events: List[Progress] = []

    def missing(settings: Optional[_Auto] = None) -> Native:
        native = Native(settings)
        original = native.lib.benchset_suite_result

        def getter(handle: int, out: Any, size: int) -> int:
            if summary == 'exception':
                raise OSError('summary unavailable')
            if summary != 'count':
                return 0
            status = int(original(handle, out, size))
            ctypes.cast(out, ctypes.POINTER(CSuiteResult)).contents.result_count += 1
            return status

        if summary == 'empty':
            monkeypatch.setattr(native.lib, 'benchset_run_all_configured', lambda *_args: 2)
        monkeypatch.setattr(native.lib, 'benchset_suite_result', getter)
        return native

    monkeypatch.setattr(api, 'Native', missing)
    if auto:
        suite = run_all(measurement_seconds='auto', max_measurement_seconds=.05, on_progress=events.append)
    else:
        suite = run_all(warmup_seconds=0, measurement_seconds=.05, on_progress=events.append)
    last = suite.results[-1]
    assert last.status == 'failed'
    reasons = {'count': 'native suite results are unavailable', 'exception': 'summary unavailable'}
    assert last.reason == reasons.get(summary, 'native library did not return a suite result')
    assert last.mode == ('auto' if auto else .05)
    assert last.score is last.target_met is suite.aggregated_scores.pi_equivalent is None
    if summary == 'empty':
        assert not events
        assert last.elapsed_seconds == 0
        return
    times = [(event.benchmark, event.phase_elapsed_seconds) for event in events if event.phase == 'completed']
    assert [name for name, _ in times] == list(BENCHMARKS)
    assert [(item.benchmark, item.elapsed_seconds) for item in suite.results] == times
    assert suite.results[0].success


@pytest.mark.parametrize('decorated', [False, True])
def test_replace_preserves_the_legacy_constructor_contract(decorated: bool) -> None:
    """Copy a fixed result through a client constructor that accepts only legacy keys.

    Record the actual keyword names rather than duplicating an 18-parameter
    signature. Exercise both an ordinary subclass and a decorated one.
    """
    calls = []

    def init(self: BenchmarkResult, **values: Any) -> None:
        calls.append(set(values))
        BenchmarkResult.__init__(self, **values)

    model: Any = type('Client', (BenchmarkResult,), {'__init__': init})
    if decorated:
        model = dataclass(frozen=True)(model)
    original = model(benchmark='single_core', measurement_seconds=3)
    clone = replace(original, reason='saved')
    assert calls[-1] == set(LEGACY_RESULT_FIELDS)
    assert clone.reason == 'saved'
    assert clone.mode == 3


@pytest.mark.skipif(sys.version_info < (3, 10), reason='dataclass slots require Python 3.10')
@pytest.mark.parametrize('protocol', [0, 1])
def test_legacy_pickle_can_be_the_first_use_of_a_slotted_client(
    monkeypatch: pytest.MonkeyPatch, protocol: int,
) -> None:
    """Load client-owned documentation without first warming up the class through __new__.

    Protocols 0 and 1 use copyreg's reconstructor. Feed it an old field list
    for a fresh class so constructor-time registration cannot mask a missing reader.
    """
    options: Dict[str, Any] = {'slots': True}
    model: Any = make_dataclass('FirstRead', [('docs', str, 'client'), ('tag', str, 'initial')],
                                bases=(BenchmarkResult,), frozen=True, **options)
    model.__module__ = __name__
    monkeypatch.setattr(sys.modules[__name__], model.__name__, model, raising=False)
    fixed = BenchmarkResult('single_core', measurement_seconds=3.6)
    state = [*legacy_result_args(fixed), 'archived', 'saved']

    class Archive:
        def __reduce__(self) -> Any:
            return copyreg._reconstructor, (model, object, None), state  # type: ignore[attr-defined]

    restored = pickle.loads(pickle.dumps(Archive(), protocol=protocol))
    assert type(restored) is model
    assert (restored.mode, restored.docs, restored.tag) == (3.6, 'archived', 'saved')
    assert asdict(restored)['mode'] == 3.6
    # A second round trip also checks that the catalog writer has not moved
    # client-owned documentation after the other positional fields.
    assert pickle.loads(pickle.dumps(restored, protocol=protocol)) == restored
    assert restored.confidence_percent is restored.max_deviation_percent is restored.target_met is None


def test_suite_summary_failure_without_observers_still_records_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even a direct native suite call with no progress or result observer must retain each measured duration."""
    native = Native(_Auto(.05, 5, 95))
    monkeypatch.setattr(native.lib, 'benchset_suite_result', lambda *_args: 0)
    handle = native.create(suite=True)
    try:
        suite = native.execute_suite(handle, 0, .05, None)
    finally:
        native.free(handle, suite=True)
    assert len(suite.results) == len(BENCHMARKS)
    assert all(item.elapsed_seconds >= .05 for item in suite.results)
    assert suite.results[-1].status == 'failed'
    assert suite.aggregated_scores.pi_equivalent is None


def test_second_generation_client_keeps_field_positions() -> None:
    """A client extending another dataclass can still reuse a policy name after its own positional tag."""
    parent = make_dataclass('Parent', [('tag', str, 'default')], bases=(BenchmarkResult,), frozen=True)
    model = make_dataclass('Grandchild', [('batch', int, 1), ('mode', int, 7)], bases=(parent,), frozen=True)
    original = BenchmarkResult('single_core')
    legacy = legacy_result_args(original)
    client = model(*legacy, 'tag', 8, 9)
    assert legacy_result_args(client) == legacy
    assert (client.tag, client.batch, client.mode) == ('tag', 8, 9)


@pytest.mark.parametrize('declared', [False, True])
def test_plain_clients_can_write_their_own_mode(declared: bool) -> None:
    """Allow pre-existing client assignment and deletion without unfreezing actual result records.

    Build annotated and instance-only clients dynamically, as a type checker
    using the new library would treat their original mode as a frozen field.
    """
    def initialize(self: Any, *args: Any, **kwargs: Any) -> None:
        BenchmarkResult.__init__(self, *args, **kwargs)
        self.mode = 'client'

    attrs: Dict[str, Any] = {'__init__': initialize}
    if declared:
        attrs.update(mode='initial', __annotations__={'mode': str})
    model: Any = type('Client', (BenchmarkResult,), attrs)
    item = model('single_core')
    assert item.mode == replace(item).mode == 'client'
    del item.mode
    assert 'mode' not in vars(item)
    for frozen in (BenchmarkResult('single_core'), _TaggedResult('single_core')):
        with pytest.raises(FrozenInstanceError):
            frozen.mode = 'auto'  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            del frozen.mode  # type: ignore[misc]


def test_plain_client_keeps_a_mixin_property() -> None:
    """A mixin preceding the library base can still supply a read-only mode, including on a copy."""
    class Mixin:
        @property
        def mode(self) -> str:
            return 'application'

    client: Any = type('Client', (Mixin, BenchmarkResult), {})
    item = client('single_core')
    assert item.mode == replace(item).mode == 'application'
    assert item.max_deviation_percent is item.confidence_percent is None
    assert 'mode' not in asdict(item)


def test_cli_preserves_positive_submicrosecond_auto_times() -> None:
    """Show the nonzero measured window and sample even when a timer expires before any work completes."""
    item = BenchmarkResult('single_core', measurement_seconds=1e-9, mode='auto', elapsed_seconds=1e-9,
                           warmup_seconds=2.12345678e-9, samples=(Sample(1e-9, 1e-9, 0, 0.0),))
    stream = io.StringIO()
    cli.render(item, stream)
    output = stream.getvalue()
    assert 'Actual measurement seconds : 1e-09' in output
    assert 'Warmup seconds             : 2.12345678e-09' in output
    assert [value.strip() for value in output.splitlines()[-1].split('|')[:2]] == ['1e-09', '1e-09']


@pytest.mark.parametrize('entry', [run, run_all, BenchmarkRunner().run])
@pytest.mark.parametrize('transport', ['pickle', 'deepcopy'])
def test_forwarded_defaults_preserve_the_selected_mode(entry: Any, transport: str) -> None:
    """Replay a wrapper that fills in missing arguments before sending them to another process.

    Reject the warmup to observe defaults without waiting for any timed work
    in fixed mode. In auto, reject the target so warmup stays observable.
    """
    args = () if entry is run_all else ('single_core',)
    for duration, settings, expected in [
        (7, {'warmup_seconds': -1}, (7, -1, 7)),
        ('auto', {'confidence_percent': 101}, ('auto', 0, 120)),
    ]:
        bound = signature(entry).bind(*args, measurement_seconds=duration, **settings)
        bound.apply_defaults()
        values = copy.deepcopy(bound.kwargs) if transport == 'deepcopy' else pickle.loads(pickle.dumps(bound.kwargs))
        outcome = entry(*bound.args, **values)
        result = outcome.results[0] if entry is run_all else outcome
        assert result.status == 'failed'
        assert (result.mode, result.warmup_seconds, result.measurement_seconds) == expected


def test_existing_entry_points_retain_defaults_after_api_reload() -> None:
    """Keep previously imported callables usable after a reload without changing the test process's API module."""
    script = '''
import importlib, inspect, pickle
from benchset import _metadata, api, run
args = inspect.signature(run).bind('unknown', measurement_seconds=7)
args.apply_defaults()
saved = pickle.dumps(args.kwargs)
importlib.reload(_metadata)
importlib.reload(api)
assert run(*args.args, **pickle.loads(saved)).mode == 7
assert pickle.loads(pickle.dumps(args.kwargs)) == args.kwargs
assert run('unknown', measurement_seconds=7).mode == 7
assert run('unknown', measurement_seconds='auto').warmup_seconds == 0
'''
    subprocess.run([sys.executable, '-c', script], check=True)


def test_auto_binding_releases_previous_measurement_type() -> None:
    """Reloading the native module must not pin obsolete output types in ctypes.

    Use a separate interpreter to isolate the reload. Building the automatic
    bindings is enough to populate the pointer cache on older Python versions.
    """
    script = '''
import gc, importlib, weakref
from benchset import _native
for _ in range(3):
    previous = weakref.ref(_native.CMeasurement)
    _native.Native(_native._Auto())
    importlib.reload(_native)
    gc.collect()
    assert previous() is None, "retained measurement type"
'''
    subprocess.run([sys.executable, '-c', script], check=True)


def test_embedded_cli_duration_markers_use_literal_text() -> None:
    """A client's string equality must not silently select auto or remove an explicit deadline."""
    class Seconds(str):
        __slots__ = ()
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            return other in ('auto', 'none') or str.__eq__(self, other)

    fixed = cli.settings(['--duration', Seconds('.02')])
    assert not fixed.auto
    assert fixed.duration == .02
    config = cli.settings(['--duration', 'auto', '--max-duration', Seconds('.02')])
    assert config.auto_options() == _Auto(.02)


@pytest.mark.parametrize('attribute', ['default', 'slot', 'annotation'])
def test_cli_ignores_unrelated_client_mode(attribute: str) -> None:
    """A client may have its own mode, including the string auto or an uninitialized slot."""
    options: Dict[str, Dict[str, Any]] = {
        'default': {'mode': 'auto'}, 'slot': {'__slots__': ('mode',)}, 'annotation': {'__annotations__': {'mode': str}},
    }
    client: Any = type('Client', (BenchmarkResult,), options[attribute])
    output = io.StringIO()
    cli.render(client('single_core', measurement_seconds=7.25), output)
    assert 'Measurement seconds        : 7.25' in output.getvalue()
    assert 'Confidence percent' not in output.getvalue()


@pytest.mark.parametrize('name', ['target_met', 'max_deviation_percent', 'confidence_percent'])
def test_cli_keeps_fixed_run_with_client_statistics(name: str) -> None:
    """A local threshold or verdict added after a fixed run cannot establish an automatic measurement."""
    client: Any = type('Report', (BenchmarkResult,), {'mode': 'prod'})
    saved = client(**vars(BenchmarkResult('single_core', measurement_seconds=.04)))
    setattr(saved, name, True if name == 'target_met' else 7)
    stream = io.StringIO()
    cli.render(saved, stream)
    assert 'Measurement seconds        : 0.04' in stream.getvalue()
    assert 'Mode ' not in stream.getvalue()


@pytest.mark.parametrize('kind', ['slot', 'computed'])
@pytest.mark.parametrize('name', ['target_met', 'max_deviation_percent', 'confidence_percent'])
def test_cli_does_not_read_client_owned_auto_columns(kind: str, name: str) -> None:
    """Do not present a client's own value as benchmark data or read an uninitialized slot.

    Compare each displayed statistic with the original record. The shadowed
    column should be unavailable and the other two must stay accurate.
    """
    model: Any
    if kind == 'slot':
        model = type('Report', (BenchmarkResult,), {'__slots__': (name,)})
    else:
        column: Any = (name, object, field(init=False, default=True))
        model = make_dataclass('Report', [column], bases=(BenchmarkResult,), frozen=True)
    original = BenchmarkResult('single_core', mode='auto', max_deviation_percent=4, confidence_percent=96, target_met=False)
    stream = io.StringIO()
    cli.render(model(**vars(original)), stream)
    values = _report_fields(stream.getvalue())
    assert values['Mode'] == 'auto'
    expected = {'target_met': 'False', 'max_deviation_percent': '4', 'confidence_percent': '96'}
    expected[name] = '—'
    for key, value in expected.items():
        assert values[key.replace('_', ' ').capitalize()] == value


@pytest.mark.parametrize('entry', [run, run_all, BenchmarkRunner().run])
def test_numeric_call_survives_json_defaults(entry: Any) -> None:
    """JSON strips float subclasses. Replaying the default limit must still accept a numeric benchmark."""
    args = () if entry is run_all else ('single_core',)
    bound = signature(entry).bind(*args, measurement_seconds=.05, warmup_seconds=0)
    bound.apply_defaults()
    outcome = entry(*bound.args, **json.loads(json.dumps(bound.kwargs)))
    results = outcome.results if entry is run_all else (outcome,)
    assert all(item.success and item.mode == .05 for item in results)


def test_signature_inferred_numeric_type_does_not_mark_explicit_values_as_omitted() -> None:
    """Simulate parsers deriving the conversion callable from a default's type.

    Even a value numerically equal to the old default is explicit. Use a
    rejected workload to read back the request without waiting for warmup.
    """
    params = signature(run).parameters
    seconds = type(params['warmup_seconds'].default)
    for value in ('-1', '.04', '120'):
        for supplied in (seconds(value), pickle.loads(pickle.dumps(seconds(value)))):
            result = run('unknown', measurement_seconds='auto', warmup_seconds=supplied)
            assert result.warmup_seconds == float(value)
    limit = type(params['max_measurement_seconds'].default)
    with pytest.raises(ValueError, match='auto'):
        run('unknown', measurement_seconds=1, max_measurement_seconds=limit('.05'))


@pytest.mark.parametrize('entry', [run, run_all, BenchmarkRunner().run])
@pytest.mark.parametrize('duration', [60, 'auto'])
def test_bound_defaults_are_portable_numbers(entry: Any, duration: Any) -> None:
    """Export a bound call using ordinary numbers, preserving implicit and explicit warmup across serialization.

    Safe YAML encoders reject private float subclasses. Once an argument is
    serialized it becomes explicit, so resolve the default for this mode first.
    """
    args = () if entry is run_all else ('single_core',)
    for supplied in ({}, {'warmup_seconds': 120.0}):
        bound = signature(entry).bind(*args, measurement_seconds=duration, **supplied)
        bound.apply_defaults()
        expected = 0 if duration == 'auto' and not supplied else 120
        assert type(bound.kwargs['warmup_seconds']) is float
        assert json.loads(json.dumps(bound.kwargs))['warmup_seconds'] == expected


@pytest.mark.parametrize('entry', [run, run_all, BenchmarkRunner().run])
@pytest.mark.parametrize('duration', [60, 'auto'])
@pytest.mark.parametrize('stage', ['signature', 'call'])
def test_queued_call_resolves_warmup_on_receiver(entry: Any, duration: Any, stage: str) -> None:
    """A worker filling defaults after unpickling must not add two minutes to auto.

    Queue the signature or the bound call. A partial can supply exactly the
    public default, so checking the number alone would erase a real request.
    """
    args = () if entry is run_all else ('single_core',)
    for configured in (entry, partial(entry, warmup_seconds=DEFAULT_WARMUP_SECONDS)):
        sig = signature(configured)
        if stage == 'signature':
            sig = pickle.loads(pickle.dumps(sig))
        for supplied in ({}, {'warmup_seconds': DEFAULT_WARMUP_SECONDS}, {'warmup_seconds': 3.5}):
            call = sig.bind(*args, measurement_seconds=duration, **supplied)
            if stage == 'call':
                call = pickle.loads(pickle.dumps(call))
            call.apply_defaults()
            implicit = duration == 'auto' and configured is entry
            assert call.kwargs['warmup_seconds'] == supplied.get('warmup_seconds', 0 if implicit else 120)


@pytest.mark.parametrize('duration', [3, 'auto'])
def test_wrapped_bound_runner_keeps_public_signature(duration: Any) -> None:
    """Logging decorators must not acquire a second self parameter through functools.wraps.

    Check the defaults a tracer would log before replay. The runner can
    resolve an omitted warmup itself and mask an incorrect signature.
    An unknown benchmark returns its settings without starting workers.
    """
    runner = BenchmarkRunner()

    @wraps(runner.run)
    def logged(*args: Any, **kwargs: Any) -> BenchmarkResult:
        call = signature(logged).bind(*args, **kwargs)
        call.apply_defaults()
        assert call.arguments['benchmark'] == 'unknown'
        assert 'self' not in call.arguments
        assert type(call.arguments['warmup_seconds']) is float
        assert call.arguments['warmup_seconds'] == (0 if duration == 'auto' else 120)
        return runner.run(*call.args, **call.kwargs)

    result = logged('unknown', measurement_seconds=duration)
    assert signature(logged) == signature(runner.run)
    assert result.mode == duration
    assert result.warmup_seconds == (0 if duration == 'auto' else 120)


@pytest.mark.parametrize('entry', [run, run_all, BenchmarkRunner().run])
def test_decorated_entry_exposes_wrapper_arguments(entry: Any) -> None:
    """A logging wrapper must keep its own signature when unwrapping is disabled.

    Bind the extra keyword like a command dispatcher, then follow the wrapper
    normally to check that automatic warmup resolution still works.
    """
    @wraps(entry)
    def logged(*args: Any, log_path: str = '', **kwargs: Any) -> Any:
        return log_path, entry(*args, **kwargs)

    args = () if entry is run_all else ('single_core',)
    direct = signature(logged, follow_wrapped=False)
    bound = direct.bind(*args, log_path='out.txt', measurement_seconds=0)
    assert getfullargspec(logged).kwonlyargs == ['log_path']
    assert logged(*bound.args, **bound.kwargs)[0] == 'out.txt'
    automatic = signature(logged).bind(*args, measurement_seconds='auto')
    automatic.apply_defaults()
    assert automatic.arguments['warmup_seconds'] == 0


def test_runner_supports_autospec() -> None:
    """A mock built from the public class must bind the instance once and validate the benchmark argument."""
    service = create_autospec(BenchmarkRunner, instance=True)
    service.run('single_core', warmup_seconds=0, measurement_seconds=.1)
    service.run.assert_called_once_with('single_core', warmup_seconds=0, measurement_seconds=.1)
    with pytest.raises(TypeError):
        service.run()


def test_runner_patch_preserves_method_binding() -> None:
    """Patching the class with autospec should still pass the runner to the replacement method."""
    runner = BenchmarkRunner()
    with patch.object(BenchmarkRunner, 'run', autospec=True) as call:
        runner.run('single_core')
        call.assert_called_once_with(runner, 'single_core')


@pytest.mark.parametrize('entry', [run, run_all, BenchmarkRunner().run])
def test_fixed_failure_warmup_is_explicit_on_retry(entry: Any) -> None:
    """A saved default must request 120 seconds when explicitly passed to a later auto run.

    Reject both requests before launching workers. That exposes the
    effective warmup without making the test wait two minutes.
    """
    failed = entry(*(() if entry is run_all else ('single_core',)), measurement_seconds=0)
    record = failed.results[0] if entry is run_all else failed
    assert not record.success
    assert record.warmup_seconds == 120
    for seconds in (record.warmup_seconds, asdict(record)['warmup_seconds']):
        retry = run('unknown', measurement_seconds='auto', warmup_seconds=seconds)
        assert retry.mode == 'auto'
        assert retry.warmup_seconds == 120


@pytest.mark.parametrize('entry', [run, run_all, BenchmarkRunner().run])
def test_raw_default_templates_are_portable(entry: Any) -> None:
    """A configuration builder can serialize defaults without binding a particular benchmark.

    Check both introspection APIs and the function itself, then round-trip
    a YAML template exactly as a client using a safe encoder would.
    """
    defaults = getfullargspec(entry).kwonlydefaults
    assert defaults is not None
    assert type(defaults['warmup_seconds']) is float
    assert type(signature(entry).parameters['warmup_seconds'].default) is float
    assert type(entry.__kwdefaults__['warmup_seconds']) is float
    yaml = pytest.importorskip('yaml')
    assert yaml.safe_load(yaml.safe_dump(defaults)) == defaults
    assert defaults['warmup_seconds'] == 120
