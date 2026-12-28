"""Sustained CPU and memory benchmarks backed by Rust."""

from benchset._metadata import BENCHMARKS_DOCS as BENCHMARKS_DOCS
from benchset.api import (
    BenchmarkRunner as BenchmarkRunner,
    run as run,
    run_all as run_all,
)
from benchset.models import (
    BENCHMARKS as BENCHMARKS,
    DEFAULT_AUTO_MAX_SECONDS as DEFAULT_AUTO_MAX_SECONDS,
    DEFAULT_CONFIDENCE_PERCENT as DEFAULT_CONFIDENCE_PERCENT,
    DEFAULT_MAX_DEVIATION_PERCENT as DEFAULT_MAX_DEVIATION_PERCENT,
    DEFAULT_MEASUREMENT_SECONDS as DEFAULT_MEASUREMENT_SECONDS,
    DEFAULT_WARMUP_SECONDS as DEFAULT_WARMUP_SECONDS,
    MEMORY_BENCHMARKS as MEMORY_BENCHMARKS,
    AggregatedScores as AggregatedScores,
    BenchmarkResult as BenchmarkResult,
    MeasurementMode as MeasurementMode,
    Progress as Progress,
    Sample as Sample,
    SuiteResult as SuiteResult,
    __version__ as __version__,
)
from benchset.reference import (
    PI_MEMORY_REFERENCE_RUN as PI_MEMORY_REFERENCE_RUN,
    PI_REFERENCE_MACHINE as PI_REFERENCE_MACHINE,
    PI_REFERENCE_RUN as PI_REFERENCE_RUN,
    ReferenceBenchmarkResult as ReferenceBenchmarkResult,
    ReferenceMachine as ReferenceMachine,
    ReferenceRun as ReferenceRun,
)
