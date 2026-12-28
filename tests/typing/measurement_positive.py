"""Both pre-auto client fields and new subclass keywords should pass static analysis."""

import sys
from dataclasses import dataclass, replace
from enum import Enum

from benchset import BenchmarkResult, MeasurementMode


class Profile(Enum):
    LIGHT = 'light'
    FULL = 'full'


@dataclass(frozen=True)
class Report(BenchmarkResult):
    mode: Profile = Profile.LIGHT


@dataclass(frozen=True)
class Legacy(BenchmarkResult):
    mode: str = 'manual'


@dataclass(frozen=True)
class Tagged(BenchmarkResult):
    label: str = 'client'


def replay_duration(record: BenchmarkResult) -> MeasurementMode:
    """Legacy clients can own mode, so narrow their labels before scheduling another benchmark."""
    return 'auto' if record.mode == 'auto' else record.measurement_seconds


profile: Profile = Report('single_core', mode=Profile.FULL).mode
legacy = Legacy('single_core', mode='manual')
label: str = legacy.mode
if sys.version_info >= (3, 10):
    automatic = Tagged('single_core', mode='auto', max_deviation_percent=2, confidence_percent=99, target_met=True)
else:
    automatic = replace(Tagged('single_core'), mode='auto', confidence_percent=99)
