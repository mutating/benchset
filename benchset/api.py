"""Python API with cancellation and a synchronized native-handle lifetime."""

import signal
from dataclasses import dataclass as _dataclass
from inspect import BoundArguments, Parameter, Signature
from threading import RLock, current_thread, main_thread
from types import FrameType
from typing import TYPE_CHECKING, Callable, Dict, Optional, Tuple, TypeVar, Union, cast

from benchset._metadata import (
    BENCHMARK_NAMES,
    MEMORY_BENCHMARK_IDS,
    _result_name,
)
from benchset._native import (
    Native,
    _Auto,
    _BenchmarkExecutionError,
    _failed_result,
    _HostComparisonError,
    _raise_original,
    _SuiteConfigurationError,
)
from benchset.models import (
    BENCHMARKS,
    DEFAULT_AUTO_MAX_SECONDS,
    DEFAULT_CONFIDENCE_PERCENT,
    DEFAULT_MAX_DEVIATION_PERCENT,
    DEFAULT_MEASUREMENT_SECONDS,
    DEFAULT_WARMUP_SECONDS,
    AggregatedScores,
    BenchmarkResult,
    MeasurementMode,
    Progress,
    SuiteResult,
    _is_auto,
    _with_docs,
)

_HostValue = TypeVar('_HostValue')


# A distinct ordinary float keeps raw configuration templates serializable.
# Identity distinguishes an omitted warmup from an explicit 120, including
# the public constant. Previously imported functions can outlive a reload.
if '_WARMUP' not in globals():  # type: ignore[misc]  # Module globals are heterogeneous.
    _WARMUP = float(str(DEFAULT_WARMUP_SECONDS))


class _RunArguments(BoundArguments):
    def apply_defaults(self) -> None:
        """Resolve omitted warmup before a wrapper serializes the bound call."""
        super().apply_defaults()
        arguments: Dict[str, object] = self.arguments
        if arguments.get('warmup_seconds') is _WARMUP:
            arguments['warmup_seconds'] = 0.0 if _is_auto(arguments.get('measurement_seconds')) else DEFAULT_WARMUP_SECONDS


class _RunSignature(Signature):
    _bound_arguments_cls = cast(type, _RunArguments)

    def __reduce__(self) -> Tuple[object, ...]:
        # A float loses its identity in transit. Preserve omission only for
        # the original default, never for an explicit functools.partial.
        reduction = cast(Tuple[object, ...], super().__reduce__())
        warmup = self.parameters.get('warmup_seconds')
        if warmup is not None and cast(object, warmup.default) is _WARMUP:
            return (_restore_run_signature, *reduction[1:])
        return reduction


def _restore_run_signature(parameters: Tuple[Parameter, ...]) -> _RunSignature:
    return _RunSignature([p.replace(default=_WARMUP) if p.name == 'warmup_seconds' else p for p in parameters])


def _target(
    measurement: MeasurementMode, limit: Optional[float], deviation: Optional[float], confidence: Optional[float],
) -> Optional[_Auto]:
    if _is_auto(measurement):
        return _Auto(
            None if limit is None else float(limit),
            DEFAULT_MAX_DEVIATION_PERCENT if deviation is None else float(deviation),
            DEFAULT_CONFIDENCE_PERCENT if confidence is None else float(confidence),
        )
    # JSON and validating wrappers may forward the numeric default explicitly.
    if limit != DEFAULT_AUTO_MAX_SECONDS or deviation is not None or confidence is not None:
        raise ValueError("automatic measurement settings require measurement_seconds='auto'")
    return None


@_dataclass(eq=False)
class _RunState:
    """Keep cancellation with its call while host validation yields the runner."""

    cancelled: bool = False


class BenchmarkRunner:
    """Reusable runner. Run in a background thread and cancel from any thread.

    A runner permits one active call. Progress callbacks run on that call's
    thread and should return promptly. There is no automatic GUI dispatch.
    """

    def __init__(self) -> None:
        # User signal handlers can reenter cancel() on the calling thread.
        self._lock = RLock()
        self._active: Optional[_RunState] = None
        self._native: Optional[Native] = None
        self._handle: Optional[int] = None
        self._suite = False
        self._on_native: Optional[Callable[[Native], None]] = None

    def cancel(self) -> None:
        """Cancel the active call, including native initialization or warmup."""
        with self._lock:
            if self._active:
                self._active.cancelled = True
            if self._native is not None and self._handle is not None:
                self._native.cancel(self._handle, True) if self._suite else self._native.cancel(self._handle)

    def _release(self, owner: _RunState, native: Optional[Native], handle: Optional[int]) -> None:
        with self._lock:
            if self._active is owner:
                self._handle = None
                self._native = None
                if native is not None and handle is not None:
                    native.free(handle, True) if self._suite else native.free(handle)
                self._active = None

    def run(  # noqa: PLR0913
        self,
        benchmark: str,
        *,
        warmup_seconds: float = _WARMUP,
        measurement_seconds: MeasurementMode = DEFAULT_MEASUREMENT_SECONDS,
        max_deviation_percent: Optional[float] = None,
        confidence_percent: Optional[float] = None,
        max_measurement_seconds: Optional[float] = DEFAULT_AUTO_MAX_SECONDS,
        on_progress: Optional[Callable[[Progress], None]] = None,
    ) -> BenchmarkResult:
        try:
            auto = _target(measurement_seconds, max_measurement_seconds, max_deviation_percent, confidence_percent)
            return cast(BenchmarkResult, self._run(benchmark, warmup_seconds, measurement_seconds, on_progress, auto=auto))
        except _HostComparisonError as error:
            _raise_original(error.error)

    def _run_all(
        self, warmup_seconds: float, measurement_seconds: MeasurementMode,
        on_progress: Optional[Callable[[Progress], None]],
        on_result: Optional[Callable[[BenchmarkResult], bool]] = None,
        *, auto: Optional[_Auto] = None,
    ) -> SuiteResult:
        try:
            return cast(SuiteResult, self._run(BENCHMARKS[0], warmup_seconds, measurement_seconds,
                                              on_progress, on_result, suite=True, auto=auto))
        except (_SuiteConfigurationError, _HostComparisonError) as error:
            # _run has released its native handle and restored signal handling.
            _raise_original(error.error)

    def _run(  # noqa: PLR0913, PLR0915 — One lifetime owner for both execution modes and signal cleanup.
        self, benchmark: str, warmup_seconds: float, measurement_seconds: MeasurementMode,
        on_progress: Optional[Callable[[Progress], None]],
        on_result: Optional[Callable[[BenchmarkResult], bool]] = None,
        *, suite: bool = False, auto: Optional[_Auto] = None,
    ) -> Union[BenchmarkResult, SuiteResult]:
        if warmup_seconds is _WARMUP:
            # A rejected request can return this value directly to a caller
            # who then explicitly reuses it in another measurement mode.
            warmup_seconds = DEFAULT_WARMUP_SECONDS if auto is None else 0.0
        if auto is not None:
            measurement_seconds = auto.limit
        raw_windows = (warmup_seconds, measurement_seconds)
        warmup_seconds = float(warmup_seconds)
        measurement_seconds = float(measurement_seconds)
        if not isinstance(benchmark, str):
            raise TypeError('benchmark must be a string')
        name = benchmark
        result_name = name
        benchmark_rejected = False
        native: Optional[Native] = None
        handle: Optional[int] = None
        interrupted = False
        host_failed = False
        owner = _RunState()

        def failed(reason: str, elapsed: float = 0.0) -> Union[BenchmarkResult, SuiteResult]:
            result = _failed_result(result_name, reason, warmup_seconds, measurement_seconds, auto, elapsed)
            _with_docs(result, known_workload=not benchmark_rejected)
            if suite and on_result is not None:
                on_result(result)
            return SuiteResult((result,), AggregatedScores()) if suite else result

        def completed(result: BenchmarkResult) -> bool:
            return interrupted or (on_result(result) if on_result is not None else False)

        def interrupt(_signum: int, _frame: Optional[FrameType]) -> None:
            nonlocal interrupted
            interrupted = True
            # The runner lock may already be held. Native cancellation is an
            # atomic operation; the local handle is valid until cleanup starts.
            if native is not None and handle is not None:
                native.cancel(handle, True) if suite else native.cancel(handle)

        on_main_thread = current_thread() is main_thread()

        def acquire_signals() -> None:
            # Caller operators may select a new policy before each execution.
            if on_main_thread and signal.getsignal(signal.SIGINT) is signal.default_int_handler:
                signal.signal(signal.SIGINT, interrupt)

        def caller_operation(operation: Callable[[], _HostValue]) -> _HostValue:
            nonlocal host_failed
            owns_signals = on_main_thread and signal.getsignal(signal.SIGINT) is interrupt
            try:
                if owns_signals:
                    signal.signal(signal.SIGINT, signal.default_int_handler)
                return operation()
            except BaseException:
                # Retain the caller's exception through the native cleanup boundary.
                host_failed = True
                raise
            finally:
                if owns_signals and signal.getsignal(signal.SIGINT) is signal.default_int_handler:
                    signal.signal(signal.SIGINT, interrupt)

        def convert_windows() -> Tuple[float, float]:
            try:
                # Both conversions precede the next child's signal ownership.
                return caller_operation(lambda: (float(raw_windows[0]), float(raw_windows[1])))
            finally:
                # Also protect shared-handle cleanup after a caller error.
                acquire_signals()

        try:
            acquire_signals()
            try:
                with self._lock:
                    busy = self._active is not None
                    active_native = self._native
                    if not busy:
                        # Publish activity before loading so cancellation is sticky.
                        self._active = owner
                        # Reentrant signals before the claim may finish another mode.
                        self._suite = suite
                if busy and active_native is not None and auto is active_native._auto:
                    native = active_native
                else:
                    native = Native(auto) if auto else Native()
                if self._on_native is not None:
                    self._on_native(native)
                with self._lock:
                    if self._active is owner:
                        # Caller operators preceded runner ownership before native validation.
                        self._active = None
                benchmark_id, reason = caller_operation(
                    lambda: native.validate_benchmark(
                        name, warmup_seconds, DEFAULT_AUTO_MAX_SECONDS if auto else measurement_seconds,
                        wrap_host=type(name) is not str,
                    ),
                )
                benchmark_rejected = benchmark_id not in BENCHMARK_NAMES
                result_name = _result_name(name, benchmark_id)
                if reason is None and auto is not None:
                    reason = native.auto_error(auto)
                if reason is not None:
                    return failed(reason)
                acquire_signals()
                with self._lock:
                    busy = self._active is not None
                    if not busy:
                        self._active = owner
                        self._suite = suite
                if busy:
                    return failed('this runner is already running')
                handle = native.create(True) if suite else native.create()
                with self._lock:
                    self._native = native
                    self._handle = handle
                    if owner.cancelled or interrupted:
                        native.cancel(handle, True) if suite else native.cancel(handle)
                if suite:
                    return native.execute_suite(handle, warmup_seconds, measurement_seconds,
                                                on_progress, completed, convert_windows)
                # Use the resolved name for memory aliases without replaying their comparisons.
                execution_name = result_name if benchmark_id in MEMORY_BENCHMARK_IDS else name
                return native.execute(
                    handle, execution_name, warmup_seconds, measurement_seconds, on_progress,
                )
            except (OSError, RuntimeError, OverflowError) as error:
                host_failed = False
                if type(error) is _BenchmarkExecutionError:
                    result_name = error.benchmark
                    return failed(str(error), error.elapsed)
                return failed(str(error))
            finally:
                # Stop signal-driven cancellation before freeing this call's
                # handle. _release preserves a concurrent call's ownership.
                current, handle = handle, None
                self._release(owner, native, current)
        finally:
            if on_main_thread and signal.getsignal(signal.SIGINT) is interrupt:
                signal.signal(signal.SIGINT, signal.default_int_handler)
            if interrupted and not host_failed:
                # Raising inside a ctypes callback would lose the exception.
                # Wait until native workers are joined and the handle is freed.
                raise KeyboardInterrupt


def run(  # noqa: PLR0913
    benchmark: str,
    *,
    warmup_seconds: float = _WARMUP,
    measurement_seconds: MeasurementMode = DEFAULT_MEASUREMENT_SECONDS,
    max_deviation_percent: Optional[float] = None,
    confidence_percent: Optional[float] = None,
    max_measurement_seconds: Optional[float] = DEFAULT_AUTO_MAX_SECONDS,
    on_progress: Optional[Callable[[Progress], None]] = None,
) -> BenchmarkResult:
    """Use measurement_seconds='auto' for a precision target and an optional time limit."""
    return BenchmarkRunner().run(
        benchmark,
        warmup_seconds=warmup_seconds,
        measurement_seconds=measurement_seconds,
        max_deviation_percent=max_deviation_percent,
        confidence_percent=confidence_percent,
        max_measurement_seconds=max_measurement_seconds,
        on_progress=on_progress,
    )


def run_all(  # noqa: PLR0913
    *,
    warmup_seconds: float = _WARMUP,
    measurement_seconds: MeasurementMode = DEFAULT_MEASUREMENT_SECONDS,
    max_deviation_percent: Optional[float] = None,
    confidence_percent: Optional[float] = None,
    max_measurement_seconds: Optional[float] = DEFAULT_AUTO_MAX_SECONDS,
    on_progress: Optional[Callable[[Progress], None]] = None,
) -> SuiteResult:
    """Run single_core then multi_core; stop after failure or cancellation."""
    auto = _target(measurement_seconds, max_measurement_seconds, max_deviation_percent, confidence_percent)
    if auto is None:
        return BenchmarkRunner()._run_all(warmup_seconds, measurement_seconds, on_progress)
    return BenchmarkRunner()._run_all(warmup_seconds, measurement_seconds, on_progress, auto=auto)


if not TYPE_CHECKING:  # pragma: no branch - runtime method metadata
    class _EntryAttributes(dict):
        """Keep the entry point's signature local when functools.wraps copies its attributes."""

        def __iter__(self):
            return (name for name in super().__iter__() if name != '__signature__')

        def keys(self):
            return tuple(self)

    # inspect follows __wrapped__ by default. Keeping the signature on
    # its owner also lets follow_wrapped=False see a wrapper's own options.
    for _entry in (run, run_all, BenchmarkRunner.run):
        _entry.__dict__ = _EntryAttributes(vars(_entry), __signature__=_RunSignature.from_callable(_entry))
