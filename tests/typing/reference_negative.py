"""Intentional consumer errors: required metadata types and frozen fields."""

from typing import cast

from benchset import (
    PI_REFERENCE_MACHINE,
    BenchmarkResult,
    Progress,
    ReferenceMachine,
    ReferenceRun,
)

result = BenchmarkResult('single_core')
machine: ReferenceMachine = result.reference_run
reference: ReferenceRun = result.reference_machine
BenchmarkResult('single_core', reference_machine=None)
BenchmarkResult('single_core', reference_run=None)
result.reference_machine = PI_REFERENCE_MACHINE
result_docs = cast(object, result.dcos)
progress_docs = cast(object, Progress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8).dcos)
