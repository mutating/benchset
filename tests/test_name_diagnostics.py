"""Caller string operators in unknown-benchmark diagnostics retain Python semantics."""

import pickle
from dataclasses import replace
from typing import List, Optional, Type, cast

import pytest

from benchset import (
    BENCHMARKS,
    BENCHMARKS_DOCS,
    BenchmarkResult,
    BenchmarkRunner,
    SuiteResult,
)
from benchset._native import Native


def test_unknown_name_concatenation_preserves_prefix_and_result() -> None:
    """The caller receives the original prefix and its returned string is stored by identity."""
    calls: List[str] = []

    class Diagnostic(str):
        __slots__ = ()

    diagnostic = Diagnostic('caller-defined diagnostic')

    class Name(str):
        __slots__ = ()

        def __radd__(self, prefix: str) -> str:
            calls.append(prefix)
            return diagnostic

    name = Name('unknown')
    result = BenchmarkRunner().run(name, warmup_seconds=0, measurement_seconds=0.01)
    assert result.status == 'failed'
    assert result.benchmark is name
    assert result.reason is diagnostic
    assert calls == ['unknown benchmark: ']


@pytest.mark.parametrize('recognized', [False, True])
def test_string_proxy_retains_unknown_diagnostic_or_reports_the_recognized_workload(recognized: bool) -> None:
    class NameProxy:
        def __getattribute__(self, name: str) -> object:
            if name == '__class__':
                return str
            return super().__getattribute__(name)

        def __eq__(self, other: object) -> bool:
            return recognized and other is BENCHMARKS[1]

        def __hash__(self) -> int:
            raise AssertionError('benchmark lookup must not hash the caller name')

        def __radd__(self, prefix: str) -> str:
            return prefix + 'string proxy'

    name = cast(str, NameProxy())
    assert isinstance(name, str)
    runner = BenchmarkRunner()
    result = runner.run(name, warmup_seconds=1, measurement_seconds=0.01,
                        on_progress=lambda _event: runner.cancel())
    if recognized:
        assert result.status == 'cancelled'
        assert result.benchmark == 'multi_core'
        assert result.docs == BENCHMARKS_DOCS['multi_core']
    else:
        assert result.status == 'failed'
        assert result.benchmark is name
        assert result.reason == 'unknown benchmark: string proxy'
        assert result.docs == {}


class _SwitchableName(str):  # noqa: SLOT000 — Exercise a caller alias with legacy pickle support.
    __hash__ = str.__hash__
    enabled = False

    def __eq__(self, other: object) -> bool:
        return self.enabled and other is BENCHMARKS[0]

@pytest.mark.parametrize('enable_after_failure', [False, True])
@pytest.mark.parametrize('protocol', [None, *range(pickle.HIGHEST_PROTOCOL + 1)])
def test_rejected_catalog_spelling_preserves_the_caller_alias(
    enable_after_failure: bool, protocol: Optional[int],
) -> None:
    runner = BenchmarkRunner()
    name = _SwitchableName('single_core')
    result = runner.run(name, measurement_seconds=0.01)
    if protocol is not None:
        name, result = pickle.loads(pickle.dumps((name, result), protocol=protocol))
    copied = replace(result, reason='operator diagnostic')
    assert result.status == copied.status == 'failed'
    assert result.reason == 'unknown benchmark: single_core'
    assert result.benchmark is copied.benchmark is name
    assert (result.benchmark == 'single_core') is False
    assert result.docs == {}
    assert copied.docs == BENCHMARKS_DOCS['single_core']
    name.enabled = enable_after_failure
    retried = runner.run(copied.benchmark, warmup_seconds=1, measurement_seconds=0.01,
                         on_progress=lambda _event: runner.cancel())
    if enable_after_failure:
        assert retried.status == 'cancelled'
        assert retried.benchmark is name
        assert retried.docs == BENCHMARKS_DOCS['single_core']
    else:
        assert retried.reason == result.reason
        assert retried.docs == {}


def test_rejected_catalog_spelling_keeps_the_callers_display_label() -> None:
    class DisplayName(_SwitchableName):
        __slots__ = ()

        def __str__(self) -> str:
            return 'display label'

    name = DisplayName('single_core')
    result = BenchmarkRunner().run(name, measurement_seconds=.01)
    assert result.benchmark is name
    assert str(result.benchmark) == 'display label'
    assert result.docs == {}


def test_aggregate_stops_at_a_rejected_alias_before_comparing_later_names() -> None:
    class LaterName(str):
        __slots__ = ()
        __hash__ = str.__hash__

        def __eq__(self, _other: object) -> bool:
            pytest.fail('a later name was compared after the first mismatch')

    failed = BenchmarkRunner().run(_SwitchableName('single_core'), measurement_seconds=.01)
    assert failed.status == 'failed'
    later = BenchmarkResult(LaterName('multi_core'), status='completed', pi_equivalent=1.0)
    assert SuiteResult.from_results((failed, later)).aggregated_scores.pi_equivalent is None


@pytest.mark.parametrize('error_type', [RuntimeError, OSError, OverflowError, ValueError,
                                      KeyboardInterrupt, SystemExit, GeneratorExit])
def test_unknown_name_concatenation_preserves_exception_and_runner_reuse(error_type: Type[BaseException]) -> None:
    """Diagnostic operators preserve exception identity/context and leave the runner reusable."""
    calls: List[str] = []
    original = error_type('caller concatenation failed')
    context = LookupError('caller context')

    class Name(str):
        __slots__ = ()

        def __radd__(self, prefix: str) -> str:
            calls.append(prefix)
            try:
                raise context
            except LookupError:
                raise original from context

    runner = BenchmarkRunner()
    with pytest.raises(error_type, match='caller concatenation failed') as caught:
        runner.run(Name('unknown'), warmup_seconds=0, measurement_seconds=0.01)
    assert caught.value is original
    assert original.__context__ is context
    assert original.__cause__ is context
    assert original.__suppress_context__
    assert calls == ['unknown benchmark: ']
    result = runner.run('single_core', warmup_seconds=0, measurement_seconds=0.01,
                        on_progress=lambda _progress: runner.cancel())
    assert result.status == 'cancelled'


@pytest.mark.parametrize('benchmark', ['single_core', 'multi_core'])
def test_valid_names_do_not_evaluate_diagnostic_concatenation(benchmark: str) -> None:
    """A valid name never invokes an unused diagnostic operator, including on cancellation."""
    class Name(str):
        __slots__ = ()

        def __radd__(self, prefix: str) -> str:
            raise AssertionError('valid names must not create diagnostics')

    runner = BenchmarkRunner()
    result = runner.run(Name(benchmark), warmup_seconds=0, measurement_seconds=0.01,
                        on_progress=lambda _progress: runner.cancel())
    assert result.status == 'cancelled'


@pytest.mark.parametrize('error_type', [RuntimeError, OSError, OverflowError, ValueError,
                                      KeyboardInterrupt, SystemExit, GeneratorExit])
def test_native_diagnostic_without_carrier_preserves_original_exception(error_type: Type[BaseException]) -> None:
    """The new private validation boundary directly re-raises diagnostics when no carrier is requested."""
    original = error_type('direct diagnostic failed')
    context = LookupError('direct caller context')
    calls: List[str] = []

    class Name(str):
        __slots__ = ()

        def __radd__(self, prefix: str) -> str:
            calls.append(prefix)
            try:
                raise context
            except LookupError:
                raise original from context

    native = Native()
    with pytest.raises(error_type, match='direct diagnostic failed') as caught:
        native.validation_error(Name('unknown'), 0, 0.01)
    assert caught.value is original
    assert original.__context__ is context
    assert original.__cause__ is context
    assert original.__suppress_context__
    assert calls == ['unknown benchmark: ']
