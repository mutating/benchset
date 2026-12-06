"""Public, immutable measurement objects."""

from dataclasses import dataclass
from functools import wraps
from importlib.metadata import version
from inspect import signature
from typing import TYPE_CHECKING, Optional, Protocol, Tuple, cast

from benchset._metadata import BENCHMARK_NAMES, DATA, MEMORY_BENCHMARK_IDS
from benchset.reference import (
    PI_MEMORY_REFERENCE_RUN,
    PI_REFERENCE_MACHINE,
    PI_REFERENCE_RUN,
    ReferenceMachine,
    ReferenceRun,
)

__version__ = version('benchset')
_benchmarks = tuple(benchmark['name'] for benchmark in DATA['benchmarks'])
BENCHMARKS = cast(Tuple[str, str], _benchmarks)
_memory_benchmarks = tuple(benchmark['name'] for benchmark in DATA['memory_benchmarks'])
MEMORY_BENCHMARKS = cast(Tuple[str, str], _memory_benchmarks)
_MEMORY_UNITS = {benchmark['name']: benchmark['unit'] for benchmark in DATA['memory_benchmarks']}
_CPU_UNIT = 'iterations/s'
DEFAULT_WARMUP_SECONDS = DATA['default_warmup_seconds']
DEFAULT_MEASUREMENT_SECONDS = DATA['default_measurement_seconds']


def _memory_unit(benchmark: str) -> Optional[str]:
    if issubclass(type(benchmark), str):
        return _MEMORY_UNITS.get(str.__str__(benchmark))
    return None


def _result_name(name: str, benchmark_id: int) -> str:
    if benchmark_id in MEMORY_BENCHMARK_IDS or _memory_unit(name) is not None:
        return BENCHMARK_NAMES.get(benchmark_id, name)
    return name


def _score_metadata(benchmark: str) -> Tuple[str, ReferenceRun]:
    unit = _memory_unit(benchmark)
    return (_CPU_UNIT, PI_REFERENCE_RUN) if unit is None else (unit, PI_MEMORY_REFERENCE_RUN)


@dataclass(frozen=True)
class Progress:
    benchmark: str
    phase: str
    workers: int
    fraction: float
    phase_elapsed_seconds: float
    phase_duration_seconds: float
    iterations: int


@dataclass(frozen=True)
class Sample:
    elapsed_seconds: float
    duration_seconds: float
    iterations: int
    iterations_per_second: float


@dataclass(frozen=True)
class BenchmarkResult:
    """Measurement with an optional double-precision Pi multiplier.

    pi_equivalent divides throughput by reference throughput, or reference
    latency by measured latency. Completed results retain it even when unstable.
    The base initializer supplies omitted units and calibration for registered
    memory benchmarks. Dataclass subclasses with their own generated initializer
    use their declared field defaults. Pass unit and reference_run explicitly
    when constructing a memory result with such an initializer.
    """

    benchmark: str
    version: str = __version__
    status: str = 'failed'
    reason: Optional[str] = None
    score: Optional[float] = None
    unit: str = _CPU_UNIT
    workers: int = 0
    warmup_seconds: float = DEFAULT_WARMUP_SECONDS
    measurement_seconds: float = DEFAULT_MEASUREMENT_SECONDS
    elapsed_seconds: float = 0.0
    iterations: int = 0
    checksum: int = 0
    samples: Tuple[Sample, ...] = ()
    variation_percent: Optional[float] = None
    unstable: bool = False
    pi_equivalent: Optional[float] = None
    reference_machine: ReferenceMachine = PI_REFERENCE_MACHINE
    reference_run: ReferenceRun = PI_REFERENCE_RUN

    @property
    def success(self) -> bool:
        return self.status == 'completed'


if TYPE_CHECKING:  # pragma: no cover
    class _ResultInitializer(Protocol):
        def __call__(
            self, result: BenchmarkResult, benchmark: str, /, *args: object, **kwargs: object,
        ) -> None: ...


_initialize_result = cast('_ResultInitializer', BenchmarkResult.__init__)
_RESULT_SIGNATURE = signature(_initialize_result)
_result_arguments = tuple(_RESULT_SIGNATURE.parameters)[2:]
_unit_position = _result_arguments.index('unit')
_reference_run_position = _result_arguments.index('reference_run')


@wraps(_initialize_result)
def _init_result(self: BenchmarkResult, benchmark: str, *args: object, **kwargs: object) -> None:
    unit, reference_run = _score_metadata(benchmark)
    if reference_run is PI_MEMORY_REFERENCE_RUN:
        if len(args) <= _unit_position:
            kwargs.setdefault('unit', unit)
        if len(args) <= _reference_run_position:
            kwargs.setdefault('reference_run', reference_run)
    _initialize_result(self, benchmark, *args, **kwargs)


_init_result.__signature__ = _RESULT_SIGNATURE  # type: ignore[attr-defined]
BenchmarkResult.__init__ = _init_result  # type: ignore[method-assign]


@dataclass(frozen=True)
class AggregatedScores:
    """Full-suite scores; Pi equivalent is the geometric mean of all ratios."""

    pi_equivalent: Optional[float] = None


@dataclass(frozen=True)
class SuiteResult:
    results: Tuple[BenchmarkResult, ...]
    aggregated_scores: AggregatedScores

    @classmethod
    def from_results(cls, results: Tuple[BenchmarkResult, ...]) -> 'SuiteResult':
        # Load Rust only when computing, preserving the native-free constructor.
        from benchset._aggregate import aggregate  # noqa: PLC0415

        return cls(results, AggregatedScores(pi_equivalent=aggregate(results)))
