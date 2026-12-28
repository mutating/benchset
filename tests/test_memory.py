"""Connect the public memory scores to their measured Pi reference series."""

import ctypes
import json
import pickle
import sys
from dataclasses import InitVar, asdict, dataclass, field, fields, replace
from inspect import Parameter, getfullargspec, signature, unwrap
from math import fsum
from pathlib import Path
from types import MappingProxyType
from typing import Any, List, Mapping, cast

import pytest

from benchset import (
    BENCHMARKS_DOCS,
    MEMORY_BENCHMARKS,
    PI_MEMORY_REFERENCE_RUN,
    PI_REFERENCE_MACHINE,
    PI_REFERENCE_RUN,
    BenchmarkResult,
    BenchmarkRunner,
    Progress,
    ReferenceRun,
    SuiteResult,
    run,
)
from benchset._native import Native


@pytest.mark.parametrize(('benchmark', 'unit'), [
    ('memory_bandwidth', 'GB/s'),
    ('memory_latency', 'ns/access'),
])
def test_constructed_memory_results_default_to_their_unit_and_calibration(benchmark: str, unit: str) -> None:
    result = BenchmarkResult(benchmark=benchmark, status='completed', score=42.0)
    assert result.unit == unit
    assert result.reference_run is PI_MEMORY_REFERENCE_RUN
    serialized = asdict(result)
    assert serialized['unit'] == unit
    assert any(entry['benchmark'] == benchmark for entry in serialized['reference_run']['results'])


def test_constructed_memory_results_preserve_explicit_keyword_and_positional_metadata() -> None:
    """Keep explicit memory metadata and supply defaults only for omitted arguments.

    Replay every prefix of the old positional record. This brackets both
    metadata positions independently of the current constructor signature.
    """
    explicit = BenchmarkResult('memory_latency', unit='iterations/s', reference_run=PI_REFERENCE_RUN)
    assert explicit.unit == 'iterations/s'
    assert explicit.reference_run is PI_REFERENCE_RUN

    args: List[Any] = [
        'memory_latency', 'test', 'completed', None, 42.0, 'iterations/s', 1,
        0.0, 1.0, 1.0, 100, 0, (), None, False, 1.0, PI_REFERENCE_MACHINE, PI_REFERENCE_RUN,
    ]
    for count in range(1, len(args) + 1):
        result = BenchmarkResult(*args[:count])
        assert result.unit == ('iterations/s' if count >= 6 else 'ns/access')
        assert result.reference_run is (PI_REFERENCE_RUN if count == 18 else PI_MEMORY_REFERENCE_RUN)


def test_frozen_dataclass_subclass_accepts_explicit_calibration() -> None:
    @dataclass(frozen=True)
    class TaggedResult(BenchmarkResult):
        tag: str = 'memory capture'

    sample = TaggedResult(
        'memory_latency', status='completed', score=115.0,
        unit='ns/access', reference_run=PI_MEMORY_REFERENCE_RUN,
    )
    assert sample.reference_run is PI_MEMORY_REFERENCE_RUN
    assert asdict(sample)['unit'] == 'ns/access'
    assert replace(sample, tag='saved').unit == 'ns/access'
    assert 'tag' in getfullargspec(TaggedResult).args

    explicit = TaggedResult('memory_latency', unit='iterations/s', reference_run=PI_REFERENCE_RUN)
    assert explicit.unit == 'iterations/s'
    assert explicit.reference_run is PI_REFERENCE_RUN


def test_memory_defaults_respect_fields_a_subclass_controls() -> None:
    custom_reference = replace(PI_REFERENCE_RUN, warmup_seconds=1.0)

    @dataclass(frozen=True)
    class CustomResult(BenchmarkResult):  # type: ignore[override]  # init=False removes unit from __replace__.
        unit: str = field(default='words/s', init=False)
        reference_run: ReferenceRun = custom_reference

    result = CustomResult('memory_bandwidth')
    assert result.unit == 'words/s'
    assert result.reference_run is custom_reference


def test_memory_defaults_respect_redeclared_cpu_defaults() -> None:
    @dataclass(frozen=True)
    class RawMemoryResult(BenchmarkResult):
        unit: str = BenchmarkResult.unit
        reference_run: ReferenceRun = PI_REFERENCE_RUN

    result = RawMemoryResult('memory_latency', status='completed', score=50_000)
    assert asdict(result)['unit'] == 'iterations/s'
    assert result.reference_run is PI_REFERENCE_RUN


def test_memory_subclass_normalization_preserves_explicit_metadata() -> None:
    @dataclass(frozen=True)
    class NormalizedResult(BenchmarkResult):
        def __post_init__(self) -> None:
            object.__setattr__(self, 'benchmark', self.benchmark.casefold())

    calibration = replace(PI_MEMORY_REFERENCE_RUN, warmup_seconds=50.0)
    explicit = NormalizedResult('MEMORY_LATENCY', unit='us/access', reference_run=calibration)
    assert explicit.benchmark == 'memory_latency'
    assert explicit.unit == 'us/access'
    assert explicit.reference_run is calibration

    cpu_metadata = NormalizedResult('MEMORY_LATENCY', unit=BenchmarkResult.unit, reference_run=PI_REFERENCE_RUN)
    assert cpu_metadata.unit == 'iterations/s'
    assert cpu_metadata.reference_run is PI_REFERENCE_RUN


def test_memory_defaults_respect_custom_initialization() -> None:
    class CustomConstructor(BenchmarkResult):
        def __init__(self, benchmark: str, **measurement: Any) -> None:
            super().__init__(benchmark, **measurement)

    result = CustomConstructor('memory_bandwidth')
    assert result.unit == 'GB/s'
    assert result.reference_run is PI_MEMORY_REFERENCE_RUN

    explicit = CustomConstructor('memory_bandwidth', unit='words/s')
    assert explicit.unit == 'words/s'
    assert explicit.reference_run is PI_MEMORY_REFERENCE_RUN


def test_memory_defaults_can_read_slotted_dataclass_fields() -> None:
    class SlottedResult(BenchmarkResult):
        __slots__ = ('benchmark', 'reference_run', 'unit')

    result = SlottedResult('memory_latency')
    assert result.unit == 'ns/access'
    assert result.reference_run is PI_MEMORY_REFERENCE_RUN


def test_result_new_forwards_arguments_to_cooperative_allocator() -> None:
    class AllocationLabel:
        def __new__(cls, benchmark: str, *args: object, **kwargs: object) -> 'AllocationLabel':
            result = super().__new__(cls)
            object.__setattr__(result, '_allocation_label', (benchmark, args, kwargs))
            return result

    class LabeledResult(BenchmarkResult, AllocationLabel):
        pass

    result = LabeledResult('single_core', 'test', unit='cycles/s')
    assert vars(result)['_allocation_label'] == ('single_core', ('test',), {'unit': 'cycles/s'})
    assert result.unit == 'cycles/s'

    replacement = object()

    class ReplacementAllocator:
        def __new__(cls, *_args: object, **_kwargs: object) -> 'ReplacementAllocator':
            return cast('ReplacementAllocator', replacement)

    class ReplacedResult(BenchmarkResult, ReplacementAllocator):
        pass

    assert ReplacedResult('memory_latency', unit='iterations/s') is replacement


def test_result_defaults_support_a_read_only_instance_dict() -> None:
    def read_only(result: BenchmarkResult) -> Mapping[str, object]:
        return MappingProxyType(vars(BenchmarkResult)['__dict__'].__get__(result))

    result_type = type('ReadOnlyResult', (BenchmarkResult,), {'__dict__': property(read_only)})
    cpu = result_type('single_core', status='completed', score=42.0)
    assert asdict(cpu)['score'] == 42.0
    assert cpu.reference_run is PI_REFERENCE_RUN
    memory = result_type('memory_latency', status='completed', score=42.0)
    assert asdict(memory)['unit'] == 'ns/access'
    assert memory.reference_run is PI_MEMORY_REFERENCE_RUN


def test_result_defaults_do_not_consult_a_user_field_descriptor() -> None:
    def read_benchmark(_result: BenchmarkResult) -> str:
        pytest.fail('reading a caller-defined benchmark descriptor during initialization')

    def write_benchmark(result: BenchmarkResult, benchmark: str) -> None:
        object.__setattr__(result, '_benchmark', benchmark)

    result_type = type('DescriptorResult', (BenchmarkResult,), {
        'benchmark': property(read_benchmark, write_benchmark),
    })
    assert vars(result_type('single_core'))['_benchmark'] == 'single_core'


@dataclass(frozen=True)
class IndependentHookResult(BenchmarkResult):
    tag: str = 'capture'

    def __post_init__(self) -> None:
        assert self.tag


@pytest.mark.parametrize('benchmark', ['single_core', 'custom_cpu', 'memory_latency'])
def test_dataclass_subclass_with_own_init_hook_keeps_its_data_fields(benchmark: str) -> None:
    result = IndependentHookResult(benchmark, unit='cycles/s', reference_run=PI_REFERENCE_RUN)
    state = vars(pickle.loads(pickle.dumps(result)))
    assert state.keys() == {field.name for field in fields(result)}
    assert state['unit'] == 'cycles/s'
    assert state['docs'] == BENCHMARKS_DOCS.get(benchmark, {})
    rebuilt = IndependentHookResult(**state)
    assert rebuilt == result
    assert rebuilt.docs == state['docs']


@dataclass(frozen=True)
class LatencyResult(BenchmarkResult):
    benchmark: str = 'memory_latency'


def test_subclass_can_declare_its_benchmark_and_keep_explicit_metadata() -> None:
    explicit = LatencyResult(unit='iterations/s', reference_run=PI_REFERENCE_RUN)
    assert explicit.unit == 'iterations/s'
    assert explicit.reference_run is PI_REFERENCE_RUN

    @dataclass(frozen=True)
    class BandwidthResult(BenchmarkResult):  # type: ignore[override]  # init=False removes benchmark from __replace__.
        benchmark: str = field(default_factory=lambda: 'memory_bandwidth', init=False)

    bandwidth = BandwidthResult(unit='batches/s', reference_run=PI_MEMORY_REFERENCE_RUN)
    assert bandwidth.benchmark == 'memory_bandwidth'
    assert bandwidth.unit == 'batches/s'
    assert bandwidth.reference_run is PI_MEMORY_REFERENCE_RUN


def test_dataclass_subclass_can_declare_an_initvar() -> None:
    @dataclass(frozen=True)
    class Capture(BenchmarkResult):
        source: InitVar[str] = 'device'

    cpu = Capture('single_core', source='local')
    assert cpu.unit == 'iterations/s'
    memory = Capture(
        'memory_latency', source='pi', unit='ns/access', reference_run=PI_MEMORY_REFERENCE_RUN,
    )
    assert memory.reference_run is PI_MEMORY_REFERENCE_RUN


def test_dataclass_subclass_retains_a_mixin_post_init_hook() -> None:
    class SourceMixin:
        def __post_init__(self, source: str) -> None:
            object.__setattr__(self, 'captured_source', source)

    @dataclass(frozen=True)
    class Capture(BenchmarkResult, SourceMixin):
        source: InitVar[str] = 'device'

    assert vars(Capture('single_core', source='local'))['captured_source'] == 'local'


def test_inherited_initializer_does_not_call_subclass_post_init() -> None:
    class Capture(BenchmarkResult):
        def __post_init__(self, _source: str) -> None:
            pytest.fail('the inherited initializer never calls this hook')

    assert Capture('single_core').unit == 'iterations/s'
    assert Capture('memory_latency').unit == 'ns/access'


def test_slotted_dataclass_subclass_can_defer_benchmark_assignment() -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    @dataclass(frozen=True, slots=True)
    class DraftResult(BenchmarkResult):  # type: ignore[override]  # init=False removes benchmark from __replace__.
        benchmark: str = field(init=False, repr=False, compare=False)

    draft = DraftResult(score=100.0, status='completed')
    assert "status='completed'" in repr(draft)
    assert draft.docs == {}
    object.__setattr__(draft, 'benchmark', 'single_core')
    assert draft.benchmark == 'single_core'
    assert draft.unit == 'iterations/s'
    assert draft.docs == BENCHMARKS_DOCS['single_core']


def test_result_constructor_keeps_dataclass_introspection_and_pickle_support() -> None:
    """Only the public wrapper adds docs. Readers unwrapping it must still see the full measurement signature."""
    original = tuple(signature(unwrap(BenchmarkResult.__init__)).parameters.values())[1:]
    public = signature(BenchmarkResult).parameters
    assert tuple(public.values())[:-1] == original
    assert public['docs'].kind == Parameter.KEYWORD_ONLY
    assert getfullargspec(BenchmarkResult).args == getfullargspec(unwrap(BenchmarkResult.__init__)).args
    result = BenchmarkResult('memory_bandwidth')
    assert pickle.loads(pickle.dumps(result)) == result
    with pytest.raises(TypeError, match='unexpected keyword argument'):
        BenchmarkResult('memory_bandwidth', extra=True)  # type: ignore[call-arg]


def test_memory_calibration_matches_pooled_measurements() -> None:
    path = Path(__file__).resolve().parents[1] / 'native/reference-calibration.json'
    memory = json.loads(path.read_text())['memory']
    assert memory['run'] == json.loads(json.dumps(asdict(PI_MEMORY_REFERENCE_RUN)))
    assert MEMORY_BENCHMARKS == ('memory_bandwidth', 'memory_latency')
    first, last = memory['measurements'][0], memory['measurements'][-1]
    assert memory['run']['started_at_unix_seconds'] == first['started_at_unix_seconds']
    assert memory['run']['start_temperature_c'] == first['start_temperature_c']
    assert memory['run']['end_temperature_c'] == last['end_temperature_c']
    for entry in PI_MEMORY_REFERENCE_RUN.results:
        measurements = [row for row in memory['measurements'] if row['benchmark'] == entry.benchmark]
        assert [row['repeat'] for row in measurements] == [1, 2, 3]
        totals = memory['totals'][entry.benchmark]
        assert totals['iterations'] == sum(row['iterations'] for row in measurements)
        assert totals['elapsed_seconds'] == pytest.approx(
            fsum(row['elapsed_seconds'] for row in measurements), rel=0, abs=1e-12,
        )
        for row in measurements:
            assert row['unit'] == totals['unit']
            assert row['workers'] == totals['workers']
            assert row['elapsed_seconds'] >= memory['provenance']['measurement_seconds']
            assert row['score'] == _memory_score(entry.benchmark, row['iterations'], row['elapsed_seconds'])
        assert entry.score == _memory_score(entry.benchmark, totals['iterations'], totals['elapsed_seconds'])


def _memory_score(benchmark: str, iterations: int, elapsed_seconds: float) -> float:
    rate = iterations / elapsed_seconds
    if benchmark == 'memory_bandwidth':
        return rate * 393_216 / 1e9
    return 1e9 / (rate * 1024)


@pytest.mark.parametrize('benchmark', MEMORY_BENCHMARKS)
def test_run_reads_memory_score_units_and_pi_equivalent(benchmark: str) -> None:
    events: List[Progress] = []
    result = run(benchmark, warmup_seconds=0.05, measurement_seconds=0.2, on_progress=events.append)
    assert result.success, result.reason
    assert result.reference_run is PI_MEMORY_REFERENCE_RUN
    assert result.docs == BENCHMARKS_DOCS[benchmark]
    assert result.unit in result.docs['EN']
    assert all(event.docs == result.docs for event in events)
    assert result.iterations > 0
    assert result.elapsed_seconds >= result.measurement_seconds
    score = result.score
    assert score is not None
    assert score == _memory_score(benchmark, result.iterations, result.elapsed_seconds)
    assert events[-1].phase == 'completed'
    assert events[-1].iterations == result.iterations
    assert events[-1].phase_elapsed_seconds == result.elapsed_seconds
    assert sum(sample.iterations for sample in result.samples) == result.iterations
    assert fsum(sample.duration_seconds for sample in result.samples) == pytest.approx(result.elapsed_seconds)
    assert result.samples[-1].elapsed_seconds == result.elapsed_seconds
    for sample in result.samples:
        assert sample.duration_seconds > 0
        assert sample.iterations_per_second == sample.iterations / sample.duration_seconds

    reference = next(entry.score for entry in PI_MEMORY_REFERENCE_RUN.results if entry.benchmark == benchmark)
    if benchmark == 'memory_bandwidth':
        assert result.unit == 'GB/s'
        assert 1 <= result.workers <= 512
        assert result.pi_equivalent == score / reference
    else:
        assert result.unit == 'ns/access'
        assert result.workers == 1
        assert result.pi_equivalent == reference / score


@pytest.mark.parametrize('benchmark', MEMORY_BENCHMARKS)
@pytest.mark.parametrize('phase', ['warmup', 'measurement'])
def test_cancelled_memory_run_counts_only_measurement_work(benchmark: str, phase: str) -> None:
    runner = BenchmarkRunner()
    events: List[Progress] = []

    def cancel_after_work(event: Progress) -> None:
        events.append(event)
        if event.phase == phase and event.iterations > 0:
            runner.cancel()

    result = runner.run(
        benchmark, warmup_seconds=10 if phase == 'warmup' else 0,
        measurement_seconds=10, on_progress=cancel_after_work,
    )
    assert result.status == events[-1].phase == 'cancelled'
    assert result.docs == BENCHMARKS_DOCS[benchmark]
    assert all(event.docs == result.docs for event in events)
    assert result.reference_run is PI_MEMORY_REFERENCE_RUN
    assert result.score is None
    assert result.pi_equivalent is None
    assert events[-2].phase == phase
    assert events[-2].iterations > 0
    assert events[-1].iterations == result.iterations
    if phase == 'warmup':
        assert result.iterations == 0
        assert result.elapsed_seconds == 0
        assert not result.samples
    else:
        assert result.iterations >= events[-2].iterations
        assert result.elapsed_seconds > 0
        assert sum(sample.iterations for sample in result.samples) == result.iterations
        assert result.samples[-1].elapsed_seconds == result.elapsed_seconds


@pytest.mark.parametrize(('benchmark', 'unit'), [('memory_bandwidth', 'GB/s'), ('memory_latency', 'ns/access')])
def test_invalid_memory_window_retains_calibration(benchmark: str, unit: str) -> None:
    events: List[Progress] = []
    result = run(benchmark, warmup_seconds=0, measurement_seconds=0, on_progress=events.append)
    assert result.status == 'failed'
    assert result.reason == 'measurement_seconds must be finite and positive'
    assert result.benchmark == benchmark
    assert result.unit == unit
    assert result.reference_run is PI_MEMORY_REFERENCE_RUN
    assert result.docs == BENCHMARKS_DOCS[benchmark]
    assert result.reference_machine is PI_REFERENCE_MACHINE
    assert result.score is result.pi_equivalent is None
    assert result.iterations == 0
    assert not result.samples
    assert not events


def test_memory_scores_do_not_make_a_cpu_suite() -> None:
    results = tuple(BenchmarkResult(entry.benchmark, status='completed', score=entry.score, pi_equivalent=1.0)
                    for entry in PI_MEMORY_REFERENCE_RUN.results)
    assert SuiteResult.from_results(results).aggregated_scores.pi_equivalent is None


@pytest.mark.parametrize(('input_name', 'expected', 'unit', 'reference'), [
    ('latency alias', 'memory_latency', 'ns/access', PI_MEMORY_REFERENCE_RUN),
    ('memory_bandwidth', 'memory_latency', 'ns/access', PI_MEMORY_REFERENCE_RUN),
    ('memory_latency', 'single_core', 'iterations/s', PI_REFERENCE_RUN),
])
def test_memory_aliases_report_the_executed_benchmark(
    input_name: str, expected: str, unit: str, reference: ReferenceRun,
) -> None:
    class Name(str):
        __slots__ = ()
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            return other == expected

    name = Name(input_name)
    events: List[Progress] = []
    result = run(name, warmup_seconds=0, measurement_seconds=0.2, on_progress=events.append)
    assert result.success, result.reason
    assert str(result.benchmark) == expected
    assert result.unit == unit
    assert result.reference_run is reference
    assert events
    assert all(str(event.benchmark) == expected for event in events)
    failed = run(name, warmup_seconds=0, measurement_seconds=0)
    assert failed.status == 'failed'
    assert str(failed.benchmark) == expected
    assert failed.unit == unit
    assert failed.reference_run is reference


def test_memory_runs_reject_same_version_cpu_only_native_library(monkeypatch: pytest.MonkeyPatch) -> None:
    library = Native().lib

    class OlderLibrary:
        def __getattr__(self, name: str) -> Any:
            if name == 'benchset_benchmark_match_catalog':
                raise AttributeError(name)
            if name == 'benchset_create':
                return forbidden
            return getattr(library, name)

    def forbidden() -> None:
        pytest.fail('a CPU-only library must be rejected before allocation')

    monkeypatch.setattr(ctypes, 'CDLL', lambda _path: OlderLibrary())
    result = run('memory_latency', warmup_seconds=0, measurement_seconds=0)
    assert result.status == 'failed'
    assert result.reason == 'native library is missing required symbol: benchset_benchmark_match_catalog'
