"""Reference metadata is available without Optional narrowing or native code."""

from dataclasses import replace
from typing import Dict, Mapping, Optional, Tuple, TypedDict, Union

from benchset import (
    BENCHMARKS,
    BENCHMARKS_DOCS,
    PI_REFERENCE_MACHINE,
    PI_REFERENCE_RUN,
    AggregatedScores,
    BenchmarkResult,
    BenchmarkRunner,
    Progress,
    ReferenceMachine,
    ReferenceRun,
    SuiteResult,
    run,
    run_all,
)

benchmarks: Tuple[str, str] = BENCHMARKS
catalog: Mapping[str, Mapping[str, str]] = BENCHMARKS_DOCS


class SavedProgress(TypedDict):
    benchmark: str
    phase: str
    workers: int
    fraction: float
    phase_elapsed_seconds: float
    phase_duration_seconds: float
    iterations: int
    docs: Mapping[str, str]


def restore_progress(state: SavedProgress) -> Progress:
    return Progress(**state)


def description(snapshot: Union[BenchmarkResult, Progress]) -> Dict[str, str]:
    return snapshot.docs


def metadata(result: BenchmarkResult) -> Tuple[ReferenceMachine, ReferenceRun]:
    machine: ReferenceMachine = result.reference_machine
    reference: ReferenceRun = result.reference_run
    score: float = reference.results[0].score
    memory: int = machine.memory_bytes
    assert score > 0
    assert memory > 0
    if result.benchmark in catalog:
        assert description(result) == catalog[result.benchmark]
    return machine, reference


def main() -> None:
    """Keep suite factories, tuples and optional scores usable by strict consumers."""
    suite: SuiteResult = run_all(warmup_seconds=-1)
    scores: AggregatedScores = suite.aggregated_scores
    suite_results: Tuple[BenchmarkResult, ...] = suite.results
    aggregate: Optional[float] = scores.pi_equivalent
    rebuilt: SuiteResult = SuiteResult.from_results(suite_results)
    assert rebuilt.results == suite_results
    assert rebuilt.aggregated_scores.pi_equivalent == aggregate
    assert aggregate is None
    results = (
        BenchmarkResult('single_core'),
        BenchmarkRunner().run('unknown'),
        run('multi_core', measurement_seconds=0),
        *suite_results,
    )
    for result in results:
        machine, reference = metadata(result)
        assert machine is PI_REFERENCE_MACHINE
        assert reference is PI_REFERENCE_RUN
    assert description(Progress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)) == catalog['multi_core']
    assert description(Progress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, docs=catalog['multi_core'])) == (
        catalog['multi_core']
    )
    assert BenchmarkResult('single_core', docs=catalog['single_core']).docs == catalog['single_core']
    custom_machine = replace(PI_REFERENCE_MACHINE, name='consumer machine')
    custom_run = replace(PI_REFERENCE_RUN, warmup_seconds=1.0)
    custom = BenchmarkResult('single_core', reference_machine=custom_machine, reference_run=custom_run)
    assert metadata(custom) == (custom_machine, custom_run)


if __name__ == '__main__':
    main()
