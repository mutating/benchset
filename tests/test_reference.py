"""Public calibration models, native multiplier mapping and CLI semantics."""

import asyncio
import copyreg
import ctypes
import gc
import io
import json
import pickle
import pickletools
import subprocess
import sys
import weakref
from collections import (
    ChainMap,
    OrderedDict,
    UserDict,
    UserList,
    defaultdict,
    deque,
    namedtuple,
)
from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from dataclasses import (
    MISSING,
    FrozenInstanceError,
    InitVar,
    asdict,
    astuple,
    dataclass,
    field as dataclass_field,
    fields,
    make_dataclass,
    replace,
)
from datetime import datetime, timezone
from enum import Enum, IntEnum
from functools import (
    cached_property,
    partial,
    partialmethod,
    singledispatchmethod,
    wraps,
)
from importlib import import_module
from inspect import Parameter, getcallargs, getfullargspec, ismethod, signature
from multiprocessing.reduction import ForkingPickler
from pathlib import Path
from threading import Barrier, Event, Thread, get_ident
from types import (
    CodeType,
    MemberDescriptorType,
    MethodType,
    ModuleType,
    SimpleNamespace,
)
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
    Dict,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    SupportsIndex,
    Tuple,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

import pytest

import benchset
import benchset._native as native_api
from benchset import (
    BENCHMARKS,
    DEFAULT_MEASUREMENT_SECONDS,
    DEFAULT_WARMUP_SECONDS,
    PI_REFERENCE_MACHINE,
    PI_REFERENCE_RUN,
    BenchmarkResult,
    BenchmarkRunner,
    Progress,
    ReferenceBenchmarkResult,
    ReferenceMachine,
    ReferenceRun,
    Sample,
    __version__,
    api,
    cli,
    models,
    reference as reference_api,
    run,
    run_all,
)
from benchset._native import Native
from tests.helpers import assert_result_references, mock_suite
from tests.test_semantics import CallbackLibrary, ManagedNative, ResultLibrary

REFERENCE_SCORES = {
    'single_core': 47231.227029007096,
    'multi_core': 181953.17419139884,
}


def assert_short_native_result_references_and_multiplier(result: BenchmarkResult) -> None:
    assert_result_references(result)
    if result.success:
        assert result.score is not None
        assert result.score == result.iterations / result.elapsed_seconds
        assert result.pi_equivalent == result.score / REFERENCE_SCORES[result.benchmark]
    else:
        # A worker can be descheduled beyond this intentionally short window.
        assert result.status == 'failed', result.reason
        assert result.reason == 'measurement window was too short to complete any work'
        assert result.iterations == result.checksum == 0
        assert result.score is result.pi_equivalent is result.variation_percent is None
        assert not result.unstable
        assert all(sample.iterations == sample.iterations_per_second == 0 for sample in result.samples)


@pytest.mark.parametrize('benchmark', BENCHMARKS)
def test_result_reference_fields_are_public_required_types_with_global_defaults(benchmark: str) -> None:
    result = BenchmarkResult(benchmark)
    assert_result_references(result)
    annotations = get_type_hints(BenchmarkResult)
    assert annotations['reference_machine'] is ReferenceMachine
    assert annotations['reference_run'] is ReferenceRun
    result_fields = {field.name: field for field in fields(BenchmarkResult)}
    assert result_fields['reference_machine'].default is PI_REFERENCE_MACHINE
    assert result_fields['reference_run'].default is PI_REFERENCE_RUN
    assert reference_api.PI_REFERENCE_MACHINE is result.reference_machine
    assert reference_api.PI_REFERENCE_RUN is result.reference_run


def test_result_reference_fields_are_frozen_and_replace_preserves_reference_identity() -> None:
    result = BenchmarkResult('single_core')
    for field, replacement in [('reference_machine', PI_REFERENCE_MACHINE), ('reference_run', PI_REFERENCE_RUN)]:
        with pytest.raises(FrozenInstanceError):
            setattr(result, field, replacement)
        with pytest.raises(FrozenInstanceError):
            delattr(result, field)
    for value, field, replacement in [
        (result.reference_machine, 'name', 'changed'),
        (result.reference_run, 'warmup_seconds', 0),
        (result.reference_run.results[0], 'score', 0),
    ]:
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, replacement)
    with pytest.raises(TypeError):
        result.reference_run.results[0] = ReferenceBenchmarkResult('single_core', 0)  # type: ignore[index]
    assert_result_references(replace(result, reason='changed diagnostic'))

    # The public dataclass still permits explicitly supplied calibration values.
    custom_machine = replace(PI_REFERENCE_MACHINE, name='consumer machine')
    custom_run = replace(PI_REFERENCE_RUN, warmup_seconds=1.0)
    custom = BenchmarkResult('multi_core', reference_machine=custom_machine, reference_run=custom_run)
    changed = replace(custom, status='completed')
    assert changed.reference_machine is custom_machine
    assert changed.reference_run is custom_run
    replaced = replace(result, reference_machine=custom_machine, reference_run=custom_run)
    assert replaced.reference_machine is custom_machine
    assert replaced.reference_run is custom_run
    assert_result_references(result)


def test_result_reference_serialization_copies_data_without_mutating_globals() -> None:
    result = BenchmarkResult('single_core', status='completed', score=8.0, pi_equivalent=0.5,
                             samples=(Sample(1, 1, 8, 8.0),))
    payload = asdict(result)
    assert payload['reference_machine'] == asdict(PI_REFERENCE_MACHINE)
    assert payload['reference_run'] == asdict(PI_REFERENCE_RUN)
    serialized = json.loads(json.dumps(payload, allow_nan=False))
    assert serialized['benchmark'] == result.benchmark
    assert serialized['pi_equivalent'] == 0.5
    assert serialized['reference_machine'] == asdict(PI_REFERENCE_MACHINE)
    assert serialized['reference_run'] == json.loads(json.dumps(asdict(PI_REFERENCE_RUN)))
    assert type(serialized['reference_run']['started_at_unix_seconds']) is float
    assert 'started_at' not in serialized['reference_run']
    payload['reference_machine']['name'] = 'changed copy'
    payload['reference_run']['results'][0]['score'] = 0
    assert result.reference_machine.name == 'Raspberry Pi 5 Model B Rev 1.0'
    assert result.reference_run.results[0].score == REFERENCE_SCORES['single_core']
    # Ordinary copying/serialization promises equal data, not singleton identity.
    assert deepcopy(result) == result
    assert pickle.loads(pickle.dumps(result)) == result
    assert_result_references(result)


def test_calibration_fixture_python_and_native_metadata_agree_without_a_handle() -> None:
    calibration = json.loads((Path(__file__).resolve().parents[1] / 'native/reference-calibration.json').read_text())
    assert calibration['machine'] == asdict(PI_REFERENCE_MACHINE)
    assert calibration['run'] == json.loads(json.dumps(asdict(PI_REFERENCE_RUN)))
    for name, score in REFERENCE_SCORES.items():
        total = calibration['totals'][name]
        assert total['iterations'] / total['elapsed_seconds'] == score

    native = Native()
    machine = native_api.CReferenceMachine()
    assert native.lib.benchset_reference_machine(ctypes.byref(machine), ctypes.sizeof(machine)) == 1
    for field in ('name', 'short_name', 'os_name', 'os_version', 'cpu_architecture'):
        assert getattr(machine, field).decode('utf-8') == calibration['machine'][field]
    assert machine.memory_bytes == calibration['machine']['memory_bytes']
    assert machine.cpu_cores == calibration['machine']['cpu_cores']

    reference = native_api.CReferenceRun()
    assert native.lib.benchset_reference_run(ctypes.byref(reference), ctypes.sizeof(reference)) == 1
    for field in ('started_at_unix_seconds', 'start_temperature_c', 'end_temperature_c', 'warmup_seconds'):
        assert getattr(reference, field) == calibration['run'][field]
    assert reference.result_count == len(calibration['run']['results'])
    for index, expected in enumerate(calibration['run']['results']):
        result = native_api.CReferenceBenchmarkResult()
        assert native.lib.benchset_reference_result(index, ctypes.byref(result), ctypes.sizeof(result)) == 1
        assert result.benchmark.decode('utf-8') == expected['benchmark']
        assert result.score == expected['score']


def test_public_machine_and_run_models_have_exact_recorded_metadata() -> None:
    assert isinstance(PI_REFERENCE_MACHINE, ReferenceMachine)
    assert asdict(PI_REFERENCE_MACHINE) == {
        'name': 'Raspberry Pi 5 Model B Rev 1.0',
        'short_name': 'pi',
        'os_name': 'Ubuntu Server',
        'os_version': '26.04 LTS',
        'cpu_architecture': 'aarch64',
        'memory_bytes': 8589934592,
        'cpu_cores': 4,
    }
    assert type(PI_REFERENCE_MACHINE.memory_bytes) is int
    assert PI_REFERENCE_MACHINE.memory_bytes == 8 * 1024**3
    assert PI_REFERENCE_MACHINE.memory_bytes > 8317272064  # Installed capacity differs from Linux MemTotal.
    assert isinstance(PI_REFERENCE_RUN, ReferenceRun)
    assert PI_REFERENCE_RUN.started_at_unix_seconds == 1792767590.517391
    assert PI_REFERENCE_RUN.start_temperature_c == 41.35
    assert PI_REFERENCE_RUN.end_temperature_c == 66.65
    assert PI_REFERENCE_RUN.warmup_seconds == 1248.0
    assert tuple(value.benchmark for value in PI_REFERENCE_RUN.results) == BENCHMARKS
    assert len({value.benchmark for value in PI_REFERENCE_RUN.results}) == 2
    assert all(isinstance(value, ReferenceBenchmarkResult) for value in PI_REFERENCE_RUN.results)
    assert {value.benchmark: value.score for value in PI_REFERENCE_RUN.results} == REFERENCE_SCORES
    assert REFERENCE_SCORES['single_core'] == 42508112 / 900.000162475
    assert REFERENCE_SCORES['multi_core'] == 163757952 / 900.000523364
    # Historical calibration settings do not silently change runtime defaults.
    assert DEFAULT_WARMUP_SECONDS == BenchmarkResult('single_core').warmup_seconds == 120.0
    assert DEFAULT_MEASUREMENT_SECONDS == BenchmarkResult('single_core').measurement_seconds == 60.0


def test_reference_timestamp_is_aware_utc_and_json_keeps_primitive_epoch_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('TZ', 'Pacific/Honolulu')
    expected = datetime(2026, 10, 23, 14, 59, 50, 517391, tzinfo=timezone.utc)
    assert PI_REFERENCE_RUN.started_at == expected
    assert PI_REFERENCE_RUN.started_at.tzinfo is timezone.utc
    assert PI_REFERENCE_RUN.started_at.timestamp() == PI_REFERENCE_RUN.started_at_unix_seconds
    assert PI_REFERENCE_RUN.started_at.isoformat() == '2026-10-23T14:59:50.517391+00:00'
    payload = asdict(PI_REFERENCE_RUN)
    assert 'started_at' not in payload
    assert type(payload['started_at_unix_seconds']) is float
    serialized = json.loads(json.dumps(payload, allow_nan=False))
    assert serialized == {
        'started_at_unix_seconds': 1792767590.517391,
        'start_temperature_c': 41.35,
        'end_temperature_c': 66.65,
        'warmup_seconds': 1248.0,
        'results': [
            {'benchmark': 'single_core', 'score': REFERENCE_SCORES['single_core']},
            {'benchmark': 'multi_core', 'score': REFERENCE_SCORES['multi_core']},
        ],
    }
    assert json.loads(json.dumps(asdict(PI_REFERENCE_MACHINE), allow_nan=False)) == asdict(PI_REFERENCE_MACHINE)


def test_reference_models_are_frozen_including_nested_results_and_tuple() -> None:
    for value, field, replacement in [
        (PI_REFERENCE_MACHINE, 'name', 'different machine'),
        (PI_REFERENCE_MACHINE, 'memory_bytes', 1),
        (PI_REFERENCE_RUN, 'warmup_seconds', 0),
        (PI_REFERENCE_RUN, 'results', ()),
        (PI_REFERENCE_RUN.results[0], 'score', 0),
        (PI_REFERENCE_RUN.results[1], 'benchmark', 'single_core'),
    ]:
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, replacement)
    assert isinstance(PI_REFERENCE_RUN.results, tuple)
    with pytest.raises(TypeError):
        PI_REFERENCE_RUN.results[0] = ReferenceBenchmarkResult('single_core', 0)  # type: ignore[index]
    copy = asdict(PI_REFERENCE_RUN)
    copy['results'][0]['score'] = 0
    assert PI_REFERENCE_RUN.results[0].score == REFERENCE_SCORES['single_core']
    changed = replace(PI_REFERENCE_RUN, results=(ReferenceBenchmarkResult('single_core', 1),))
    assert changed.results != PI_REFERENCE_RUN.results
    assert PI_REFERENCE_RUN.results[0].score == REFERENCE_SCORES['single_core']


def test_calibration_imports_and_serialization_do_not_load_native_code() -> None:
    # A fresh interpreter checks actual import behavior rather than an already
    # cached module. This also runs on the oldest supported Python in CI.
    program = """
import ctypes
import json
from dataclasses import asdict
load_native = ctypes.CDLL
def forbidden(*args, **kwargs):
    raise AssertionError('calibration import must not load native code')
ctypes.CDLL = forbidden
from benchset import (
    PI_REFERENCE_MACHINE, PI_REFERENCE_RUN, ReferenceMachine,
    ReferenceRun, ReferenceBenchmarkResult, BenchmarkResult, BenchmarkRunner, run, run_all,
)
assert isinstance(PI_REFERENCE_MACHINE, ReferenceMachine)
assert isinstance(PI_REFERENCE_RUN, ReferenceRun)
assert isinstance(PI_REFERENCE_RUN.results[0], ReferenceBenchmarkResult)
assert PI_REFERENCE_RUN.started_at.utcoffset().total_seconds() == 0
assert json.loads(json.dumps(asdict(PI_REFERENCE_RUN)))['warmup_seconds'] == 1248
ctypes.CDLL = load_native
results = [BenchmarkResult('single_core'), run('unknown'),
           BenchmarkRunner().run('multi_core', warmup_seconds=-1)]
results.extend(run_all(measurement_seconds=0).results)
assert len(results) == 4
for result in results:
    assert result.pi_equivalent is None
    assert result.reference_machine is PI_REFERENCE_MACHINE
    assert result.reference_run is PI_REFERENCE_RUN
    assert result.reference_run.started_at.utcoffset().total_seconds() == 0
    serialized = json.loads(json.dumps(asdict(result), allow_nan=False))
    assert serialized['reference_machine'] == asdict(PI_REFERENCE_MACHINE)
    assert serialized['reference_run']['results'][0]['benchmark'] == 'single_core'
    assert serialized['reference_run']['warmup_seconds'] == 1248
print(PI_REFERENCE_MACHINE.short_name)
"""
    result = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == 'pi\n'
    assert not result.stderr


def test_metadata_and_short_measurements_need_no_network_ssh_or_sensor_access() -> None:
    program = """
import builtins
import io
import os
import socket
import subprocess
from pathlib import Path

def forbidden(*args, **kwargs):
    raise AssertionError('runtime calibration must not use network or child processes')

socket.socket = forbidden
socket.create_connection = forbidden
subprocess.Popen = forbidden
subprocess.run = forbidden
subprocess.check_call = forbidden
subprocess.check_output = forbidden
os.system = forbidden

def guarded_open(original):
    def open_without_sensors(path, *args, **kwargs):
        if isinstance(path, (str, bytes, os.PathLike)):
            name = os.fsdecode(path)
            if name.startswith(('/sys/class/thermal', '/sys/class/hwmon', '/dev/vcio')):
                raise AssertionError('runtime calibration must not read temperature sensors')
            if 'benchset-pi-reference-20261023' in name:
                raise AssertionError('runtime calibration must not read the external experiment folder')
        return original(path, *args, **kwargs)
    return open_without_sensors

builtins.open = guarded_open(builtins.open)
io.open = guarded_open(io.open)
Path.open = guarded_open(Path.open)
from benchset import PI_REFERENCE_MACHINE, PI_REFERENCE_RUN, run
assert PI_REFERENCE_MACHINE.short_name == 'pi'
references = {value.benchmark: value.score for value in PI_REFERENCE_RUN.results}
for benchmark in ('single_core', 'multi_core'):
    result = run(benchmark, warmup_seconds=0, measurement_seconds=0.02)
    assert result.reference_machine is PI_REFERENCE_MACHINE
    assert result.reference_run is PI_REFERENCE_RUN
    if result.success:
        assert result.score == result.iterations / result.elapsed_seconds
        assert result.pi_equivalent == result.score / references[benchmark]
    else:
        assert result.status == 'failed', result.reason
        assert result.reason == 'measurement window was too short to complete any work'
        assert result.iterations == result.checksum == 0
        assert result.score is result.pi_equivalent is result.variation_percent is None
        assert not result.unstable
        assert all(sample.iterations == sample.iterations_per_second == 0 for sample in result.samples)
print('self-contained')
"""
    result = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == 'self-contained\n'
    assert not result.stderr


def test_multiplier_is_a_real_optional_field_appended_after_legacy_positional_arguments() -> None:
    """Keep old positional result records, optional scores and archived docs intact when adding timing fields."""
    samples = (Sample(1.0, 1.0, 8, 8.0),)
    legacy = BenchmarkResult('single_core', '1.2.3', 'completed', 'reason', 8.0, 'iterations/s', 1,
                             0.5, 2.5, 1.0, 8, 9, samples, 0.0, True)
    assert [field.name for field in fields(BenchmarkResult)][-8:] == [
        'pi_equivalent', 'reference_machine', 'reference_run',
        'mode', 'max_deviation_percent', 'confidence_percent', 'target_met', 'docs',
    ]
    assert_result_references(legacy)
    assert legacy.pi_equivalent is None
    assert (legacy.version, legacy.status, legacy.reason, legacy.score, legacy.workers,
            legacy.warmup_seconds, legacy.measurement_seconds, legacy.elapsed_seconds,
            legacy.iterations, legacy.checksum, legacy.samples, legacy.variation_percent,
            legacy.unstable) == ('1.2.3', 'completed', 'reason', 8.0, 1, 0.5, 2.5, 1.0, 8, 9, samples, 0.0, True)
    populated = BenchmarkResult('single_core', '1.2.3', 'completed', None, 8.0, 'iterations/s', 1,
                                0.5, 2.5, 1.0, 8, 9, samples, None, False, 0.5)
    assert_result_references(populated)
    assert populated.pi_equivalent == 0.5
    assert asdict(legacy)['pi_equivalent'] is None
    assert json.loads(json.dumps(asdict(populated)))['pi_equivalent'] == 0.5
    archived_docs = {'EN': 'Archived workload', 'RU': 'Архивная нагрузка'}
    archived = BenchmarkResult(
        'single_core', '1.2.3', 'completed', None, 8.0, 'iterations/s', 1,
        0.5, 2.5, 1.0, 8, 9, samples, None, False, 0.5, PI_REFERENCE_MACHINE, PI_REFERENCE_RUN,
    )
    archived.docs.update(archived_docs)
    assert asdict(archived)['docs'] == archived_docs
    assert pickle.loads(pickle.dumps(archived)).docs == archived_docs
    with pytest.raises(FrozenInstanceError):
        populated.pi_equivalent = 1.0  # type: ignore[misc]


def test_documentation_field_preserves_subclass_positional_arguments() -> None:
    """Keep client tags positional while inferring the fixed mode from its original duration argument."""
    @dataclass(frozen=True)
    class TaggedResult(BenchmarkResult):
        tag: str = 'default'

    @dataclass(frozen=True)
    class TaggedProgress(Progress):
        tag: str = 'default'

    result = TaggedResult('multi_core', '1.2.3', 'completed', None, 8.0, 'iterations/s', 1,
                          0.5, 2.5, 1.0, 8, 9, (), None, False, 0.5, PI_REFERENCE_MACHINE, PI_REFERENCE_RUN, 'result')
    progress = TaggedProgress('single_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'progress')
    assert result.tag == 'result'
    assert result.mode == 2.5
    assert progress.tag == 'progress'
    assert result.docs == benchset.BENCHMARKS_DOCS['multi_core']
    assert progress.docs == benchset.BENCHMARKS_DOCS['single_core']


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
@pytest.mark.parametrize('slots', [False, True])
def test_snapshot_schema_allows_records_without_docs(base: type, slots: bool) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    options: Dict[str, Any] = {'slots': True} if slots else {}
    model = make_dataclass('StoredSnapshot', [('source', str, 'origin')], bases=(base,), frozen=True, **options)
    progress_fields = dict(phase='warmup', workers=1, fraction=0., phase_elapsed_seconds=0.,
                           phase_duration_seconds=1., iterations=0) if base is Progress else {}
    snapshot = model(benchmark='multi_core', source='observed', **progress_fields)

    # Schema readers use the builtin dict and require a default for any omitted field.
    schema = model.__dataclass_fields__  # type: ignore[attr-defined]
    assert type(schema) is dict
    assert snapshot.__dataclass_fields__ is schema
    member = schema['docs']
    assert type(member.default) in get_args(member.type)
    assert cast(Any, model).docs is MISSING
    object.__setattr__(snapshot, 'docs', member.default)
    assert 'docs' not in vars(snapshot)
    assert object.__getattribute__(snapshot, 'docs') == benchset.BENCHMARKS_DOCS['multi_core']

    object.__setattr__(snapshot, 'docs', {})
    assert snapshot.docs == {}
    object.__delattr__(snapshot, 'docs')
    with pytest.raises(AttributeError, match='docs'):
        object.__delattr__(snapshot, 'docs')
    assert snapshot.docs == benchset.BENCHMARKS_DOCS['multi_core']


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
def test_snapshot_inherits_catalog_docs_behind_an_unrelated_dataclass(base: type) -> None:
    @dataclass(frozen=True, init=False)
    class Source:
        origin: str = 'worker'

    model = type('ObservedSnapshot', (Source, base), {})
    args = ('single_core', 'warmup', 1, 0., 0., 1., 0) if base is Progress else ('single_core',)
    observed = model(*args)
    assert observed.origin == 'worker'
    assert object.__getattribute__(observed, 'docs') == benchset.BENCHMARKS_DOCS['single_core']


@pytest.mark.parametrize('protocol', range(2, pickle.HIGHEST_PROTOCOL + 1))
@pytest.mark.parametrize('with_slot_state', [False, True])
def test_legacy_instance_state_restores_documentation(
    protocol: int, with_slot_state: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for original in (BenchmarkResult('memory_latency'), Progress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)):
        expected = dict(benchset.BENCHMARKS_DOCS[original.benchmark])
        vars(original).pop('docs', None)
        with monkeypatch.context() as patch:
            if with_slot_state:
                patch.setattr(type(original), '__getstate__', lambda snapshot: (vars(snapshot).copy(), {}), raising=False)
            data = pickle.dumps(original, protocol=protocol)
        assert all(argument != 'docs' for _, argument, _ in pickletools.genops(data))
        restored = pickle.loads(data)
        assert restored.docs == expected
        assert asdict(restored)['docs'] == expected
        restored.docs.clear()
        assert pickle.loads(data).docs == expected


class _SlottedProgress(Progress):
    __slots__ = ('tag',)


def test_legacy_pickle_with_slot_attributes() -> None:
    original = _SlottedProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    object.__setattr__(original, 'tag', 'saved in a slot')
    restored = pickle.loads(pickle.dumps(original))
    assert restored.phase == 'warmup'
    assert restored.tag == 'saved in a slot'
    assert vars(restored) == vars(original)
    assert asdict(restored)['docs'] == benchset.BENCHMARKS_DOCS['multi_core']


class _SnapshotEnvelope:
    def __getattr__(self, name: str) -> str:
        if name == 'display_label':
            return 'consumer snapshot'
        raise AttributeError(name)

    def __getstate__(self) -> List[object]:
        return [vars(self).copy(), 'consumer archive']

    def __setstate__(self, state: object) -> None:
        attributes, archive = cast(List[object], state)
        vars(self).update(cast(Dict[str, object], attributes))
        object.__setattr__(self, 'archive_label', archive)


class _DirectAttributeAccess:
    source: str

    def __getattribute__(self, name: str) -> Any:
        if name == 'source':
            return 'consumer'
        return object.__getattribute__(self, name)


class _DirectResult(_DirectAttributeAccess, BenchmarkResult):
    pass


@dataclass(frozen=True)
class _DirectProgress(_DirectAttributeAccess, Progress):
    pass


@pytest.mark.parametrize('snapshot', [
    _DirectResult('memory_latency'), _DirectProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8),
])
def test_docs_are_fields_when_consumers_read_attributes_directly(
    snapshot: Union[_DirectResult, _DirectProgress],
) -> None:
    expected = benchset.BENCHMARKS_DOCS[snapshot.benchmark]
    assert snapshot.source == 'consumer'
    assert asdict(snapshot)['docs'] == expected
    docs = next(member for member in fields(snapshot) if member.name == 'docs')
    assert not docs.init
    assert getattr(docs, 'kw_only', False) is True
    with io.TextIOWrapper(io.BytesIO(), encoding='ascii', errors='strict') as stream:
        print(snapshot, file=stream)
    assert snapshot.docs == expected
    snapshot.docs['RU'] = 'Частный архив'
    assert asdict(pickle.loads(pickle.dumps(snapshot)))['docs'] == snapshot.docs


def test_docs_do_not_inspect_the_consumers_metaclass() -> None:
    class HostType(type):
        def __getattribute__(cls, name: str) -> object:
            if name in ('__dict__', '__mro__'):
                raise AttributeError(name)
            return super().__getattribute__(name)

    class Result(BenchmarkResult, metaclass=HostType):
        pass

    class Event(Progress, metaclass=HostType):
        pass

    for snapshot in (Result('memory_latency'), Event('multi_core', 'warmup', 1, 0., 0., 1., 0)):
        assert asdict(snapshot)['docs'] == benchset.BENCHMARKS_DOCS[snapshot.benchmark]


def test_docs_bypass_an_opaque_consumer_dictionary_descriptor() -> None:
    class StorageProxy:
        def __getattribute__(self, name: str) -> object:
            if name == '__class__':
                raise LookupError('consumer dictionary proxy is opaque')
            return super().__getattribute__(name)

    class Other:
        pass

    for proxy in (StorageProxy(), vars(Other)['__dict__'], vars(Other)['__weakref__']):
        result_type = type('ResultWithOpaqueStorage', (BenchmarkResult,), {'__dict__': proxy})
        assert asdict(result_type('single_core'))['docs'] == benchset.BENCHMARKS_DOCS['single_core']


def test_public_constructors_reconstruct_serialized_snapshots() -> None:
    events: List[Progress] = []
    result = benchset.run('single_core', warmup_seconds=0, measurement_seconds=0.05, on_progress=events.append)
    assert result.success
    assert events
    event = events[-1]
    event.docs['EN'] = 'Archived progress notes'
    progress_copy = Progress(**json.loads(json.dumps(asdict(event))))
    result.docs['RU'] = 'Archived result notes'
    values = {member.name: getattr(result, member.name) for member in fields(result)}
    result_copy = BenchmarkResult(**values)
    for original, restored in ((event, progress_copy), (result, result_copy)):
        assert asdict(restored) == asdict(original)
        assert restored.docs is not original.docs
        assert signature(type(original)).parameters['docs'].kind == Parameter.KEYWORD_ONLY
        assert get_type_hints(type(original).__init__)['docs'] == Optional[Mapping[str, str]]
        assert replace(restored, benchmark='multi_core').docs == benchset.BENCHMARKS_DOCS['multi_core']


def test_snapshot_signature_follows_subclass_initialization() -> None:
    class ConsumerProgress(Progress):
        pass

    class ConsumerResult(BenchmarkResult):
        pass

    @dataclass(frozen=True)
    class TaggedProgress(Progress):
        tag: str = 'consumer'

    class CustomProgress(Progress):
        def __init__(self, name: str) -> None:
            super().__init__(name, 'warmup', 1, 0., 0., 1., 0)

    class VariadicProgress(Progress):
        def __init__(*args: Any, **kwargs: Any) -> None:
            Progress.__init__(*args, **kwargs)

    class CustomAllocator(Progress):
        def __new__(cls, _token: str) -> 'CustomAllocator':
            return super().__new__(cls)

    class Factory(type):
        def __call__(cls, name: str) -> object:
            return super().__call__(name, 'warmup', 1, 0., 0., 1., 0)

    class FactoryProgress(Progress, metaclass=Factory):
        pass

    assert signature(ConsumerProgress) == signature(Progress)
    assert signature(ConsumerResult) == signature(BenchmarkResult)
    assert 'tag' in signature(TaggedProgress).parameters
    assert signature(TaggedProgress).bind('multi_core', 'warmup', 1, 0., 0., 1., 0, 'saved').arguments['tag'] == 'saved'
    assert tuple(signature(CustomProgress).parameters) == ('name',)
    assert tuple(signature(VariadicProgress).parameters) == ('args', 'kwargs')
    variadic = VariadicProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, docs={'EN': 'Replay notes'})
    assert variadic.docs == {'EN': 'Replay notes'}
    assert tuple(signature(CustomAllocator).parameters) == ('_token',)
    assert tuple(signature(FactoryProgress).parameters) == ('name',)


def test_snapshot_signature_evaluates_inherited_annotations_on_request() -> None:
    if sys.version_info < (3, 10):
        pytest.skip('inspect eval_str requires Python 3.10 or newer')

    class HostProgress(Progress):
        def __init__(self, host: 'Path') -> None:
            super().__init__(str(host), 'warmup', 1, 0., 0., 1., 0)

    class RemoteProgress(HostProgress):
        pass

    assert signature(RemoteProgress, eval_str=True).parameters['host'].annotation is Path


def test_snapshot_replay_supports_deferred_dataclass_annotations() -> None:
    if sys.version_info >= (3, 14):
        from annotationlib import (  # type: ignore[import-not-found]  # noqa: PLC0415
            Format,
        )

        namespace: Dict[str, Any] = {'__name__': __name__, 'dataclass': dataclass, 'Progress': Progress}
        exec('@dataclass(frozen=True)\nclass DeferredProgress(Progress):\n    host: MissingHostType', namespace)
        model = namespace['DeferredProgress']
        annotation = signature(model, annotation_format=Format.STRING).parameters['host'].annotation  # type: ignore[call-arg]
        assert isinstance(annotation, str)
        snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
        state = asdict(snapshot)
        restored = model(**state)
        assert asdict(restored) == state
        assert signature(model, annotation_format=Format.STRING).parameters['host'].annotation == annotation  # type: ignore[call-arg]
    else:
        pytest.skip('Deferred annotation formats require Python 3.14 or newer')


def test_dataclass_snapshot_subclass_can_replay_serialized_docs() -> None:
    @dataclass(frozen=True)
    class RemoteProgress(Progress):
        host: str

    @dataclass(frozen=True)
    class RemoteResult(BenchmarkResult):
        host: str = 'remote'

    snapshots = (
        RemoteProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote'),
        RemoteResult('memory_latency', host='remote memory'),
    )
    for snapshot in snapshots:
        snapshot.docs['RU'] = 'Archived remote notes'
        values = {member.name: getattr(snapshot, member.name) for member in fields(snapshot)}
        replayed = type(snapshot)(**values)
        assert asdict(replayed) == asdict(snapshot)
        assert replayed.docs is not snapshot.docs
        assert asdict(type(snapshot)(**values)) == asdict(snapshot)
        parameters = getfullargspec(type(snapshot)).args
        assert parameters[:2] == ['self', 'benchmark']
        projected = type(snapshot)(**{name: values[name] for name in parameters[1:]})
        assert projected.benchmark == snapshot.benchmark
        assert projected.host == snapshot.host


@pytest.mark.parametrize('primed_parent', [False, True])
@pytest.mark.parametrize('consume', [False, True])
def test_snapshot_replay_keeps_docs_available_to_a_forwarding_initializer(primed_parent: bool, consume: bool) -> None:
    @dataclass(frozen=True)
    class IdentifiedProgress(Progress):
        label: str

    class PublishedProgress(IdentifiedProgress):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            received = kwargs.get('docs')
            if consume and received is not None:
                kwargs.pop('docs')
            super().__init__(*args, **kwargs)
            if consume and received is not None:
                object.__setattr__(self, 'docs', {**received, 'EN': 'Approved by the consumer'})
            vars(self)['received_docs'] = received

    args = ('single_core', 'warmup', 1, 0., 0., 1., 0, 'remote observation')
    if primed_parent:
        parent = IdentifiedProgress(*args)
        IdentifiedProgress(**asdict(parent))
    snapshot = PublishedProgress(*args)
    snapshot.docs['EN'] = 'Saved observation'
    state = asdict(snapshot)
    restored = PublishedProgress(**state)
    assert vars(restored)['received_docs'] is state['docs']
    expected = state if not consume else {**state, 'docs': {**state['docs'], 'EN': 'Approved by the consumer'}}
    assert asdict(restored) == expected
    assert restored.docs is not state['docs']
    assert PublishedProgress(*args).docs == benchset.BENCHMARKS_DOCS['single_core']


@pytest.mark.parametrize('rebind', [False, True])
def test_snapshot_replay_after_a_cooperative_allocator_that_keeps_its_arguments(rebind: bool) -> None:
    @dataclass(frozen=True)
    class IdentifiedProgress(Progress):
        label: str

    class AllocatedProgress(IdentifiedProgress):
        def __new__(cls, *_args: Any, **kwargs: Any) -> 'AllocatedProgress':
            sibling = super().__new__(SiblingProgress)
            assert ismethod(sibling.__init__)  # type: ignore[misc]
            snapshot = super().__new__(cls)
            vars(snapshot)['allocation_label'] = kwargs['label']
            return snapshot

    class SiblingProgress(AllocatedProgress):
        pass

    if rebind:
        type.__setattr__(AllocatedProgress, '__new__', AllocatedProgress.__new__)
    initializer = signature(AllocatedProgress.__init__)
    original = AllocatedProgress(benchmark='single_core', phase='warmup', workers=1, fraction=0.,
                                 phase_elapsed_seconds=0., phase_duration_seconds=1., iterations=0, label='local')
    original.docs['EN'] = 'Stored observation'
    state = asdict(original)
    replayed = AllocatedProgress(**state)
    assert asdict(replayed) == state
    assert replayed.docs is not state['docs']
    assert vars(replayed)['allocation_label'] == vars(original)['allocation_label'] == 'local'
    assert ismethod(replayed.__init__)  # type: ignore[misc]
    assert signature(AllocatedProgress.__init__) == initializer
    uninitialized = AllocatedProgress.__new__(AllocatedProgress, label='allocated without initialization')
    assert ismethod(uninitialized.__init__)  # type: ignore[misc]


@pytest.mark.parametrize('direct_lookup', [False, True])
def test_snapshot_replay_preserves_bound_initializer(direct_lookup: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    bases = (_DirectAttributeAccess, Progress) if direct_lookup else (Progress,)
    model = make_dataclass('ReplayProgress', [('host', str)], bases=bases, frozen=True,
                           namespace={'__module__': __name__})
    monkeypatch.setattr(sys.modules[__name__], 'ReplayProgress', model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    original = snapshot.__init__
    replayed = model(**asdict(snapshot))

    for item in (snapshot, replayed):
        bound = item.__init__
        assert ismethod(bound)
        assert bound.__func__ is original.__func__
        assert signature(bound) == signature(original)
        assert getfullargspec(bound) == getfullargspec(original)
        assert get_type_hints(bound) == get_type_hints(original)
        restored = pickle.loads(pickle.dumps(bound))
        assert restored.__func__ is original.__func__
        assert asdict(restored.__self__) == asdict(item)

    shadow = object()
    object.__setattr__(snapshot, '__init__', shadow)
    assert snapshot.__init__ is shadow
    assert asdict(model(**asdict(snapshot))) == asdict(snapshot)

    child = type('ChildProgress', (model,), {})
    descendant = child('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    parent_initializer = super(child, descendant).__init__  # type: ignore[arg-type]
    assert ismethod(parent_initializer)
    assert parent_initializer.__func__ is original.__func__


@pytest.mark.parametrize('snapshot', [
    BenchmarkResult('single_core'), Progress('multi_core', 'warmup', 1, 0., 0., 1., 0),
])
def test_unbound_snapshot_initializer_accepts_named_receiver(snapshot: Union[BenchmarkResult, Progress]) -> None:
    model = type(snapshot)
    target = cast(Union[BenchmarkResult, Progress], object.__new__(model))
    initializer = cast(Callable[..., None], model.__init__)
    values = {member.name: getattr(snapshot, member.name) for member in fields(snapshot)}
    arguments = getcallargs(initializer, target, **values)
    assert arguments['self'] is target
    initializer(**arguments)
    assert asdict(target) == asdict(snapshot)
    assert target.docs is not snapshot.docs


@pytest.mark.parametrize('descriptor', [False, True])
def test_snapshot_replay_follows_updated_inherited_initializer(descriptor: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass(frozen=True)
    class TaggedProgress(Progress):
        host: str

    class RemoteProgress(TaggedProgress):
        pass

    arguments = ('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    snapshot = RemoteProgress(*arguments)
    values = asdict(snapshot)
    started, proceed = Event(), Event()
    needs_adapter = models._needs_docs_adapter

    def pause_first_replay(initializer: object) -> bool:
        if not started.is_set():
            started.set()
            assert proceed.wait(5)
        return needs_adapter(initializer)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as workers:
        patch.setattr(models, '_needs_docs_adapter', pause_first_replay)
        delayed = workers.submit(RemoteProgress, **values)
        try:
            assert started.wait(5)
            assert asdict(RemoteProgress(**values)) == values
        finally:
            proceed.set()
        assert asdict(delayed.result(timeout=5)) == values

    original = TaggedProgress.__init__
    calls = []

    @wraps(original)
    def traced(self: TaggedProgress, *args: Any, docs: Optional[Mapping[str, str]] = None, **kwargs: Any) -> None:
        calls.append(docs)
        original(self, *args, **kwargs)
        if docs is not None:
            object.__setattr__(self, 'docs', {**docs, 'EN': 'Updated by the initializer'})

    class InstrumentedInitializer:
        def __get__(self, item: Optional[TaggedProgress], _owner: type) -> Callable[..., None]:
            return traced if item is None else MethodType(traced, item)

    initializer = InstrumentedInitializer() if descriptor else traced
    monkeypatch.setattr(TaggedProgress, '__init__', initializer)
    assert RemoteProgress.__init__ is traced
    RemoteProgress(*arguments)
    assert RemoteProgress(**values).docs == {**values['docs'], 'EN': 'Updated by the initializer'}
    assert calls == [None, values['docs']]


def test_snapshot_replay_keeps_decorated_initializers() -> None:
    @dataclass(frozen=True)
    class DecoratedProgress(Progress):
        host: str

    initialize = DecoratedProgress.__init__
    calls = []

    class Trace:
        def __call__(self, *args: Any, **kwargs: Any) -> None:
            calls.append('recorded')
            initialize(*args, **kwargs)

    trace = wraps(initialize)(Trace())

    @wraps(trace)
    def traced(*args: Any, **kwargs: Any) -> None:
        trace(*args, **kwargs)

    DecoratedProgress.__init__ = traced  # type: ignore[method-assign]
    snapshot = DecoratedProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    assert asdict(DecoratedProgress(**asdict(snapshot))) == asdict(snapshot)
    assert calls == ['recorded', 'recorded']


def test_snapshot_replay_keeps_initializer_return_validation() -> None:
    @dataclass(frozen=True)
    class ValidatedProgress(Progress):
        host: str

    initialize = ValidatedProgress.__init__

    @wraps(initialize)
    def validated(self: ValidatedProgress, *args: Any, **kwargs: Any) -> Optional[bool]:
        initialize(self, *args, **kwargs)
        return False if self.host == 'invalid' else None

    ValidatedProgress.__init__ = validated  # type: ignore[assignment, method-assign]
    snapshot = ValidatedProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    valid = asdict(snapshot)
    assert asdict(ValidatedProgress(**valid)) == valid
    with pytest.raises(TypeError, match=r'__init__\(\) should return None'):
        ValidatedProgress(**{**valid, 'host': 'invalid'})


def test_snapshot_replay_accepts_partialmethod_initializers() -> None:
    @dataclass(frozen=True)
    class TaggedProgress(Progress):
        host: str

    class RemoteProgress(TaggedProgress):
        __init__ = partialmethod(TaggedProgress.__init__, host='remote')  # type: ignore[assignment]

    snapshot = RemoteProgress('multi_core', 'warmup', 1, 0., 0., 1., 0)
    values = asdict(snapshot)
    values['docs']['EN'] = 'Archived notes'
    expected = signature(snapshot.__init__)
    replayed = RemoteProgress(**values)
    assert asdict(replayed) == values
    assert signature(replayed.__init__) == expected
    assert RemoteProgress('multi_core', 'warmup', 1, 0., 0., 1., 0).host == 'remote'


def test_inherited_snapshot_adapters_can_be_archived_without_the_local_class(monkeypatch: pytest.MonkeyPatch) -> None:
    class ArchiveReader:
        def __setstate__(self, state: Dict[str, object]) -> None:
            vars(self).update(state)

    @dataclass(frozen=True)
    class TaggedProgress(Progress):
        ticket: int

        def __getstate__(self) -> Dict[str, object]:
            return vars(self).copy()

    class LocalProgress(TaggedProgress, ArchiveReader):
        pass

    original = LocalProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 42)
    original.docs['EN'] = 'Local observation'
    state = asdict(original)
    assert asdict(LocalProgress(**state)) == state
    for name in ('__init__', '__setstate__'):
        restored = pickle.loads(pickle.dumps(vars(LocalProgress)[name]))
        monkeypatch.setattr(LocalProgress, name, restored)
    assert asdict(LocalProgress(**state)) == state
    blank = object.__new__(LocalProgress)
    blank.__setstate__(state)
    assert asdict(blank) == state


def test_local_snapshot_can_be_serialized_by_dill() -> None:
    dill = pytest.importorskip('dill')
    if sys.version_info >= (3, 15):
        try:
            dill.dumps(lambda: None)
        except AttributeError as error:
            if error.name != 'co_lnotab' or not isinstance(error.obj, CodeType):
                raise
            pytest.skip('Installed dill still requires code.co_lnotab')

    @dataclass(frozen=True)
    class LocalProgress(Progress):
        ticket: int

        def __getstate__(self) -> Dict[str, object]:
            return vars(self).copy()

        def __setstate__(self, state: Dict[str, object]) -> None:
            vars(self).update(state)

    original = LocalProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 42)
    replayed = LocalProgress(**asdict(original))
    assert asdict(dill.loads(dill.dumps(replayed))) == asdict(original)


@pytest.mark.parametrize('allocation_keyword', ['source_hint', 'docs'])
@pytest.mark.parametrize(('slots', 'direct_lookup'), [(False, False), (True, False), (True, True)])
def test_snapshot_pickle_newargs_preserves_bound_initializer(
    allocation_keyword: str, slots: bool, direct_lookup: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def new_arguments(snapshot: Progress) -> Tuple[Tuple[()], Dict[str, object]]:
        return (), {allocation_keyword: {'EN': snapshot.benchmark}}

    name = 'AllocatedProgress'
    bases = (_DirectAttributeAccess, Progress) if direct_lookup else (Progress,)
    options: Dict[str, Any] = {'slots': True} if slots else {}
    model = make_dataclass(name, [('source_name', str)], bases=bases, frozen=True,
                           namespace={'__module__': __name__, '__getnewargs_ex__': new_arguments}, **options)
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    original.docs['EN'] = 'Saved description'
    expected_args = getfullargspec(original.__init__)
    for protocol in range(2, pickle.HIGHEST_PROTOCOL + 1):
        archive = pickle.dumps(original, protocol=protocol)
        if protocol >= 4:
            assert any(op.name == 'NEWOBJ_EX' for op, _, _ in pickletools.genops(archive))
        restored = pickle.loads(archive)
        bound = restored.__init__
        assert ismethod(bound)
        assert getfullargspec(bound) == expected_args
        assert asdict(restored) == asdict(original)
        round_tripped_method = pickle.loads(pickle.dumps(bound, protocol=protocol))
        assert asdict(round_tripped_method.__self__) == asdict(original)


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
def test_archive_preparation_preserves_a_dict_for_class_field_consumers(base: type, monkeypatch: pytest.MonkeyPatch) -> None:
    def restore(snapshot: object, state: Dict[str, object]) -> None:
        vars(snapshot).update(state)

    parent = make_dataclass('SchemaProvider', [], bases=(base,), frozen=True)
    name = 'ObservedSnapshot'
    model = type(name, (parent,), {'__module__': __name__, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('single_core', 'warmup', 1, 0., 0., 1., 0) if base is Progress else model('single_core')
    original.docs['EN'] = 'Stored observation'
    assert asdict(pickle.loads(pickle.dumps(original))) == asdict(original)

    # Some decorators inspect the namespace directly and patch entries in place.
    declared = vars(parent)['__dataclass_fields__']
    public = parent.__dataclass_fields__  # type: ignore[attr-defined]
    assert type(public) is dict
    assert list(declared.items()) == [(member.name, member) for member in fields(parent)]
    replacement = copy(declared['docs'])
    declared['docs'] = replacement
    assert next(member for member in fields(model) if member.name == 'docs') is replacement
    public['docs'] = copy(replacement)
    assert declared['docs'] is public['docs']


def test_public_snapshots_do_not_prepare_subclass_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(_model: type) -> None:
        pytest.fail('Base snapshots already have their final dataclass schema')

    monkeypatch.setattr(models, '_declared_schema', unexpected)
    result = BenchmarkResult('memory_latency')
    progress = Progress('multi_core', 'warmup', 1, 0., 0., 1., 0)
    for snapshot in (result, progress):
        assert snapshot.docs == benchset.BENCHMARKS_DOCS[snapshot.benchmark]


def test_reading_snapshot_attributes_preserves_str_subclass_lookup() -> None:
    class FieldName(str):
        __slots__ = ()
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            if str.__eq__(self, other) is not True:
                raise LookupError('attribute lookup compared an unrelated field')
            return True

    result = BenchmarkResult('single_core')
    event = Progress('multi_core', 'warmup', 1, 0., 0., 1., 0)
    assert getattr(result, FieldName('success')) is False
    assert getattr(event, FieldName('phase')) == 'warmup'
    with pytest.raises(TypeError, match='attribute name must be string'):
        result.__getattribute__(cast(str, object()))


def test_snapshot_allocation_preserves_consumer_mixin_arguments() -> None:
    class Allocation:
        origin: str

        def __new__(cls, /, *args: object, **kwargs: object) -> 'Allocation':
            snapshot = super().__new__(cls)
            object.__setattr__(snapshot, 'origin', args[0])
            object.__setattr__(snapshot, 'initial_source', kwargs['cls'])
            return snapshot

    class ConsumerResult(BenchmarkResult, Allocation):
        def __init__(self, benchmark: str, cls: str) -> None:
            super().__init__(benchmark)
            object.__setattr__(self, 'source', cls)

    result = ConsumerResult('multi_core', cls='consumer')
    assert result.origin == 'multi_core'
    assert vars(result)['initial_source'] == vars(result)['source'] == 'consumer'


def test_reloading_models_preserves_docs_for_preexisting_result_types() -> None:
    """Existing keys and subclasses must keep their original semantics across a model reload.

    Reload in a subprocess to avoid replacing the test suite's classes. Use
    otherwise identical fixed and automatic keys, then subclass the original
    public type after the reload to exercise post-init and catalog lookup.
    """
    program = '''
from dataclasses import asdict, dataclass, fields, replace
from importlib import reload
import sys
import benchset
from benchset import models

result = benchset.BenchmarkResult('single_core')
progress = benchset.Progress('multi_core', 'warmup', 1, 0., 0., 1., 0)
automatic = benchset.BenchmarkResult('single_core', mode='auto', confidence_percent=97)
saved = {result: 'fixed', automatic: 'auto'}
hashes = hash(result), hash(automatic)
reload(models)
assert result != automatic
assert hashes == (hash(result), hash(automatic))
assert (saved[result], saved[automatic]) == ('fixed', 'auto')
cloned = replace(automatic, reason='saved')
assert (cloned.mode, cloned.confidence_percent) == ('auto', 97)

@dataclass(frozen=True)
class Client(benchset.BenchmarkResult):
    tag: str = 'saved'

    def __post_init__(self):
        object.__setattr__(self, 'mode', self.tag)

client = Client(**vars(result))
assert client.mode == 'saved'
assert replace(client, tag='new').mode == 'new'

class View(benchset.BenchmarkResult):
    @property
    def mode(self):
        return self.benchmark

assert View(**asdict(result)).mode == result.benchmark
if sys.version_info >= (3, 10):
    @dataclass(frozen=True, slots=True)
    class Tagged(benchset.BenchmarkResult):
        tag: str = 'consumer'

    tagged = Tagged('memory_latency')
    assert [member.name for member in fields(tagged)][-2:] == ['tag', 'docs']
    assert asdict(tagged)['docs'] == benchset.BENCHMARKS_DOCS['memory_latency']

failed = benchset.run('multi_core', measurement_seconds=0)
assert failed.status == 'failed'
for snapshot in (result, progress, failed):
    assert asdict(snapshot)['docs'] == benchset.BENCHMARKS_DOCS[snapshot.benchmark]
'''
    result = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('is_result', [False, True])
@pytest.mark.parametrize('decoded_default', [False, True])
def test_concurrent_first_reads_share_one_snapshot_docs_dict(
    is_result: bool, decoded_default: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot: Union[BenchmarkResult, Progress] = (
        BenchmarkResult('memory_latency') if is_result else Progress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    )
    if decoded_default:
        # Some decoders populate the instance dictionary without calling setters.
        vars(snapshot)['docs'] = None
    else:
        del vars(snapshot)['docs']
    ready = Barrier(2)
    original = models._docs_for_name

    def lookup(benchmark: str) -> Dict[str, str]:
        docs = original(benchmark)
        ready.wait(timeout=5)
        return docs

    monkeypatch.setattr(models, '_docs_for_name', lookup)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(lambda: snapshot.docs)
        second = workers.submit(lambda: snapshot.docs)
        docs = first.result(timeout=5)
        assert docs is second.result(timeout=5) is snapshot.docs
    assert docs == benchset.BENCHMARKS_DOCS[snapshot.benchmark]
    docs['RU'] = 'Изменено читателем'
    assert second.result()['RU'] == 'Изменено читателем'


def test_inferred_docs_cache_discards_released_snapshots() -> None:
    snapshot = BenchmarkResult('memory_latency')
    del vars(snapshot)['docs']
    docs = snapshot.docs
    identity = id(snapshot)
    reference = weakref.ref(snapshot)
    assert models._INFERRED_DOCS[identity].owner() is snapshot

    del snapshot
    gc.collect()

    assert reference() is None
    assert identity not in models._INFERRED_DOCS
    assert docs == benchset.BENCHMARKS_DOCS['memory_latency']


@dataclass(frozen=True)
class _TaggedResult(BenchmarkResult, _SnapshotEnvelope):
    tag: str = 'result'


@dataclass(frozen=True)
class _TaggedProgress(Progress, _SnapshotEnvelope):
    tag: str = 'event'

    def __getattr__(self, name: str) -> str:
        if name == 'source':
            return 'host'
        return _SnapshotEnvelope.__getattr__(self, name)

    __setstate__ = _SnapshotEnvelope.__setstate__


@pytest.mark.parametrize('snapshot', [
    _TaggedResult('memory_latency', tag='saved result'),
    _TaggedProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, tag='saved event'),
])
def test_docs_and_consumer_snapshot_hooks_cooperate(snapshot: Union[_TaggedResult, _TaggedProgress]) -> None:
    vars(snapshot).pop('docs', None)
    data = pickle.dumps(snapshot)
    assert snapshot.display_label == 'consumer snapshot'
    restored = pickle.loads(data)
    assert restored.tag == snapshot.tag
    assert restored.display_label == snapshot.display_label
    assert restored.archive_label == 'consumer archive'
    assert asdict(restored) == asdict(snapshot)
    assert restored.docs == benchset.BENCHMARKS_DOCS[snapshot.benchmark]


if sys.version_info >= (3, 10):
    @dataclass(frozen=True, slots=True)
    class _SlottedTaggedResult(_DirectAttributeAccess, _TaggedResult):
        host: str = 'reference host'

    @dataclass(frozen=True, slots=True)
    class _SlottedTaggedProgress(_TaggedProgress):
        host: str = 'progress host'

    @dataclass(frozen=True)
    class _DescribedProgress(_SlottedTaggedProgress):
        description: str = 'default description'
        source: str = 'default source'

    @dataclass(frozen=True, slots=True)
    class _ForeignSlottedState:
        label: str = 'default label'

    @dataclass(frozen=True)
    class _MixedSlottedProgress(_ForeignSlottedState, Progress):
        source: str = 'default source'

    @dataclass(frozen=True, slots=True)
    class _CustomDocsProgress(Progress):
        docs: Dict[str, str] = dataclass_field(default_factory=dict)
        tag: str = 'custom event'
elif TYPE_CHECKING:
    # The tests using these classes skip before accessing them on older interpreters.
    _SlottedTaggedResult: Any
    _SlottedTaggedProgress: Any
    _DescribedProgress: Any
    _ForeignSlottedState: Any
    _MixedSlottedProgress: Any
    _CustomDocsProgress: Any


@pytest.mark.parametrize('protocol', range(pickle.HIGHEST_PROTOCOL + 1))
@pytest.mark.parametrize('state_type', ['list', 'tuple'])
def test_legacy_frozen_slotted_dataclass_pickles_preserve_subclass_fields(
    protocol: int, state_type: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    for original in (
        _SlottedTaggedResult('memory_latency'),
        _SlottedTaggedProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8),
        _DescribedProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, host='saved host',
                           description='saved description'),
    ):
        expected = asdict(original)
        with monkeypatch.context() as patch:
            # The standard loader also accepts a tuple from a consumer's __getstate__.
            state = [getattr(original, member.name) for member in fields(original) if member.name != 'docs']
            archived = tuple(state) if state_type == 'tuple' else state
            patch.setattr(type(original), '__getstate__', lambda _snapshot, archived=archived: archived)
            patch.setattr(type(original), '__reduce_ex__', object.__reduce_ex__)
            legacy = pickle.dumps(original, protocol=protocol)
        assert asdict(pickle.loads(legacy)) == expected

        original.docs['EN'] = 'Archived documentation'
        current = pickle.loads(pickle.dumps(original, protocol=protocol))
        assert asdict(current) == asdict(original)


class _TypedSnapshotState(tuple):
    __slots__ = ()

    def __len__(self) -> int:
        raise AssertionError('the pickle loader must use iteration')


@pytest.mark.parametrize(('archive', 'adjustment'), [
    (_TypedSnapshotState, 'none'), (list, 'shorten'), (iter, 'shorten'), (list, 'trailer'),
])
def test_legacy_positional_snapshot_loads_typed_and_partial_states(
    archive: Callable[..., object], adjustment: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    original = _DescribedProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, description='archived')
    state = [getattr(original, member.name) for member in fields(original) if member.name != 'docs']
    if adjustment == 'shorten':
        state.pop()
    elif adjustment == 'trailer':
        state.append('old application trailer')
    with monkeypatch.context() as patch:
        patch.setattr(_DescribedProgress, '__getstate__', lambda _snapshot: archive(state))
        patch.setattr(_DescribedProgress, '__reduce_ex__', object.__reduce_ex__)
        dumped = pickle.dumps(original)
    restored = pickle.loads(dumped)
    assert restored.description == 'archived'
    assert asdict(restored) == asdict(original)


class _StreamingSnapshotState:
    def __init__(self, snapshot: Progress, names: List[str], values: List[object]) -> None:
        self.snapshot = snapshot
        self.names = names
        self.values = values

    def __iter__(self) -> Iterator[object]:
        for index, value in enumerate(self.values):
            if index:
                assert getattr(self.snapshot, self.names[index - 1]) == self.values[index - 1]
            yield value


@pytest.mark.parametrize('inherited_slots', [False, True])
def test_legacy_slotted_archive_writes_fields_before_reading_more_state(
    inherited_slots: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    args = ('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    original = (_DescribedProgress(*args, host='old host', description='saved description', source='saved source')
                if inherited_slots else _SlottedTaggedProgress(*args, host='old host'))
    names = [member.name for member in fields(original) if member.name != 'docs']
    archived = [getattr(original, name) for name in names]
    with monkeypatch.context() as patch:
        patch.setattr(type(original), '__getstate__', lambda event: _StreamingSnapshotState(event, names, archived))
        patch.setattr(type(original), '__reduce_ex__', object.__reduce_ex__)
        stored = pickle.dumps(original)
    assert asdict(pickle.loads(stored)) == asdict(original)


def test_cold_positional_archive_reaches_the_delegated_parent_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    class ConsumerValidation:
        tag: str
        source: str

        def __setstate__(self, state: object) -> None:
            super().__setstate__(state)  # type: ignore[misc]
            assert self.tag == 'saved tag'
            assert self.source == 'saved source'

    name = 'ValidatedProgress'
    namespace = {'__module__': __name__}
    members = [(field.name, field.type) for field in fields(Progress) if field.init]
    previous = make_dataclass(name, [*members, ('tag', str), ('source', str)],
                              namespace=namespace, frozen=True, slots=True)
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], name, previous, raising=False)
        archived = pickle.dumps(previous('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'saved tag', 'saved source'))
    tagged = make_dataclass('TaggedProgress', [('tag', str, 'default tag')], bases=(Progress,),
                            frozen=True, slots=True)
    event = make_dataclass(name, [('source', str, 'default source')], bases=(ConsumerValidation, tagged),
                           namespace=namespace, frozen=True)
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    snapshot = pickle.loads(archived)
    assert snapshot.tag == 'saved tag'
    assert snapshot.source == 'saved source'
    assert snapshot.docs == benchset.BENCHMARKS_DOCS['multi_core']


def test_stock_getstate_preserves_custom_setters_historical_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    names = [member.name for member in fields(Progress) if member.init] + ['tag']

    def restore(snapshot: Progress, values: List[object]) -> None:
        assert len(values) == len(names)
        for name, value in zip(names, values):
            object.__setattr__(snapshot, name, value)

    name = 'FixedPayloadProgress'
    event = make_dataclass(name, [('tag', str)], bases=(Progress,), frozen=True, slots=True,
                           namespace={'__module__': __name__, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'saved tag')
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(snapshot, protocol=protocol))
        assert restored.tag == 'saved tag'
        assert asdict(restored) == asdict(snapshot)


@pytest.mark.parametrize(('container', 'schema_source'), [(list, 'instance'), (tuple, 'class'), (iter, 'base')])
def test_custom_positional_archive_can_use_the_public_field_order(
    container: Callable[..., object], schema_source: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    original = _DescribedProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8,
                                  description='saved description', source='saved source')
    original.docs['EN'] = 'Custom archived notes'

    def save(event: _DescribedProgress) -> object:
        if schema_source == 'base':
            base = [getattr(event, member.name) for member in fields(Progress)]
            return container([*base, event.tag, event.host, event.description, event.source])
        source = type(event) if schema_source == 'class' else event
        return container([getattr(event, member.name) for member in fields(source)])

    monkeypatch.setattr(_DescribedProgress, '__getstate__', save)
    assert asdict(pickle.loads(pickle.dumps(original))) == asdict(original)


@pytest.mark.parametrize('slots', [False, True])
@pytest.mark.parametrize('right_mixin', [False, True])
def test_custom_reducer_keeps_its_own_reconstruction_state(slots: bool, right_mixin: bool) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    options: Dict[str, Any] = {'slots': True} if slots else {}

    @dataclass(frozen=True, **options)
    class Export(Progress):
        source: str

        def __reduce__(self) -> Tuple[type, Tuple[()], Dict[str, str]]:
            return SimpleNamespace, (), {'source': self.source}

    class RightReducer:
        source: str

        def __reduce_ex__(self, _protocol: SupportsIndex) -> Tuple[type, Tuple[()], Dict[str, str]]:
            return SimpleNamespace, (), {'source': self.source}

    event = (make_dataclass('RightReducerEvent', [('source', str)], bases=(Progress, RightReducer), frozen=True, **options)
             if right_mixin else Export)
    original = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'Consumer notes')
    restored = pickle.loads(pickle.dumps(original))
    assert vars(restored) == {'source': 'Consumer notes'}


def test_cooperative_reducer_can_edit_its_historical_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    @dataclass(frozen=True, slots=True)
    class RedactedProgress(Progress):
        source: str

        def __reduce_ex__(self, protocol: SupportsIndex, /) -> Any:
            reduction = super(RedactedProgress, self).__reduce_ex__(protocol)
            assert isinstance(reduction[2], list)
            reduction[2][-1] = 'redacted'
            return reduction

    name = 'RedactedProgress'
    RedactedProgress.__qualname__ = name
    monkeypatch.setattr(sys.modules[__name__], name, RedactedProgress, raising=False)
    original = RedactedProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'private')
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(original, protocol=protocol))
        assert restored.source == 'redacted'
        assert restored.docs == original.docs


@pytest.mark.parametrize('slots', [False, True])
def test_custom_snapshot_getstate_may_omit_the_entire_payload(slots: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def read(_snapshot: Progress, _state: object) -> None:
        pytest.fail('pickle must skip the empty state')

    name = 'SnapshotWithoutPayload'
    options: Dict[str, Any] = {'slots': True} if slots else {}
    event = make_dataclass(name, [], bases=(Progress,), frozen=True, namespace={'__module__': __name__}, **options)
    monkeypatch.setattr(event, '__getstate__', lambda _: None, raising=False)
    if not slots:
        monkeypatch.setattr(event, '__setstate__', read, raising=False)
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    original = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    restored = pickle.loads(pickle.dumps(original))
    assert type(restored) is event
    assert not hasattr(restored, 'benchmark')
    assert isinstance(restored, Progress)
    assert restored.docs == {}


class _RestrictedFrame:
    @property
    def f_code(self) -> object:
        raise PermissionError('Frame metadata is restricted')


@pytest.mark.parametrize(('foreign', 'direct_lookup', 'frame_access'), [
    (False, False, 'full'), (True, False, 'full'), (True, True, 'full'),
    (True, False, 'no-lookup'), (True, False, 'no-metadata'),
])
def test_cooperative_pickle_hooks_keep_the_pre_catalog_positional_schema(
    foreign: bool, direct_lookup: bool, frame_access: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    args = ('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    peer = _SlottedTaggedProgress(*args)

    if frame_access == 'no-lookup':
        def blocked(_depth: int) -> None:
            raise PermissionError('Frame inspection is disabled')

        monkeypatch.setattr(models, 'sys', SimpleNamespace(_getframe=blocked))
    elif frame_access == 'no-metadata':
        monkeypatch.setattr(models, '_archive_frame', lambda _: _RestrictedFrame())

    class DirectLookup:
        def __getattribute__(self, name: str) -> object:
            return object.__getattribute__(self, name)

    class ConsumerArchive:
        tag: str
        source: str

        def __getstate__(self) -> List[object]:
            *state, source = cast(List[object], cast(Any, super()).__getstate__())
            assert isinstance(source, str)
            assert asdict(peer)['docs'] == benchset.BENCHMARKS_DOCS['multi_core']
            assert 'docs' in {member.name for member in fields(type(peer))}
            return [*state, source.strip()]

        def __setstate__(self, state: object) -> None:
            super().__setstate__(state)  # type: ignore[misc]
            assert self.tag == 'saved tag'
            assert self.source == 'saved source'

    name = 'CooperativeArchiveEvent'
    namespace = {'__module__': __name__}
    members = [(member.name, member.type) for member in fields(Progress) if member.init]
    previous = make_dataclass(name, [*members, ('tag', str), ('source', str)],
                              namespace=namespace, frozen=True, slots=True)
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], name, previous, raising=False)
        archived = pickle.dumps(previous(*args, 'saved tag', 'saved source'))

    parent = make_dataclass('ArchiveTag', [('tag', str, 'default tag')], bases=() if foreign else (Progress,),
                            frozen=True, slots=True)
    bases = (ConsumerArchive, parent, Progress) if foreign else (ConsumerArchive, parent)
    if direct_lookup:
        bases = (DirectLookup, *bases)
    event = make_dataclass(name, [('source', str, 'default source')], bases=bases, namespace=namespace, frozen=True)
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    restored = pickle.loads(archived)
    assert restored.tag == 'saved tag'
    assert restored.source == 'saved source'
    assert asdict(restored)['docs'] == benchset.BENCHMARKS_DOCS['multi_core']
    original = event(*args, 'saved tag', '  saved source  ')
    assert asdict(pickle.loads(pickle.dumps(original))) == asdict(restored)


def test_cooperative_foreign_archive_keeps_an_explicit_consumer_docs_field(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    class ConsumerArchive:
        def __getstate__(self) -> object:
            return cast(Any, super()).__getstate__()

        def __setstate__(self, state: object) -> None:
            super().__setstate__(state)  # type: ignore[misc]

    name = 'ConsumerArchiveField'
    event = make_dataclass(
        name, [('docs', Dict[str, str], dataclass_field(default_factory=dict))],
        bases=(ConsumerArchive, _ForeignSlottedState, Progress), namespace={'__module__': __name__}, frozen=True,
    )
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, docs={'EN': 'Consumer notes'})
    assert asdict(pickle.loads(pickle.dumps(snapshot))) == asdict(snapshot)


def test_reflective_custom_setter_sees_the_stock_getters_historical_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def restore(snapshot: Progress, state: List[object]) -> None:
        for member, value in zip(fields(snapshot), state):
            object.__setattr__(snapshot, member.name, value)

    parent = make_dataclass('ReflectiveTag', [('tag', str)], bases=(Progress,), frozen=True, slots=True,
                            namespace={'__setstate__': restore})
    name = 'ReflectiveStateEvent'
    event = make_dataclass(name, [('source', str)], bases=(parent,), namespace={'__module__': __name__}, frozen=True)
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'saved tag', 'saved source')
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert asdict(pickle.loads(pickle.dumps(snapshot, protocol=protocol))) == asdict(snapshot)


@pytest.mark.parametrize('slots', [False, True])
@pytest.mark.parametrize('dispatch', [False, True])
def test_reflective_archive_setter_can_be_a_descriptor(slots: bool, dispatch: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def save(snapshot: Progress) -> List[object]:
        return [getattr(snapshot, member.name) for member in fields(snapshot)]

    def restore(snapshot: Progress, state: List[object], version: int = 1) -> None:
        assert version == 1
        for member, value in zip(fields(snapshot), state):
            object.__setattr__(snapshot, member.name, value)

    def unsupported(_snapshot: Progress, _state: object) -> None:
        raise TypeError('Expected a list state')

    setter: object
    if dispatch:
        method = singledispatchmethod(unsupported)
        method.register(list, restore)
        setter = method
    else:
        setter = partialmethod(restore, version=1)

    name = 'DescriptorStateEvent'
    namespace: Dict[str, object] = {'__module__': __name__, '__setstate__': setter}
    if not slots:
        namespace['__getstate__'] = save
    base = _SlottedTaggedProgress if slots else _TaggedProgress
    event = make_dataclass(name, [('source', str, 'default')], bases=(base,), frozen=True, namespace=namespace)
    kwargs = {'host': 'saved host'} if slots else {}
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, source='saved source', **kwargs)
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    if dispatch:
        assert callable(event.__setstate__.register)  # type: ignore[attr-defined]
        named_setter = snapshot.__setstate__.register

        @named_setter(dict)
        def restore_mapping(item: Progress, state: Dict[str, object]) -> None:
            for member in fields(item):
                object.__setattr__(item, member.name, state[member.name])

        with monkeypatch.context() as patch:
            patch.setattr(event, '__getstate__', asdict)
            assert asdict(pickle.loads(pickle.dumps(snapshot))) == asdict(snapshot)
    else:
        manual: Any = object.__new__(event)
        manual.__setstate__(version=1, state=snapshot.__reduce_ex__(pickle.HIGHEST_PROTOCOL)[2])
        assert asdict(manual) == asdict(snapshot)
    assert asdict(pickle.loads(pickle.dumps(snapshot))) == asdict(snapshot)


@pytest.mark.parametrize('bound', [False, True])
def test_cached_archive_reader_keeps_its_wrapped_callback(bound: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    def read(snapshot: Progress, archive: Dict[str, object]) -> None:
        assert set(archive) - {'__setstate__'} == {member.name for member in fields(snapshot)}
        vars(snapshot).update(archive)

    def get_reader(snapshot: Progress) -> Callable[[Dict[str, object]], None]:
        if bound:
            return MethodType(read, snapshot)
        return lambda archive: read(snapshot, archive)

    def save(snapshot: Progress) -> Dict[str, object]:
        return {**vars(snapshot), **asdict(snapshot)} if bound else asdict(snapshot)

    name = 'CachedCheckpointProgress'
    model = make_dataclass(name, [('channel', str)], bases=(Progress,), frozen=True, namespace={
        '__module__': __name__, '__getstate__': save, '__setstate__': cached_property(get_reader), 'read': read,
    })
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    previous_state = {key: value for key, value in asdict(snapshot).items() if key != 'docs'}
    restored: Any = object.__new__(model)
    reader = restored.__setstate__
    assert restored.__setstate__ is reader
    restored.__setstate__(previous_state)
    assert asdict(restored) == asdict(snapshot)
    snapshot.docs['EN'] = 'New archived observation'
    if bound:
        assert snapshot.__setstate__ is snapshot.__setstate__
    for current in (pickle.loads(pickle.dumps(snapshot)), deepcopy(snapshot)):
        assert asdict(current) == asdict(snapshot)
        current.__setstate__({**previous_state, 'channel': 'historical'})
        assert current.channel == 'historical'

    def alternative(state: Dict[str, object]) -> None:
        vars(restored).update(state)

    replaced = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'other')
    replacement = replaced.read if bound else alternative
    restored.__setstate__({**previous_state, '__setstate__': replacement})
    assert restored.__setstate__ is replacement


@pytest.mark.parametrize('include_docs', [False, True])
@pytest.mark.parametrize('from_class', [False, True])
@pytest.mark.parametrize('transport', ['tuple', 'list-iterator', 'tuple-iterator'])
def test_customer_owned_reflective_state_preserves_legacy_and_new_data(
    include_docs: bool, from_class: bool, transport: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def save(snapshot: Progress) -> object:
        source = type(snapshot) if from_class else snapshot
        values = tuple(getattr(snapshot, member.name) for member in fields(source) if include_docs or member.init)
        if transport == 'tuple':
            return values
        sequence = ('discarded header', *values)
        stream = iter(list(sequence) if transport == 'list-iterator' else sequence)
        assert next(stream) == 'discarded header'
        return stream

    def restore(snapshot: Progress, state: Union[Tuple[object, ...], Iterator[object]]) -> None:
        for member, value in zip(fields(type(snapshot)), state):
            object.__setattr__(snapshot, member.name, value)

    name = 'CustomerStateEvent'
    namespace = {'__module__': __name__, '__getstate__': save, '__setstate__': restore}
    added = [('operation', str), ('machine', str)]
    members = [(member.name, member.type) for member in fields(Progress) if member.init]
    previous = make_dataclass(name, [*members, *added], namespace=namespace, frozen=True)
    args = ('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'operation', 'machine')
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], name, previous, raising=False)
        archived = pickle.dumps(previous(*args))

    event = make_dataclass(name, added, bases=(Progress,), namespace=namespace, frozen=True)
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    snapshot = event(*args)
    assert asdict(pickle.loads(archived)) == asdict(snapshot)
    expected = asdict(snapshot)
    snapshot.docs['EN'] = 'Saved positional observation'
    if include_docs:
        expected = asdict(snapshot)
    copies = [event(*args) for _ in range(3)]
    for index, item in enumerate(copies):
        item.docs['EN'] = f'Observation {index}'
    copies[1].docs['annotation'] = 'Consumer-specific archive note'
    if transport == 'tuple':
        states = [item.__getstate__() for item in copies]
        for item, state in zip(copies, states):
            manual: Any = object.__new__(event)
            manual.__setstate__(state)
            assert asdict(manual) == (asdict(item) if include_docs else expected)
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert asdict(pickle.loads(pickle.dumps(snapshot, protocol=protocol))) == expected


class _ArchiveLocale(str, Enum):
    EN = 'EN'
    RU = 'RU'


@pytest.mark.parametrize('reader', ['vars', 'asdict', 'ordered'])
@pytest.mark.parametrize('policy', ['keep', 'replace', 'remove'])
def test_customer_named_archive_controls_docs_payload(
    reader: str, policy: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_note = 'Notes supplied only to the consumer object'
    published = OrderedDict([(_ArchiveLocale.EN, 'Approved public observation'), (_ArchiveLocale.RU, 'Описание')])

    def save(snapshot: Progress) -> Dict[str, Any]:
        state = vars(snapshot).copy() if reader == 'vars' else asdict(
            snapshot, dict_factory=OrderedDict if reader == 'ordered' else dict,
        )
        if policy == 'replace':
            state['docs'] = published
        elif policy == 'remove':
            state.pop('docs')
        return state

    def restore(snapshot: Progress, state: Dict[str, Any]) -> None:
        if policy == 'remove':
            assert 'docs' not in state
        elif policy == 'replace':
            assert state['docs'] == published
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, state[member.name])

    name = 'NamedStateProgress'
    namespace = {'__module__': __name__, '__getstate__': save, '__setstate__': restore}
    model = make_dataclass(name, [('origin', str), ('prior', Optional[Dict[str, Any]])], bases=(Progress,),
                           namespace=namespace, frozen=True)
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    prior = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'previous', None)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote', asdict(prior))
    original.docs['EN'] = original_note
    expected = asdict(original)
    if policy == 'replace':
        expected['docs'] = published
    elif policy == 'remove':
        expected['docs'] = benchset.BENCHMARKS_DOCS[original.benchmark]
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        archive = pickle.dumps(original, protocol=protocol)
        assert (original_note.encode() in archive) is (policy == 'keep')
        restored = pickle.loads(archive)
        assert asdict(restored) == expected
        if policy == 'replace':
            assert tuple(restored.docs) == (_ArchiveLocale.EN, _ArchiveLocale.RU)
            assert next(iter(restored.docs)) is _ArchiveLocale.EN


@pytest.mark.parametrize('published', [False, True])
def test_default_archive_getter_and_strict_named_reader(published: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    def restore(snapshot: Progress, state: Dict[str, object]) -> None:
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, state[member.name])

    name = 'DefaultArchiveProgress'
    model = make_dataclass(name, [('origin', str)], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    expected = dict(benchset.BENCHMARKS_DOCS[original.benchmark])
    if published:
        original.docs['EN'] = 'Stored observation'
        expected = original.docs
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(original, protocol=protocol))
        assert restored.origin == 'remote'
        assert restored.docs == expected


def test_archive_hook_forwards_keywords_to_builtin_update(monkeypatch: pytest.MonkeyPatch) -> None:
    def update(snapshot: Progress) -> Callable[..., None]:
        return vars(snapshot).update

    name = 'BuiltinArchiveProgress'
    model = make_dataclass(name, [('origin', str)], bases=(Progress,), frozen=True, namespace={
        '__module__': __name__, '__getstate__': asdict, '__setstate__': property(update),
    })
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'old')
    snapshot.docs['EN'] = 'Persisted observation'
    restored = pickle.loads(pickle.dumps(snapshot))
    restored.__setstate__(origin='new')
    assert restored.origin == 'new'
    assert restored.docs == snapshot.docs


_SnapshotSlotState = namedtuple('_SnapshotSlotState', 'instance slots')
_SnapshotFieldPair = namedtuple('_SnapshotFieldPair', 'name value')


@pytest.mark.parametrize('state_format', ['default', 'dict', 'slots', 'named-slots', 'guarded-lookup', 'userdict', 'pairs'])
def test_pickle_can_restore_the_reader_with_the_state(state_format: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def update(snapshot: Progress) -> Callable[..., None]:
        return cast(Dict[str, object], snapshot.loader).update  # type: ignore[attr-defined]

    def save(snapshot: Progress) -> object:
        state = vars(snapshot).copy()
        state.pop('transient')
        if state_format in ('slots', 'named-slots'):
            slots = {'loader': snapshot.loader}  # type: ignore[attr-defined]
            return _SnapshotSlotState(state, slots) if state_format == 'named-slots' else (state, slots)
        if state_format == 'userdict':
            return UserDict(state)
        if state_format == 'pairs':
            return list(state.items())
        return state

    def lookup(snapshot: Progress, name: str) -> object:
        if name == '__setstate__':
            object.__getattribute__(snapshot, 'loader')
        return object.__getattribute__(snapshot, name)

    def read(_snapshot: Progress, _state: object) -> None:
        pytest.fail('the reader needs the saved loader')

    name = 'ArchiveProgressWithSavedReader'
    namespace: Dict[str, object] = {'__module__': __name__, '__setstate__': property(update)}
    if state_format != 'default':
        namespace['__getstate__'] = save
    if state_format in ('slots', 'named-slots'):
        namespace['__slots__'] = ('loader',)
    if state_format == 'guarded-lookup':
        namespace.update(__getattribute__=lookup, __setstate__=read)
    model = type(name, (Progress,), namespace)
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0)
    object.__setattr__(snapshot, 'loader', {})
    object.__setattr__(snapshot, 'origin', 'remote')
    object.__setattr__(snapshot, 'transient', 'temporary cache')
    snapshot.docs['EN'] = 'Persisted observation'

    def verify(restored: Any) -> None:
        assert asdict(restored) == asdict(snapshot)
        assert restored.origin == 'remote'
        assert restored.loader == {}
        assert ('transient' in vars(restored)) is (state_format == 'default')

    for duplicate in (copy, deepcopy):
        verify(duplicate(snapshot))
    if state_format not in ('userdict', 'pairs'):
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            verify(pickle.loads(pickle.dumps(snapshot, protocol=protocol)))


@pytest.mark.parametrize('container', [list, tuple])
@pytest.mark.parametrize('pair_type', [tuple, list, _SnapshotFieldPair])
@pytest.mark.parametrize('saved_docs', [False, True])
def test_named_pairs_archive_keeps_its_record_schema(
    container: type, pair_type: type, saved_docs: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def save(snapshot: Progress) -> object:
        state = asdict(snapshot)
        if not saved_docs:
            state.pop('docs')
        entries = [(('checkpoint',), 1), *state.items()]
        if pair_type is _SnapshotFieldPair:
            return container(pair_type(*pair) for pair in entries)
        return container(pair_type(pair) for pair in entries)

    def restore(snapshot: Progress, payload: object) -> None:
        assert type(payload) is container
        state: Dict[object, object] = dict(cast(Any, payload))
        assert state.pop(('checkpoint',)) == 1
        assert set(state) == {member.name for member in fields(snapshot)}
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, state[member.name])

    name = 'NamedPairsArchiveProgress'
    model = make_dataclass(name, [('origin', str)], bases=(Progress,), frozen=True, namespace={
        '__module__': __name__, '__getstate__': save, '__setstate__': restore,
    })
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    snapshot.docs['EN'] = 'Persisted observation'
    expected = asdict(snapshot)
    if not saved_docs:
        expected['docs'] = dict(benchset.BENCHMARKS_DOCS[snapshot.benchmark])
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert asdict(pickle.loads(pickle.dumps(snapshot, protocol=protocol))) == expected


@pytest.mark.parametrize('provider', ['local', 'parent', 'mixin', 'reloaded-parent'])
@pytest.mark.parametrize('readonly', [False, True])
def test_archive_reader_preserves_property_accessors(provider: str, readonly: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    def read(snapshot: Progress, state: Dict[str, object]) -> None:
        vars(snapshot).update(state)
        if state['normalize']:
            object.__setattr__(snapshot, 'phase', snapshot.phase.upper())

    def get_reader(snapshot: Progress) -> Callable[[Dict[str, object]], None]:
        return MethodType(read, snapshot)

    def configure(snapshot: Progress, normalize: bool) -> None:
        vars(snapshot)['normalize'] = normalize

    def reset(snapshot: Progress) -> None:
        vars(snapshot).pop('normalize')

    def save(snapshot: Progress) -> Dict[str, object]:
        return {**asdict(snapshot), 'normalize': vars(snapshot).get('normalize', False)}

    name = 'ProgressWithPropertyReader'
    descriptor = property(get_reader, None if readonly else configure, None if readonly else reset)
    original = read if provider == 'reloaded-parent' else descriptor
    namespace = {'__module__': __name__, '__getstate__': save, '__setstate__': original}
    parent: type = Progress
    if provider == 'local':
        model = type(name, (parent,), namespace)
    else:
        parent = type('PropertyReaderParent', (object if provider == 'mixin' else Progress,), namespace)
        bases = (parent, Progress) if provider == 'mixin' else (parent,)
        model = type(name, bases, {'__module__': __name__})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0)
    snapshot.docs['EN'] = 'Stored observation'
    if provider == 'reloaded-parent':
        monkeypatch.setattr(parent, '__setstate__', descriptor)
    if readonly:
        with pytest.raises(AttributeError):
            object.__setattr__(snapshot, '__setstate__', True)
        with pytest.raises(AttributeError):
            object.__delattr__(snapshot, '__setstate__')
    else:
        object.__setattr__(snapshot, '__setstate__', True)
        assert vars(snapshot)['normalize'] is True
        object.__delattr__(snapshot, '__setstate__')
        assert 'normalize' not in vars(snapshot)
        object.__setattr__(snapshot, '__setstate__', True)

    vars(snapshot)['__setstate__'] = 'shadowed instance value'
    assert ismethod(snapshot.__setstate__)
    restored = pickle.loads(pickle.dumps(snapshot))
    assert restored.phase == ('warmup' if readonly else 'WARMUP')
    assert restored.docs == snapshot.docs
    if provider != 'local':
        monkeypatch.delattr(parent, '__setstate__')
        assert snapshot.__setstate__ == 'shadowed instance value'
        object.__delattr__(snapshot, '__setstate__')
        assert not hasattr(snapshot, '__setstate__')


@pytest.mark.parametrize('getter', ['explicit', 'object'])
@pytest.mark.parametrize('saved_docs', [False, True])
def test_named_archive_combines_instance_and_slot_state(getter: str, saved_docs: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    def save(snapshot: Progress) -> Tuple[Dict[str, object], Dict[str, object]]:
        return deepcopy(vars(snapshot)), {'benchmark': snapshot.benchmark}

    def restore(snapshot: Progress, payload: Tuple[Dict[str, object], Dict[str, object]]) -> None:
        instance, slots = payload
        values = {**instance, **slots}
        assert set(values) == {member.name for member in fields(snapshot)}
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, values[member.name])

    default_getter = getattr(object, '__getstate__', None)
    if getter == 'object' and default_getter is None:
        pytest.skip('object.__getstate__ requires Python 3.11 or newer')
    name = 'ProgressWithSplitArchiveState'
    model = type(name, (Progress,), {
        '__module__': __name__, '__slots__': ('benchmark',), '__setstate__': restore,
        '__getstate__': default_getter if getter == 'object' else save,
    })
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0)
    expected_docs = dict(benchset.BENCHMARKS_DOCS[snapshot.benchmark])
    if saved_docs:
        expected_docs['EN'] = 'Stored observation'
        snapshot.docs.update(expected_docs)
    expected = {**vars(snapshot), 'benchmark': snapshot.benchmark, 'docs': expected_docs}

    for duplicate in (copy, deepcopy):
        assert asdict(duplicate(snapshot)) == expected
    for protocol in range(2 if getter == 'object' else 0, pickle.HIGHEST_PROTOCOL + 1):
        assert asdict(pickle.loads(pickle.dumps(snapshot, protocol=protocol))) == expected


@pytest.mark.parametrize('envelope', ['direct', 'versioned', 'format-docs'])
def test_sparse_archive_property_loads_explicit_docs_without_a_benchmark_key(
    envelope: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def save(snapshot: Progress) -> Dict[str, object]:
        record = {'origin': vars(snapshot)['origin'], 'docs': snapshot.docs}
        if envelope == 'direct':
            return record
        state: Dict[str, object] = {'schema': 4, 'observation': record}
        if envelope == 'format-docs':
            state['docs'] = {'EN': 'Checkpoint format'}
        return state

    def restore(snapshot: Progress, state: Dict[str, object]) -> None:
        if envelope != 'direct':
            assert state['schema'] == 4
            if envelope == 'format-docs':
                assert state.pop('docs') == {'EN': 'Checkpoint format'}
            state = cast(Dict[str, object], state['observation'])
        columns = {member.name for member in fields(snapshot)}
        assert 'docs' in columns
        Progress.__init__(snapshot, 'single_core', 'warmup', 1, 0., 0., 1., 0)
        vars(snapshot).update(state)

    name = 'FixedBenchmarkProgress'
    model = make_dataclass(name, [('origin', str)], bases=(Progress,), frozen=True, namespace={
        '__module__': __name__, '__getstate__': save,
        '__setstate__': property(lambda snapshot: MethodType(restore, snapshot)),
    })
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('single_core', 'warmup', 1, 0., 0., 1., 0, 'local observation')
    snapshot.docs['EN'] = 'Saved note'
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(snapshot, protocol=protocol))
        assert restored.origin == 'local observation'
        assert asdict(restored) == asdict(snapshot)


def _checkpoint_reader(provider: str, read: Callable[..., None]) -> object:
    if provider == 'decorated':
        @wraps(read)
        def traced(*args: Any, **kwargs: Any) -> None:
            read(*args, **kwargs)

        return traced
    if provider in ('partial', 'keyword-partial'):
        def migrated(snapshot: object, migration: str, state: Dict[str, object]) -> None:
            assert migration == 'legacy'
            read(snapshot, state)

        return partialmethod(migrated, 'legacy') if provider == 'partial' else partialmethod(migrated, migration='legacy')
    if provider == 'dispatch':
        def unhandled(_snapshot: object, _state: object) -> None:
            pytest.fail('the dict overload should handle this state')

        dispatch = singledispatchmethod(unhandled)
        dispatch.register(dict, read)
        return dispatch
    return read


@pytest.mark.parametrize('provider', ['cold', 'warm', 'mixin', 'decorated', 'partial', 'keyword-partial', 'dispatch'])
@pytest.mark.parametrize('forward', ['same', 'copy', 'inner', 'redact'])
def test_cooperative_archive_reflects_the_state_forwarded_to_the_parent(
    provider: str, forward: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def apply_state(snapshot: object, state: Dict[str, object]) -> None:
        assert set(state) == {member.name for member in fields(snapshot)}  # type: ignore[arg-type]
        vars(snapshot).update(state)

    class RecordReader:
        def __setstate__(self, state: Dict[str, object]) -> None:
            apply_state(self, state)

    type.__setattr__(RecordReader, '__setstate__', _checkpoint_reader(provider, RecordReader.__setstate__))

    class SharedReader(RecordReader):
        def __setstate__(self, state: Dict[str, object]) -> None:
            if 'comparison' in state:
                reference = cast(Progress, state['comparison'])
                assert 'docs' in {member.name for member in fields(reference)}
            elif provider == 'keyword-partial':
                super().__setstate__(state=state)
            else:
                super().__setstate__(state)

    class Reader(Progress):
        def __setstate__(self, state: Dict[str, object]) -> None:
            apply_state(self, state)

    def save(snapshot: Progress) -> Dict[str, object]:
        state = asdict(snapshot)
        return {'observation': state} if forward == 'inner' else state

    def restore(snapshot: Progress, state: Dict[str, object]) -> None:
        if provider == 'mixin' and forward == 'copy':
            SharedReader().__setstate__({'comparison': snapshot})
        if forward == 'inner':
            state = cast(Dict[str, object], state['observation'])
        elif forward in ('copy', 'redact'):
            state = state.copy()
            if forward == 'redact':
                state.pop('docs')
        super(model, snapshot).__setstate__(state)  # type: ignore[arg-type, misc]

    name = 'ForwardedCheckpoint'
    bases = (Reader,) if provider in ('cold', 'warm') else (SharedReader, Progress)
    model = type(name, bases, {'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    published_reader = SharedReader.__setstate__
    record_reader = vars(RecordReader)['__setstate__']
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    args = ('single_core', 'warmup', 1, 0., 0., 1., 0)
    if provider == 'warm':
        Reader(*args)
    original = model(*args)
    original.docs['EN'] = 'Published observation'
    expected = asdict(original)
    if forward == 'redact':
        expected['docs'] = benchset.BENCHMARKS_DOCS[original.benchmark]
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert asdict(pickle.loads(pickle.dumps(original, protocol=protocol))) == expected
    assert vars(SharedReader)['__setstate__'] is published_reader
    assert vars(RecordReader)['__setstate__'] is record_reader


@pytest.mark.parametrize('header', ['https://checkpoint.invalid/format', {'EN': 'Checkpoint format', 'RU': 'Формат'}])
@pytest.mark.parametrize('envelope', ['dict', 'overlay', 'pair'])
def test_named_archive_retains_application_docs_header(
    header: object, envelope: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def save(snapshot: Progress) -> object:
        body = {key: value for key, value in vars(snapshot).items() if key != 'docs'}
        if envelope == 'pair':
            return {'docs': header}, body
        return ChainMap({'docs': header}, body) if envelope == 'overlay' else {**body, 'docs': header}

    def restore(snapshot: Progress, state: Any) -> None:
        metadata, record = state if envelope == 'pair' else (state, state)
        if envelope == 'pair':
            assert set(record) == {member.name for member in fields(snapshot)}
        object.__setattr__(snapshot, 'format_header', metadata.pop('docs'))
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, record[member.name])

    name = 'ArchiveFormatProgress'
    namespace = {'__module__': __name__, '__getstate__': save, '__setstate__': restore}
    previous = make_dataclass(name, [(member.name, member.type) for member in fields(Progress) if member.init],
                              namespace=namespace, frozen=True)
    arguments = ('multi_core', 'warmup', 1, 0., 0., 1., 0)
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], name, previous, raising=False)
        old = pickle.dumps(previous(*arguments))
    model = make_dataclass(name, [], bases=(Progress,), namespace=namespace, frozen=True)
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model(*arguments)
    for archive in (old, pickle.dumps(snapshot)):
        restored = pickle.loads(archive)
        assert restored.format_header == header
        assert restored.docs == benchset.BENCHMARKS_DOCS[snapshot.benchmark]


@dataclass(frozen=True)
class _BoundNamedProgress(Progress):
    channel: str = 'default'

    def __getstate__(self) -> Dict[str, object]:
        return {'benchmark': self.benchmark, 'channel': self.channel, 'docs': self.docs}

    def __setstate__(self, records: 'Dict[str, object]', *, schema_version: int = 1) -> None:
        """Restore the recorded channel and its description."""
        assert schema_version == 1
        for member in fields(self):
            if member.name in records:
                object.__setattr__(self, member.name, records[member.name])


class _DelegatedNamedProgress(_BoundNamedProgress):
    def __setstate__(self, records: Dict[str, object], *, schema_version: int = 1) -> None:
        super().__setstate__(schema_version=schema_version, records=records)


def test_sparse_named_archive_preserves_bound_reader_and_saved_docs(monkeypatch: pytest.MonkeyPatch) -> None:
    forwarding = wraps(_BoundNamedProgress.__setstate__)(_DelegatedNamedProgress.__setstate__)
    monkeypatch.setattr(_DelegatedNamedProgress, '__setstate__', forwarding)
    snapshot = _BoundNamedProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    snapshot.docs['EN'] = 'Remote observation'
    bound = snapshot.__setstate__
    assert ismethod(bound)
    assert bound.__module__ == __name__
    assert bound.__doc__ == _BoundNamedProgress.__setstate__.__doc__
    assert list(signature(bound).parameters) == ['records', 'schema_version']
    if sys.version_info >= (3, 10):
        assert signature(bound, eval_str=True).parameters['records'].annotation == Dict[str, object]
    assert getfullargspec(bound) == getfullargspec(_BoundNamedProgress.__setstate__)
    assert bound == snapshot.__setstate__
    weak_bound = weakref.WeakMethod(snapshot.__setstate__)
    assert weak_bound() == bound
    for dump in (pickle.dumps, ForkingPickler.dumps):
        restored = pickle.loads(dump(bound)).__self__
        assert restored.channel == snapshot.channel
        assert restored.docs == snapshot.docs

    copied = deepcopy(bound)
    copied(records={**snapshot.__getstate__(), 'channel': 'local copy'})
    copied_snapshot = copied.__self__
    assert isinstance(copied_snapshot, _BoundNamedProgress)
    assert copied_snapshot is not snapshot
    assert copied_snapshot.channel == 'local copy'
    assert snapshot.channel == 'remote'

    delegated = _DelegatedNamedProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    delegated.docs.update(snapshot.docs)
    for wire in (delegated.__getstate__(), delegated.__reduce_ex__(pickle.HIGHEST_PROTOCOL)[2]):
        manual = object.__new__(_DelegatedNamedProgress)
        restore: Any = manual.__setstate__
        restore(schema_version=1, records=wire)
        assert manual.channel == snapshot.channel
        assert manual.docs == snapshot.docs


class _CheckpointSchema(IntEnum):
    OBSERVATION = 4


@pytest.mark.parametrize('metadata', [
    {}, {'checkpoint_version': 4}, {'checkpoint_version': _CheckpointSchema.OBSERVATION},
    {'saved_at': datetime(2024, 1, 1, tzinfo=timezone.utc)}, {'export': {'labels': ['reviewed']}},
])
def test_sparse_named_export_preserves_an_independent_approved_description(
    metadata: Dict[str, object], monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved = {'EN': 'Approved observation', 'RU': 'Проверенное описание'}

    def save(snapshot: _BoundNamedProgress) -> Dict[str, object]:
        return {**metadata, 'benchmark': snapshot.benchmark, 'channel': snapshot.channel, 'docs': approved.copy()}

    monkeypatch.setattr(_BoundNamedProgress, '__getstate__', save)
    snapshot = _BoundNamedProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    snapshot.docs['EN'] = 'Private observation'
    wire = snapshot.__getstate__()
    archived = pickle.dumps(snapshot)
    assert snapshot.docs['EN'].encode() not in archived
    source = weakref.ref(snapshot)
    del snapshot
    gc.collect()
    assert source() is None

    manual = object.__new__(_BoundNamedProgress)
    manual.__setstate__(records=wire)
    for restored in (manual, pickle.loads(archived)):
        assert restored.channel == 'remote'
        assert restored.docs == approved


@pytest.mark.skipif(sys.version_info < (3, 14), reason='requires deferred function annotations')
def test_archive_reader_keeps_deferred_annotations_lazy(monkeypatch: pytest.MonkeyPatch) -> None:
    evaluated: List[str] = []
    namespace: Dict[str, Any] = {'evaluated': evaluated, 'fields': fields}
    exec('''
def wire_type():
    evaluated.append('inspected')
    return ApplicationRecord

def __setstate__(snapshot, record: wire_type(), *, version=1):
    assert version == 1
    for member in fields(snapshot):
        object.__setattr__(snapshot, member.name, record[member.name])
''', namespace)
    name = 'DeferredAnnotationProgress'
    model = make_dataclass(name, [('source', str)], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': asdict,
                                      '__setstate__': namespace['__setstate__']})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    snapshot.docs['EN'] = 'Stored observation'
    assert asdict(pickle.loads(pickle.dumps(snapshot))) == asdict(snapshot)
    manual: Any = object.__new__(model)
    manual.__setstate__(version=1, record=snapshot.__getstate__())
    assert asdict(manual) == asdict(snapshot)
    assert evaluated == []
    with pytest.raises(NameError, match='ApplicationRecord'):
        signature(manual.__setstate__)
    assert evaluated == ['inspected']


def _apply_checkpoint(snapshot: Progress, record: Dict[str, object]) -> None:
    for member in fields(snapshot):
        object.__setattr__(snapshot, member.name, record[member.name])


class _ArchiveDelegate:
    def __init__(self, snapshot: Progress) -> None:
        self.snapshot = snapshot

    def read_checkpoint(self, record: Dict[str, object]) -> None:
        _apply_checkpoint(self.snapshot, record)


class _IndirectArchiveLoader:
    __slots__ = ()
    __name__ = 'read_checkpoint'

    def __call__(self, receiver: _ArchiveDelegate, record: Dict[str, object]) -> None:
        receiver.read_checkpoint(record)


class _ConfiguredArchivePartial(partial):
    pass


class _ArchiveDelegateDescriptor:
    def __init__(self, indirect: bool) -> None:
        self._indirect = indirect

    def __get__(self, snapshot: Optional[Progress], _owner: type) -> object:
        if snapshot is None:
            return self
        reader = _ArchiveDelegate(snapshot)
        if not self._indirect:
            return reader.read_checkpoint
        return MethodType(_IndirectArchiveLoader(), reader)


class _CachedArchiveDelegate:
    def __init__(self, snapshot: Progress) -> None:
        self.snapshot = snapshot
        self.version = 'initial'

    def read(self, archive: Dict[str, object]) -> None:
        assert set(archive) - {'__setstate__'} == {member.name for member in fields(self.snapshot)}
        vars(self.snapshot).update(archive)


class _SlottedArchiveDelegate:
    __slots__ = ('snapshot',)

    def __init__(self, snapshot: Progress) -> None:
        self.snapshot = snapshot

    def read(self, archive: Dict[str, object]) -> None:
        for member in fields(self.snapshot):
            object.__setattr__(self.snapshot, member.name, archive[member.name])


@pytest.mark.parametrize('weak_receiver', [False, True])
def test_delegated_archive_method_respects_weak_receiver_lifetime(weak_receiver: bool) -> None:
    class Observation(Progress):
        def checkpoint_reader(self) -> Callable[[Dict[str, object]], None]:
            return cast(Union[_CachedArchiveDelegate, _SlottedArchiveDelegate], vars(self)['loader']).read

        __setstate__ = property(checkpoint_reader)

    snapshot = Observation('multi_core', 'warmup', 1, 0., 0., 1., 0)
    receiver = _CachedArchiveDelegate(snapshot) if weak_receiver else _SlottedArchiveDelegate(snapshot)
    object.__setattr__(snapshot, 'loader', receiver)
    archive = asdict(snapshot)
    archive.pop('docs')
    archive['iterations'] = 8
    if not weak_receiver:
        snapshot.__setstate__(archive)
        assert snapshot.iterations == 8
        return

    callback = weakref.WeakMethod(snapshot.__setstate__)
    gc.collect()
    loader = callback()
    assert ismethod(loader)
    assert loader.__self__ is receiver
    loader(archive)
    assert snapshot.iterations == 8
    assert loader == snapshot.__setstate__
    cache = vars(_CachedArchiveDelegate.read)['_benchset_archive_methods']
    assert cache
    assert not pickle.loads(pickle.dumps(cache))
    del loader, receiver
    object.__delattr__(snapshot, 'loader')
    gc.collect()
    assert callback() is None
    assert not cache


@pytest.mark.parametrize('delegated', [False, True])
@pytest.mark.parametrize('partial_type', [partial, _ConfiguredArchivePartial])
def test_bound_partial_archive_reader_remains_a_stable_weak_method(delegated: bool, partial_type: type) -> None:
    load = partial_type(_ArchiveDelegate.read_checkpoint if delegated else _apply_checkpoint)
    vars(load)['__name__'] = '__setstate__'

    class Reader:
        def __get__(self, snapshot: Optional[Progress], _owner: type) -> object:
            if snapshot is None:
                return self
            return MethodType(load, vars(snapshot).get('observer', snapshot))

    class Observation(Progress):
        __setstate__ = Reader()

    snapshot = Observation('multi_core', 'warmup', 1, 0., 0., 1., 0)
    if delegated:
        vars(snapshot)['observer'] = _ArchiveDelegate(snapshot)
    weak_reader = weakref.WeakMethod(cast(Callable[[Dict[str, object]], None], snapshot.__setstate__))
    gc.collect()
    current = weak_reader()
    assert current == snapshot.__setstate__
    assert current is not None
    current({**asdict(snapshot), 'iterations': 8})
    assert snapshot.iterations == 8
    assert not vars(pickle.loads(pickle.dumps(load)))['_benchset_archive_methods']
    del current, snapshot
    gc.collect()
    assert weak_reader() is None


def test_cached_archive_keeps_the_restored_delegate(monkeypatch: pytest.MonkeyPatch) -> None:
    def get_reader(snapshot: Progress) -> Callable[[Dict[str, object]], None]:
        return _CachedArchiveDelegate(snapshot).read

    def save(snapshot: Progress) -> Dict[str, object]:
        return {**vars(snapshot), **asdict(snapshot)}

    name = 'CachedDelegatingProgress'
    model = make_dataclass(name, [('channel', str)], bases=(Progress,), frozen=True, namespace={
        '__module__': __name__, '__getstate__': save, '__setstate__': cached_property(get_reader),
    })
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    receiver = snapshot.__setstate__.__self__
    receiver.version = 'checkpoint'
    old_fields = {name: value for name, value in asdict(snapshot).items() if name != 'docs'}
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(snapshot, protocol=protocol))
        read = restored.__setstate__
        assert read is restored.__setstate__
        assert read.__self__ is not receiver
        assert read.__self__.snapshot is restored
        assert read.__self__.version == 'checkpoint'
        read({**old_fields, 'channel': 'historical'})
        assert restored.channel == 'historical'


@pytest.mark.parametrize('indirect', [False, True])
def test_archive_method_keeps_the_consumers_bound_receiver(indirect: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    name = 'DelegatingArchiveProgress'
    model = make_dataclass(name, [('source', str)], bases=(Progress,), frozen=True, namespace={
        '__module__': __name__, '__getstate__': asdict, '__setstate__': _ArchiveDelegateDescriptor(indirect),
    })
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    snapshot.docs['EN'] = 'Stored observation'
    assert asdict(pickle.loads(pickle.dumps(snapshot))) == asdict(snapshot)
    method = snapshot.__setstate__
    assert ismethod(method)
    assert isinstance(method.__self__, _ArchiveDelegate)
    assert method.__self__.snapshot is snapshot
    assert asdict(pickle.loads(pickle.dumps(method)).__self__.snapshot) == asdict(snapshot)
    manual: Any = object.__new__(model)
    manual.__setstate__(record=snapshot.__getstate__())
    assert asdict(manual) == asdict(snapshot)
    copied = deepcopy(method)
    copied({**asdict(snapshot), 'source': 'independent'})
    copied_receiver = copied.__self__
    assert isinstance(copied_receiver, _ArchiveDelegate)
    assert asdict(copied_receiver.snapshot)['source'] == 'independent'
    assert snapshot.source == 'remote'
    source = weakref.ref(snapshot)
    del snapshot, method
    gc.collect()
    assert source() is None


def test_archive_schema_expires_in_callbacks_and_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    async def verify() -> None:
        posted: List[Dict[str, object]] = []
        tasks: List[asyncio.Task] = []
        finish = asyncio.Event()

        def save(snapshot: Progress) -> List[object]:
            return [getattr(snapshot, member.name) for member in fields(snapshot) if member.init]

        def restore(snapshot: Progress, values: List[object]) -> None:
            assert len(fields(snapshot)) == len(values)
            for member, value in zip(fields(snapshot), values):
                object.__setattr__(snapshot, member.name, value)
            loop = asyncio.get_running_loop()
            loop.call_soon(lambda: posted.append(asdict(snapshot)))
            tasks.append(loop.create_task(finish.wait()))

        name = 'DeferredArchiveProgress'
        model = make_dataclass(name, [], bases=(Progress,), frozen=True,
                               namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
        monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
        snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0)
        restored = pickle.loads(pickle.dumps(snapshot))
        expected = asdict(restored)
        source = weakref.ref(restored)
        del restored
        try:
            await asyncio.sleep(0)
            gc.collect()
            assert not tasks[0].done()
            assert source() is None
            assert posted == [expected]
        finally:
            finish.set()
            await tasks[0]

    asyncio.run(verify())


def test_archive_reader_keeps_a_positional_only_state_positional(monkeypatch: pytest.MonkeyPatch) -> None:
    def restore(snapshot: Progress, records: Dict[str, object], /, *, version: int = 1) -> None:
        assert version == 1
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, records[member.name])

    name = 'PositionalArchiveProgress'
    model = make_dataclass(name, [], bases=(Progress,), frozen=True, namespace={
        '__module__': __name__, '__getstate__': asdict, '__setstate__': restore,
    })
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0)
    manual: Any = object.__new__(model)
    with pytest.raises(TypeError, match='records'):
        manual.__setstate__(version=1)
    manual.__setstate__(snapshot.__getstate__(), version=1)
    assert asdict(manual) == asdict(snapshot)


class _PublishedCheckpoint(UserDict):
    def __getstate__(self) -> dict:
        return {'data': {key: value for key, value in self.data.items() if key != 'internal_note'}}


class _RedactedLayers(list):
    def __reduce__(self) -> Tuple[type, Tuple[List[object]]]:
        return list, (self[1:],)


class _RedactedCheckpointData(dict):
    def __reduce__(self) -> Tuple[type, Tuple[Dict[str, object]]]:
        return dict, ({name: value for name, value in dict.items(self) if name != 'internal_note'},)


@pytest.mark.parametrize('container', ['direct', 'nested', 'chain-map-layer', 'chain-map-list', 'user-dict-data'])
def test_named_archive_leaves_redaction_to_its_payload(container: str, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = 'Private export note'
    nested = container != 'direct'

    def save(snapshot: Progress) -> Mapping[str, object]:
        observed = asdict(snapshot)
        if nested:
            record = {'observed': {k: v for k, v in observed.items() if k != 'docs'}}
            private = {'internal_note': (secret, observed)}
            frame = _PublishedCheckpoint({**record, **private})
            if container == 'chain-map-layer':
                return ChainMap(frame)
            if container == 'chain-map-list':
                overlay: ChainMap = ChainMap()
                overlay.maps = _RedactedLayers([private, record])
                return overlay
            if container == 'user-dict-data':
                wrapped: UserDict = UserDict()
                wrapped.data = _RedactedCheckpointData({**record, **private})
                return wrapped
            return frame
        return _PublishedCheckpoint({**observed, 'internal_note': secret})

    def restore(snapshot: Progress, state: Mapping[str, Any]) -> None:
        assert 'internal_note' not in state
        record = state['observed'] if nested else state
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, record[member.name])

    name = 'PublishedProgress'
    model = make_dataclass(name, [('origin', str)], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    original.docs['EN'] = 'Published observation'
    expected = asdict(original)
    if nested:
        expected['docs'] = benchset.BENCHMARKS_DOCS[original.benchmark]
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        archive = pickle.dumps(original, protocol=protocol)
        assert secret.encode() not in archive
        assert (original.docs['EN'].encode() in archive) is not nested
        assert asdict(pickle.loads(archive)) == expected


class _ExportEnvelope(list):
    def __reduce__(self) -> Tuple[type, Tuple[Tuple[object, ...]]]:
        return tuple, ((self[0],),)


def test_named_archive_ignores_a_record_removed_by_its_export_container(monkeypatch: pytest.MonkeyPatch) -> None:
    def save(snapshot: Progress) -> _ExportEnvelope:
        values = [getattr(snapshot, member.name) for member in fields(snapshot) if member.init]
        return _ExportEnvelope((values, asdict(snapshot)))

    def restore(snapshot: Progress, state: Tuple[List[object]]) -> None:
        values, = state
        assert len(values) == len(fields(snapshot))
        for member, value in zip(fields(snapshot), values):
            object.__setattr__(snapshot, member.name, value)

    name = 'FilteredArchiveProgress'
    model = make_dataclass(name, [('origin', str)], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    original.docs['EN'] = 'Private live observation'
    archived = pickle.dumps(original)
    assert original.docs['EN'].encode() not in archived
    restored = pickle.loads(archived)
    assert restored.origin == original.origin
    assert restored.docs == benchset.BENCHMARKS_DOCS[original.benchmark]


_CHECKPOINT_FIELDS = (*(member.name for member in fields(Progress) if member.init), 'captions', 'ticket')
_CheckpointWire = namedtuple('_CheckpointWire', (
    'benchmark', 'phase', 'workers', 'fraction', 'phase_elapsed_seconds', 'phase_duration_seconds', 'iterations',
    'captions', 'ticket',
))


class _CheckpointList(list):
    pass


class _CheckpointFrame(dict):
    def __init__(self, values: Dict[str, object]) -> None:
        super().__init__(values)


_REDACTED_CHECKPOINT_KEY = 'private_checkpoint_template'


def _public_checkpoint_frame(frame: _CheckpointFrame) -> Tuple[type, Tuple[Dict[str, object]]]:
    return _CheckpointFrame, ({key: value for key, value in dict.items(frame) if key != _REDACTED_CHECKPOINT_KEY},)


@pytest.mark.parametrize('global_table', [False, True])
@pytest.mark.parametrize('include_docs', [False, True])
def test_registered_reducer_can_redact_named_checkpoint_keys(
    global_table: bool, include_docs: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def save(snapshot: Progress) -> _CheckpointFrame:
        draft = asdict(snapshot)
        public = {**draft, 'fraction': round(snapshot.fraction, 1)}
        if not include_docs:
            public.pop('docs')
        return _CheckpointFrame({_REDACTED_CHECKPOINT_KEY: draft, 'observed': public})

    def restore(snapshot: Progress, archive: _CheckpointFrame) -> None:
        assert _REDACTED_CHECKPOINT_KEY not in archive
        record = archive['observed']
        assert set(record) == {member.name for member in fields(snapshot)}
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, record[member.name])

    name = 'RedactedFrameProgress'
    model = make_dataclass(name, [], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    if global_table:
        monkeypatch.setitem(copyreg.dispatch_table, _CheckpointFrame, _public_checkpoint_frame)
    snapshot = model('multi_core', 'warmup', 1, 0.3123, 0., 1., 0)
    snapshot.docs['EN'] = 'Explicit observation'
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        output = io.BytesIO()
        pickler = pickle.Pickler(output, protocol)
        if not global_table:
            pickler.dispatch_table = {_CheckpointFrame: _public_checkpoint_frame}
        pickler.dump(snapshot)
        archived = output.getvalue()
        assert _REDACTED_CHECKPOINT_KEY.encode() not in archived
        restored = pickle.loads(archived)
        assert restored.fraction == 0.3
        assert restored.docs == (snapshot.docs if include_docs else benchset.BENCHMARKS_DOCS[snapshot.benchmark])


def _canonical_checkpoint_frame(frame: _CheckpointFrame) -> Tuple[type, Tuple[Dict[str, object]]]:
    return _CheckpointFrame, (dict(sorted(dict.items(frame))),)


@pytest.mark.parametrize('mode', ['regular', 'registered', 'pickler'])
def test_registered_reducer_can_reorder_named_checkpoint_keys(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def save(snapshot: Progress) -> _CheckpointFrame:
        active = asdict(snapshot)
        previous = {**active, 'iterations': snapshot.iterations - 1}
        previous.pop('docs', None)
        return _CheckpointFrame({'previous': previous, 'active': active, 'version': 4})

    def restore(snapshot: Progress, archive: _CheckpointFrame) -> None:
        active = archive['active']
        assert archive['version'] == 4
        assert archive['previous']['iterations'] == active['iterations'] - 1
        assert set(active) == {member.name for member in fields(snapshot)}
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, active[member.name])

    name = 'CanonicalFrameProgress'
    model = make_dataclass(name, [], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    if mode == 'registered':
        monkeypatch.setitem(copyreg.dispatch_table, _CheckpointFrame, _canonical_checkpoint_frame)
    snapshot = model('multi_core', 'warmup', 1, 0.3, 0., 1., 9)
    snapshot.docs['EN'] = 'Preserved active observation'
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        output = io.BytesIO()
        pickler = pickle.Pickler(output, protocol)
        if mode == 'pickler':
            pickler.dispatch_table = {_CheckpointFrame: _canonical_checkpoint_frame}
        pickler.dump(snapshot)
        assert asdict(pickle.loads(output.getvalue())) == asdict(snapshot)


_COPIED_CHECKPOINTS = ('astuple', 'deque', 'deepcopy', 'nested-positional', 'prefixed')
_SIBLING_CHECKPOINTS = ('siblings', 'siblings-equal', 'siblings-drop')
_MAPPING_ENVELOPES = (
    'ordered-envelope', 'userdict-envelope', 'defaultdict-envelope', 'chainmap-envelope', 'typed-envelope',
    'namespace-envelope', 'header-envelope', 'enum-text-envelope', 'enum-number-envelope',
)
_VERSIONED_CHECKPOINTS = ('versioned', 'normalized', 'named-approved', 'overlay-record', 'userlist-envelope', *_MAPPING_ENVELOPES)


class _TextCheckpointKey(str, Enum):
    VERSION = 'version'
    OBSERVATION = 'observed'

    def __str__(self) -> str:
        raise AssertionError('Archive lookup must use the underlying string')


class _NumberCheckpointKey(IntEnum):
    VERSION = 1
    OBSERVATION = 2

    def __int__(self) -> int:
        raise AssertionError('Archive lookup must use the underlying integer')


_TYPED_CHECKPOINT_KEYS: Dict[str, Tuple[Union[str, int], Union[str, int]]] = {
    'enum-text-envelope': (_TextCheckpointKey.VERSION, _TextCheckpointKey.OBSERVATION),
    'enum-number-envelope': (_NumberCheckpointKey.VERSION, _NumberCheckpointKey.OBSERVATION),
}


def _copied_checkpoint(snapshot: Progress, wire: str, published: Dict[str, str]) -> object:
    if wire == 'deepcopy':
        return deepcopy(tuple(getattr(snapshot, member.name) for member in fields(snapshot)))
    if wire in ('nested-positional', 'prefixed'):
        values = astuple(snapshot)
        return (4, values) if wire == 'nested-positional' else (4, *values)
    if wire == 'redacted':
        state = cast(List[Any], astuple(snapshot, tuple_factory=list))
        for index, member in enumerate(fields(snapshot)):
            if member.name == 'docs':
                state[index] = published
        return state
    return astuple(snapshot, tuple_factory=deque if wire == 'deque' else tuple)


def _checkpoint_envelope(wire: str, record: Dict[str, object]) -> object:
    frame = {'version': 4, 'observed': record}
    if wire in _TYPED_CHECKPOINT_KEYS:
        version_key, observation_key = _TYPED_CHECKPOINT_KEYS[wire]
        return {version_key: 4, observation_key: record}
    if wire == 'namespace-envelope':
        return SimpleNamespace(**frame)
    if wire == 'header-envelope':
        return {**frame, 'benchmark': record['benchmark'], 'docs': {'EN': 'Export format'}}
    if wire == 'ordered-envelope':
        ordered = OrderedDict([('observed', record), ('version', 4)])
        ordered.move_to_end('observed')
        return ordered
    if wire == 'chainmap-envelope':
        active: Dict[object, object] = {'observed': record}
        fallback: Dict[object, object] = {'observed': 'shadowed', 'version': 4, ('opaque',): True}
        return ChainMap(ChainMap(active), fallback)
    factories: Dict[str, Callable[[Dict[str, object]], object]] = {
        'userdict-envelope': UserDict, 'typed-envelope': _CheckpointFrame,
        'defaultdict-envelope': partial(defaultdict, list),
    }
    return factories[wire](frame)


def _named_checkpoint(snapshot: Progress, wire: str, published: Dict[str, str]) -> object:
    named = asdict(snapshot)
    if wire in _SIBLING_CHECKPOINTS:
        previous = {**named, 'ticket': 12}
        if wire == 'siblings':
            if 'docs' in named:
                previous.pop('docs')
            else:
                previous['docs'] = {'EN': 'Prior observation'}
        if wire == 'siblings-drop':
            named.pop('docs', None)
        return {('application',): 4, 'settings': {}, 'observed': named, 'previous': previous}
    if wire in _VERSIONED_CHECKPOINTS:
        if wire == 'normalized':
            named['fraction'] = round(float(named['fraction']), 1)
        if wire == 'named-approved' and 'docs' in named:
            named['docs'] = published
        if wire == 'overlay-record':
            ticket = named.pop('ticket')
            return (4, ChainMap({'ticket': ticket}, named))
        if wire == 'userlist-envelope':
            return UserList([4, named])
        if wire in _MAPPING_ENVELOPES:
            return _checkpoint_envelope(wire, named)
        return (4, named)
    return UserDict({key: named[key] for key in _CHECKPOINT_FIELDS})


def _restore_checkpoint(snapshot: Progress, wire: str, state: Any) -> None:
    if wire in _MAPPING_ENVELOPES:
        if wire == 'namespace-envelope':
            state = vars(state)
        if wire == 'header-envelope':
            assert state.pop('docs') == {'EN': 'Export format'}
        version_key, observation_key = _TYPED_CHECKPOINT_KEYS.get(wire, ('version', 'observed'))
        assert state[version_key] == 4
        state = state[observation_key]
        assert set(state) == {member.name for member in fields(snapshot)}
    elif wire in _VERSIONED_CHECKPOINTS:
        version, state = state
        assert version == 4
    elif wire == 'envelope':
        assert state['version'] == 4
        state = state['values']
    elif wire in _SIBLING_CHECKPOINTS:
        object.__setattr__(snapshot, 'previous', state['previous'])
        state = state['observed']
        assert set(state) == {member.name for member in fields(snapshot)}
    elif wire in ('nested-positional', 'prefixed'):
        assert state[0] == 4
        state = state[1] if wire == 'nested-positional' else state[1:]
        assert len(state) == len(fields(snapshot))
    if wire in ('mapping', *_VERSIONED_CHECKPOINTS, *_SIBLING_CHECKPOINTS):
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, state[member.name])
    else:
        if wire == 'record':
            assert isinstance(state, _CheckpointWire)
        if wire == 'trailer':
            assert state[-1] == 4
        if wire == 'filtered-copy':
            *state, labels = state
            assert labels == {'EN': 'Processed records', 'RU': 'Обработанные записи'}
            assert len(state) == len(fields(snapshot))
        if wire == 'redacted' and type(state[-1]) is dict:
            *state, notes = state
            object.__setattr__(snapshot, 'docs', notes)
        for member, value in zip(fields(snapshot), state):
            object.__setattr__(snapshot, member.name, value)


@pytest.mark.parametrize('wire', [
    'positional', 'trailer', 'record', 'list', 'mapping', 'metadata', 'astuple', 'deepcopy', 'deque', 'redacted',
    'envelope', 'filtered-copy', 'nested-positional', 'prefixed', *_SIBLING_CHECKPOINTS, *_VERSIONED_CHECKPOINTS,
])
def test_archive_schema_uses_persisted_fields(wire: str, monkeypatch: pytest.MonkeyPatch) -> None:
    published = {'EN': 'Approved observation'}

    def save(snapshot: Progress) -> object:
        if wire in (*_COPIED_CHECKPOINTS, 'redacted'):
            return _copied_checkpoint(snapshot, wire, published)
        if wire in ('mapping', *_VERSIONED_CHECKPOINTS, *_SIBLING_CHECKPOINTS):
            return _named_checkpoint(snapshot, wire, published)
        schema = fields(snapshot)
        if wire == 'filtered-copy':
            columns = [value for member, value in zip(schema, astuple(snapshot)) if member.init]
            return (*columns, {'EN': 'Processed records', 'RU': 'Обработанные записи'})
        values = tuple(getattr(snapshot, member.name) for member in schema if member.init)
        if wire in ('envelope', 'trailer'):
            return (*values, 4) if wire == 'trailer' else {'version': 4, 'docs': {'format': 'checkpoint record'}, 'values': values}
        if wire == 'list':
            return _CheckpointList(values)
        return _CheckpointWire(*values) if wire == 'record' else values

    def restore(snapshot: Progress, state: Any) -> None:
        _restore_checkpoint(snapshot, wire, state)

    name = 'CheckpointProgress'
    namespace = {'__module__': __name__, '__getstate__': save, '__setstate__': restore}
    added = [('captions', Dict[str, object]), ('ticket', int)]
    historical_fields = [(member.name, member.type) for member in fields(Progress) if member.init] + added
    captions: Dict[str, object] = {'EN': 'Remote label', 'RU': 'Label translation'}
    if wire == 'metadata':
        captions = {'benchmark': 'Display subsystem', 'docs': captions}
    arguments = ('multi_core', 'warmup', 1, 0.237, 0., 1., 0, captions, 13)
    legacy = make_dataclass(name, historical_fields, namespace=namespace, frozen=True)
    protocols = range(pickle.HIGHEST_PROTOCOL + 1)
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], name, legacy, raising=False)
        previous_archives = [pickle.dumps(legacy(*arguments), protocol=protocol) for protocol in protocols]

    model = make_dataclass(name, added, bases=(Progress,), namespace=namespace, frozen=True)
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model(*arguments)
    original.docs['EN'] = 'Persisted observation'
    catalog = benchset.BENCHMARKS_DOCS[original.benchmark]
    if wire in (*_COPIED_CHECKPOINTS, 'versioned', 'overlay-record', 'userlist-envelope', *_MAPPING_ENVELOPES):
        _restore_live_checkpoint(model, original, arguments)
    if wire == 'filtered-copy':
        _restore_checkpoint_with_stale_label_identity(model, original)
    for protocol, old in zip(protocols, previous_archives):
        current = pickle.dumps(original, protocol=protocol)
        for archive in (old, current):
            restored = pickle.loads(archive)
            assert restored.captions == original.captions
            assert restored.ticket == original.ticket
            assert restored.fraction == (0.2 if wire == 'normalized' else original.fraction)
            expected = catalog
            if archive is current:
                if wire in (*_COPIED_CHECKPOINTS, *_MAPPING_ENVELOPES, 'versioned', 'normalized',
                            'overlay-record', 'userlist-envelope', 'siblings', 'siblings-equal'):
                    expected = original.docs
                elif wire in ('redacted', 'named-approved'):
                    expected = published
            assert restored.docs == expected


@pytest.mark.parametrize('count', [6, 7, 8])
def test_named_record_in_a_checkpoint_history(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    history = [asdict(Progress('multi_core', 'warmup', 1, 0., 0., 1., index)) for index in range(count - 1)]

    def save(snapshot: Progress) -> object:
        return {'version': 4, 'observations': [asdict(snapshot), *history]}

    def restore(snapshot: Progress, archive: Dict[str, Any]) -> None:
        assert archive['version'] == 4
        active, *previous = archive['observations']
        assert previous == history
        assert set(active) == {member.name for member in fields(snapshot)}
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, active[member.name])

    name = 'HistoricalProgress'
    model = make_dataclass(name, [], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 50)
    snapshot.docs['EN'] = 'Observation at this point'
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert asdict(pickle.loads(pickle.dumps(snapshot, protocol=protocol))) == asdict(snapshot)


def _restore_live_checkpoint(model: Any, original: Progress, arguments: Tuple[Any, ...]) -> None:
    later = model(*arguments[:-1], 14)
    later.docs.update(original.docs)
    states = [(item, item.__getstate__()) for item in (original, later)]  # type: ignore[union-attr]
    for item, state in states:
        manual: Any = object.__new__(model)
        manual.__setstate__(state)
        assert asdict(manual) == asdict(item)


def _restore_checkpoint_with_stale_label_identity(model: Any, original: Progress) -> None:
    state = cast(Tuple[object, ...], original.__getstate__())  # type: ignore[attr-defined]
    labels = state[-1]
    recorded_docs = original.docs
    object.__setattr__(original, 'docs', labels)
    assert original.docs is labels
    object.__setattr__(original, 'docs', recorded_docs)
    manual: Any = object.__new__(model)
    manual.__setstate__(state)
    assert manual.ticket == state[-2]
    assert manual.docs == benchset.BENCHMARKS_DOCS[original.benchmark]


@pytest.mark.parametrize('nested', [False, True])
@pytest.mark.parametrize('frame_access', ['normal', 'blocked', 'restricted'])
def test_full_named_state_can_outlive_the_snapshot(nested: bool, frame_access: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(_depth: int) -> None:
        raise PermissionError('Frame inspection is disabled')

    if frame_access == 'blocked':
        monkeypatch.setattr(models, 'sys', SimpleNamespace(_getframe=blocked))
    elif frame_access == 'restricted':
        monkeypatch.setattr(models, '_archive_frame', lambda _: _RestrictedFrame())

    def save(snapshot: Progress) -> Dict[str, object]:
        record = asdict(snapshot)
        if not nested:
            return record
        envelope = {'version': 4, 'observed': record}
        envelope['parent'] = envelope
        return envelope

    def restore(snapshot: Progress, state: Dict[str, Any]) -> None:
        record = state['observed'] if nested else state
        assert set(record) == {member.name for member in fields(snapshot)}
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, record[member.name])

    name = 'DetachedStateProgress'
    model = make_dataclass(name, [('source', str)], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    snapshot.docs['EN'] = 'Detached observation'
    contents = asdict(snapshot)
    wire = snapshot.__getstate__()
    archive = pickle.dumps(snapshot)
    source = weakref.ref(snapshot)
    del snapshot
    gc.collect()
    assert source() is None

    restored: Any = object.__new__(model)
    restored.__setstate__(wire)
    assert asdict(restored) == contents
    assert asdict(pickle.loads(archive)) == contents


@pytest.mark.parametrize('wire_format', ['dict', 'pairs', 'numbered'])
@pytest.mark.parametrize('distinct_reference', [False, True])
def test_declared_checkpoint_fields_are_not_nested_archive_records(
    wire_format: str, distinct_reference: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    published = {'EN': 'Approved observation', 'RU': 'Утверждённое описание'}

    def save(snapshot: Progress) -> object:
        state = vars(snapshot)
        record = {name: state[name] for name in ('benchmark', 'channel', 'reference_snapshot')}
        record['docs'] = published.copy()
        if wire_format == 'dict':
            return record
        pairs = list(record.items())
        return [(4, pairs)] if wire_format == 'numbered' else pairs

    def restore(snapshot: Progress, state: Any) -> None:
        if wire_format == 'numbered':
            state = dict(state)[4]
        record = dict(state)
        for member in fields(snapshot):
            if member.name in record:
                object.__setattr__(snapshot, member.name, record[member.name])

    name = 'ProgressWithReferenceSnapshot'
    model = make_dataclass(name, [('channel', str), ('reference_snapshot', dict)], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    arguments = ('multi_core', 'warmup', 1, 0.3, 0., 1., 9)
    reference = asdict(Progress(*arguments))
    reference.pop('docs')
    if distinct_reference:
        reference['iterations'] = 2
    snapshot = model(*arguments, 'remote', reference)
    snapshot.docs['EN'] = 'Private observation'
    wire = snapshot.__getstate__()
    archives = [pickle.dumps(snapshot, protocol=version) for version in range(pickle.HIGHEST_PROTOCOL + 1)]
    source = weakref.ref(snapshot)
    del snapshot
    gc.collect()
    assert source() is None

    direct: Any = object.__new__(model)
    direct.__setstate__(wire)
    for restored in (direct, *map(pickle.loads, archives)):
        assert restored.channel == 'remote'
        assert restored.reference_snapshot == reference
        assert restored.docs == published


@pytest.mark.parametrize('generated', [False, True])
def test_nested_named_archive_matches_initialized_slots(generated: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if generated and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def save(snapshot: Progress) -> object:
        observed = {member.name: deepcopy(getattr(snapshot, member.name, 'missing')) for member in fields(snapshot)}
        return (4, observed, {**observed, 'ticket': 3})

    def restore(snapshot: Progress, state: Tuple[int, Dict[str, object], object]) -> None:
        _, observed, previous = state
        assert previous != observed
        assert set(observed) == {member.name for member in fields(snapshot)}
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, observed[member.name])

    name = 'SlottedNamedProgress'
    base = Progress if generated else type('CheckpointSlots', (Progress,), {'__slots__': ('ticket', 'label')})
    options: Dict[str, Any] = {'slots': True} if generated else {}
    model = make_dataclass(name, [('ticket', int), ('label', str, dataclass_field(init=False))],
                           bases=(base,), frozen=True, **options,
                           namespace={'__module__': __name__})
    monkeypatch.setattr(model, '__getstate__', save, raising=False)
    monkeypatch.setattr(model, '__setstate__', restore, raising=False)
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 23)
    original.docs['EN'] = 'Observation kept beside an earlier ticket'
    restored = pickle.loads(pickle.dumps(original))
    assert (restored.label, restored.ticket, restored.docs) == ('missing', 23, original.docs)


class _UnreachableMetadata(Mapping[str, str]):
    def __init__(self, source: str) -> None:
        self.source = source

    def __getitem__(self, _key: str) -> str:
        raise ConnectionError('Metadata is available only at its original source')

    def __iter__(self) -> Iterator[str]:
        raise ConnectionError('Metadata is available only at its original source')

    def __len__(self) -> int:
        raise ConnectionError('Metadata is available only at its original source')


def test_archive_does_not_read_opaque_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    def save(snapshot: Progress) -> Dict[str, object]:
        return vars(snapshot).copy()

    def restore(snapshot: Progress, state: Dict[str, object]) -> None:
        vars(snapshot).update(state)

    name = 'DetachedProgress'
    model = make_dataclass(name, [('metadata', _UnreachableMetadata)], bases=(Progress,), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': save, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, _UnreachableMetadata('remote'))
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(original, protocol=protocol))
        assert restored.metadata.source == 'remote'
        assert restored.docs == benchset.BENCHMARKS_DOCS[original.benchmark]


@pytest.mark.parametrize('restricted', ['sys._getframe', 'f_code'])
def test_snapshot_records_under_restricted_frame_audit(restricted: str) -> None:
    program = '''
from dataclasses import asdict
import sys
from benchset import BENCHMARKS_DOCS, BenchmarkResult, Progress

def audit(event, operands):
    if sys.argv[1] == event or (sys.argv[1] == 'f_code' and event == 'object.__getattr__' and operands[1] == 'f_code'):
        raise RuntimeError('Frame access disabled by the host')

sys.addaudithook(audit)
for snapshot in (BenchmarkResult('memory_latency'), Progress('multi_core', 'warmup', 1, 0., 0., 1., 0)):
    assert asdict(snapshot)['docs'] == BENCHMARKS_DOCS[snapshot.benchmark]
'''
    result = subprocess.run([sys.executable, '-c', program, restricted], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_snapshot_archives_under_restricted_frame_audit() -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')
    program = '''
from dataclasses import astuple, dataclass, fields
import pickle
import sys
from benchset import BENCHMARKS_DOCS, Progress

@dataclass(frozen=True, slots=True)
class OrdinaryProgress(Progress):
    origin: str

@dataclass(frozen=True, slots=True)
class LookupProgress(Progress):
    origin: str
    def __getattribute__(self, name):
        return object.__getattribute__(self, name)

@dataclass(frozen=True, slots=True)
class CopiedProgress(Progress):
    origin: str
    def __getstate__(self):
        return astuple(self)
    def __setstate__(self, state):
        for field, value in zip(fields(self), state):
            object.__setattr__(self, field.name, value)

@dataclass(frozen=True, slots=True)
class ForeignState:
    origin: str = 'remote'

@dataclass(frozen=True)
class ForeignProgress(ForeignState, Progress):
    def __getstate__(self):
        return super().__getstate__()

items = [model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
         for model in (OrdinaryProgress, LookupProgress, CopiedProgress, ForeignProgress)]
for item in items:
    item.docs['EN'] = 'Saved observation'

def audit(event, operands):
    if event == 'object.__getattr__' and operands[1] == 'f_code':
        raise PermissionError('Frame metadata is restricted')

sys.addaudithook(audit)
for item in items:
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(item, protocol=protocol))
        assert restored.origin == item.origin
        expected = item.docs if type(item) in (OrdinaryProgress, CopiedProgress) else BENCHMARKS_DOCS[item.benchmark]
        assert restored.docs == expected
'''
    result = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_named_archive_can_choose_its_own_schema_with_slotted_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def restore(snapshot: Progress, state: Dict[str, object]) -> None:
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, state[member.name])

    name = 'NamedMixedArchiveProgress'
    model = make_dataclass(name, [], bases=(_ForeignSlottedState, Progress), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': asdict, '__setstate__': restore})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, label='remote')
    original.docs['EN'] = 'Stored observation'
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert asdict(pickle.loads(pickle.dumps(original, protocol=protocol))) == asdict(original)


def test_snapshot_pickle_uses_current_inherited_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass(frozen=True)
    class OriginProgress(Progress):
        origin: str

        def __getstate__(self) -> Dict[str, object]:
            return vars(self).copy()

        def __setstate__(self, state: Dict[str, object]) -> None:
            vars(self).update(state)

    name = 'PublishedProgress'
    model = type(name, (OriginProgress,), {'__module__': __name__})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    arguments = ('multi_core', 'warmup', 1, 0., 0., 1., 0, 'private origin')
    initial = model(*arguments)
    assert pickle.loads(pickle.dumps(initial)).origin == 'private origin'
    old_reader = weakref.WeakMethod(initial.__setstate__)
    assert old_reader() is not None
    OriginProgress(*arguments)
    assert initial.__setstate__ == old_reader()

    def publish(item: OriginProgress) -> Dict[str, object]:
        return {**vars(item), 'origin': 'published origin'}

    def validate(item: OriginProgress, state: Dict[str, object]) -> None:
        assert state['origin'] == 'published origin'
        vars(item).update({**state, 'origin': 'validated origin'})

    type.__setattr__(OriginProgress, '__getstate__', publish)
    type.__setattr__(OriginProgress, '__setstate__', validate)
    gc.collect()
    assert old_reader() is None
    archive = pickle.dumps(initial)
    assert b'private origin' not in archive
    assert pickle.loads(archive).origin == 'validated origin'

    monkeypatch.delattr(OriginProgress, '__setstate__')
    assert not hasattr(initial, '__setstate__')
    assert pickle.loads(pickle.dumps(initial)).origin == 'published origin'


def test_weak_archive_callbacks_follow_their_actual_mro_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    class Loader:
        def __setstate__(self, state: Dict[str, object]) -> None:
            for member in fields(self):  # type: ignore[arg-type]
                object.__setattr__(self, member.name, state[member.name])
            object.__setattr__(self, 'loader', 'default')

    class TaggedLoader(Loader):
        def __setstate__(self, state: Dict[str, object]) -> None:
            super().__setstate__(state)
            object.__setattr__(self, 'loader', 'tagged')

    name = 'ObservationWithLoader'
    ordinary = make_dataclass(name, [], bases=(Progress, Loader), frozen=True,
                              namespace={'__module__': __name__, '__getstate__': asdict})
    tagged_name = 'TaggedObservationWithLoader'
    tagged = type(tagged_name, (ordinary, TaggedLoader), {'__module__': __name__})
    for model in (ordinary, tagged):
        monkeypatch.setattr(sys.modules[__name__], model.__name__, model, raising=False)
    original = ordinary('single_core', 'warmup', 1, 0., 0., 1., 0)
    alternate = tagged('multi_core', 'warmup', 1, 0., 0., 1., 0)
    first = weakref.WeakMethod(original.__setstate__)
    other = weakref.WeakMethod(alternate.__setstate__)
    assert pickle.loads(pickle.dumps(alternate)).loader == 'tagged'
    assert pickle.loads(pickle.dumps(original)).loader == 'default'
    assert first() == original.__setstate__
    assert other() == alternate.__setstate__


@pytest.mark.parametrize('constructor_replay', [False, True])
def test_concurrent_snapshot_setup_publishes_one_adapter(
    constructor_replay: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass(frozen=True)
    class Parent(Progress):
        channel: str

        def __getstate__(self) -> Dict[str, object]:
            return asdict(self)

        def __setstate__(self, record: Dict[str, object]) -> None:
            vars(self).update(record)

    child = type('ConcurrentArchiveProgress', (Parent,), {})
    if not constructor_replay:
        # Register the reader late so both threads can see it before either adapts it.
        monkeypatch.setattr(Parent, '__setstate__', Parent.__setstate__)
    arguments = ('multi_core', 'warmup', 1, 0., 0., 1., 0, 'remote')
    stored_note = {'EN': 'Threaded observation'}
    waiting, published = Event(), Event()
    owner = get_ident()

    def create() -> Parent:
        if constructor_replay:
            return child(*arguments, docs=stored_note)
        snapshot = child(*arguments)
        snapshot.__setstate__({'channel': 'loaded'})
        return snapshot

    container: object
    if constructor_replay:
        container, attribute = models, '_needs_docs_adapter'
    else:
        container, attribute = models._DocumentedSnapshot, '_stock_reduction'
    predicate: Callable[..., bool] = getattr(container, attribute)

    def hold_first_construction(*args: object) -> bool:
        if get_ident() != owner:
            waiting.set()
            assert published.wait(timeout=5)
        return predicate(*args)

    monkeypatch.setattr(container, attribute, hold_first_construction if constructor_replay else staticmethod(hold_first_construction))
    adapter_name = '__init__' if constructor_replay else '__setstate__'
    adapter_owner = child if constructor_replay else Parent
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(create)
        try:
            assert waiting.wait(timeout=5)
            current = create()
            adapter = vars(adapter_owner)[adapter_name]
        finally:
            published.set()
        earlier = first.result(timeout=5)
    assert vars(adapter_owner)[adapter_name] is adapter
    if constructor_replay:
        assert earlier.docs == current.docs == stored_note
    else:
        assert earlier.channel == current.channel == 'loaded'


@pytest.mark.parametrize('change', ['replace', 'edit', 'trim', 'omit-docs', 'no-frame-metadata', 'replace-getter'])
def test_snapshot_archive_does_not_add_docs_to_modified_stock_state(change: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')
    if change == 'no-frame-metadata':
        monkeypatch.setattr(models, '_archive_frame', lambda _: _RestrictedFrame())

    def lookup(snapshot: Progress, name: str) -> Any:
        getter = object.__getattribute__(snapshot, name)
        if name != '__getstate__':
            return getter
        if change == 'no-frame-metadata':
            return getter
        if change == 'replace-getter':
            type.__setattr__(type(snapshot), '__getstate__', asdict)
            return getter

        def redact() -> object:
            state = getter()
            if change == 'omit-docs':
                for index, member in enumerate(fields(snapshot)):
                    if member.name == 'docs':
                        state.pop(index)
                        break
                return state
            if change == 'replace':
                return (*state[:-1], 'published origin')
            if change == 'trim':
                state.pop()
            else:
                state[-1] = 'published origin'
            return state

        return redact

    name = 'LookupRedactedProgress'
    model = make_dataclass(name, [('origin', str)], bases=(Progress,), frozen=True, slots=True,
                           namespace={'__module__': __name__, '__getattribute__': lookup})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    original = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'private origin')
    original.docs['RU'] = 'Private archived comment'
    stock_getter = vars(model)['__getstate__']
    keeps_origin = change in ('omit-docs', 'no-frame-metadata', 'replace-getter')
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        monkeypatch.setattr(model, '__getstate__', stock_getter)
        archive = pickle.dumps(original, protocol=protocol)
        assert b'Private archived comment' not in archive
        assert (b'private origin' in archive) is keeps_origin
        restored = pickle.loads(archive)
        assert restored.benchmark == original.benchmark
        assert restored.docs == benchset.BENCHMARKS_DOCS[original.benchmark]
        if change != 'trim':
            assert restored.origin == ('private origin' if keeps_origin else 'published origin')


def test_legacy_positional_archive_uses_the_effective_mixin_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    setter = _ForeignSlottedState.__setstate__  # type: ignore[attr-defined]
    original = _MixedSlottedProgress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'saved label', 'saved source')
    archived = [getattr(original, member.name) for member in fields(original) if member.name != 'docs']
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        with monkeypatch.context() as patch:
            patch.setattr(_MixedSlottedProgress, '__getstate__', lambda _event: archived)
            patch.setattr(_MixedSlottedProgress, '__reduce_ex__', object.__reduce_ex__)
            stored = pickle.dumps(original, protocol=protocol)
        assert asdict(pickle.loads(stored)) == asdict(original)
    assert _ForeignSlottedState.__setstate__ is setter  # type: ignore[attr-defined]


@pytest.mark.parametrize('base_snapshot', [
    BenchmarkResult('memory_latency'), Progress('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8),
])
@pytest.mark.parametrize('mode', ['direct', 'legacy pickle', 'current pickle', 'cold pickle'])
@pytest.mark.parametrize('cooperative', [False, True])
def test_slotted_docs_preserve_consumer_class_hooks(
    base_snapshot: Union[BenchmarkResult, Progress], mode: str, cooperative: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    class ProtectSlots(type):
        def __setattr__(cls, name: str, value: object) -> None:
            if isinstance(vars(cls).get(name), MemberDescriptorType):
                raise TypeError(f'cannot overwrite slot {name}')
            super().__setattr__(name, value)

    class ConsumerRegistration(metaclass=ProtectSlots):
        registered: bool

        def __init_subclass__(cls) -> None:
            cls.registered = True
            if cooperative:
                super().__init_subclass__()

    def declare_snapshot() -> type:
        model = make_dataclass('RegisteredSnapshot', [('sequence', int, 7)],
                               bases=(ConsumerRegistration, type(base_snapshot)),
                               namespace={'__module__': __name__}, frozen=True, slots=True)
        monkeypatch.setattr(sys.modules[__name__], model.__name__, model, raising=False)
        return model

    snapshot_type = declare_snapshot()
    expected = dict(benchset.BENCHMARKS_DOCS[base_snapshot.benchmark])
    init_fields = {member.name: getattr(base_snapshot, member.name) for member in fields(base_snapshot) if member.init}
    snapshot: Any
    if mode == 'legacy pickle':
        class ArchivedSnapshot:
            def __reduce__(self) -> Tuple[Callable[..., object], Tuple[type], List[object]]:
                # Use the old positional state and allocate without the consumer's initializer.
                return object.__new__, (snapshot_type,), [*init_fields.values(), 23]

        snapshot = pickle.loads(pickle.dumps(ArchivedSnapshot(), protocol=0))
    else:
        snapshot = snapshot_type(**init_fields, sequence=23)
        if mode == 'current pickle':
            snapshot = pickle.loads(pickle.dumps(snapshot, protocol=pickle.HIGHEST_PROTOCOL))
        elif mode == 'cold pickle':
            snapshot.docs['EN'] = expected['EN'] = 'Archived workload'
            data = pickle.dumps(snapshot, protocol=0)
            declare_snapshot()
            snapshot = pickle.loads(data)
    assert snapshot.registered
    assert snapshot.sequence == 23
    assert snapshot.docs == expected
    assert asdict(snapshot)['docs'] == expected


@pytest.mark.parametrize('slots', [False, True])
def test_dataclass_preserves_an_explicit_docs_override(slots: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    event: type
    if slots:
        event = _CustomDocsProgress
    else:
        name = 'ConsumerDocsProgress'
        event = make_dataclass(name, [('docs', Dict[str, str], dataclass_field(default_factory=dict)), ('tag', str, 'custom')],
                               bases=(Progress,), frozen=True, namespace={'__module__': __name__})
        monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, {'EN': 'Custom'}, 'consumer')
    assert tuple(member.name for member in fields(snapshot))[-2:] == ('docs', 'tag')
    assert snapshot.docs == {'EN': 'Custom'}
    assert snapshot.tag == 'consumer'
    assert asdict(pickle.loads(pickle.dumps(snapshot))) == asdict(snapshot)


@pytest.mark.parametrize('slots', [False, True])
@pytest.mark.parametrize('docs', [{'EN': 'Consumer notes'}, None])
def test_consumer_dataclass_can_require_its_own_docs_field(slots: bool, docs: Optional[Dict[str, str]]) -> None:
    extra_options: Dict[str, Any] = {}
    if slots:
        if sys.version_info < (3, 10):
            pytest.skip('dataclass slots require Python 3.10 or newer')
        extra_options['slots'] = True

    event = make_dataclass('ConsumerEvent', [('docs', Optional[Dict[str, str]]), ('source', str)], bases=(Progress,),
                           frozen=True, **extra_options)
    if not slots:
        assert not hasattr(event, 'docs')
    draft: Any = object.__new__(event)
    object.__setattr__(draft, 'benchmark', 'multi_core')
    with pytest.raises(AttributeError, match='docs'):
        _ = draft.docs
    args = ('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    with pytest.raises(TypeError, match='docs'):
        event(*args, source='consumer')
    snapshot = event(*args, docs=docs, source='consumer')
    assert snapshot.docs is docs
    assert asdict(snapshot)['docs'] == docs
    cast(Any, Progress).__setattr__(snapshot, name='docs', value={'EN': 'Published notes'})
    assert snapshot.docs == {'EN': 'Published notes'}
    cast(Any, Progress).__delattr__(snapshot, name='docs')
    assert not hasattr(snapshot, 'docs')


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
@pytest.mark.parametrize('provider', ['attribute', 'generated_parent', 'mixin', 'late_property'])
def test_plain_subclass_can_mutate_its_own_docs(base: type, provider: str) -> None:
    @dataclass(frozen=True, init=False)
    class Notes:
        @property
        def docs(self) -> str:
            return vars(self).get('note', 'Queued')

        @docs.setter
        def docs(self, value: str) -> None:
            vars(self)['note'] = value

        @docs.deleter
        def docs(self) -> None:
            del vars(self)['note']

    if provider == 'attribute':
        model = type('ReviewSnapshot', (base,), {'docs': 'Queued'})
    elif provider == 'generated_parent':
        parent = make_dataclass('TransportSnapshot', [('sender', str, 'remote')], bases=(base,), frozen=True)
        model = type('ReviewSnapshot', (parent,), {'docs': vars(Notes)['docs']})
    elif provider == 'mixin':
        model = type('ReviewSnapshot', (Notes, base), {})
    else:
        model = type('ReviewSnapshot', (base,), {})
        cast(Any, model).docs = vars(Notes)['docs']

    args = ('single_core', 'warmup', 1, 0., 0., 1., 0) if base is Progress else ('single_core',)
    observed: Any = model(*args)
    assert observed.docs == 'Queued'
    observed.docs = 'Reviewed'
    assert observed.docs == 'Reviewed'
    del observed.docs
    assert observed.docs == 'Queued'
    with pytest.raises(FrozenInstanceError, match='benchmark'):
        observed.benchmark = 'multi_core'
    with pytest.raises(FrozenInstanceError, match='benchmark'):
        del observed.benchmark
    with pytest.raises(TypeError):
        observed.__setattr__(None, 'attribute names must be strings')


def test_catalog_docs_stay_frozen_when_inherited() -> None:
    class Observed(Progress):
        pass

    args = ('single_core', 'warmup', 1, 0., 0., 1., 0)
    for snapshot in (Progress(*args), Observed(*args)):
        with pytest.raises(FrozenInstanceError, match='docs'):
            snapshot.__setattr__('docs', {})
        with pytest.raises(FrozenInstanceError, match='docs'):
            snapshot.__delattr__('docs')
        assert snapshot.docs == benchset.BENCHMARKS_DOCS['single_core']


@pytest.mark.parametrize('builtin', [False, True])
def test_snapshot_preparation_preserves_a_consumer_mutator(builtin: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass(frozen=True, init=False)
    class Consumer:
        source: str

    @dataclass(frozen=True)
    class Observation(Progress, Consumer):
        pass

    mutator = object.__setattr__ if builtin else Consumer.__setattr__
    monkeypatch.setattr(Observation, '__setattr__', mutator)
    item = Observation('worker', 'single_core', 'warmup', 1, 0., 0., 1., 0)  # type: ignore[call-arg,arg-type]
    assert vars(Observation)['__setattr__'] is mutator
    assert item.source == 'worker'
    assert item.docs == benchset.BENCHMARKS_DOCS['single_core']
    if builtin:
        item.__setattr__('source', 'updated')
        assert item.source == 'updated'
    else:
        with pytest.raises(FrozenInstanceError, match='source'):
            item.__setattr__('source', 'updated')


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
@pytest.mark.parametrize('declaration', ['direct', 'dataclass_mixin', 'registry', 'late', 'late_parent'])
@pytest.mark.parametrize('ordered', [False, True])
def test_plain_subclass_owns_its_annotated_docs(
    base: type, declaration: str, ordered: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass(frozen=True, init=False)
    class Source:
        origin: str = 'worker'

    registered: List[type] = []

    class Registry:
        def __init_subclass__(cls) -> None:
            registered.append(cls)

    parent = anchor = base
    if declaration == 'late_parent':
        anchor = make_dataclass('Carrier', [('origin', str, 'worker')], bases=(base,), frozen=True)
        parent = make_dataclass('Intermediate', [], bases=(anchor,), frozen=True)

    def initialize(snapshot: Any, *args: object) -> None:
        cast(Any, parent).__init__(snapshot, *args)
        snapshot.docs = None

    name = 'AnnotatedSnapshot'
    annotations = OrderedDict([('docs', Optional[str])]) if ordered else {'docs': Optional[str]}
    mixins = {'dataclass_mixin': (Source,), 'registry': (Registry,)}.get(declaration, ())
    namespace: Dict[str, object] = {'__module__': __name__, '__init__': initialize}
    if declaration not in ('late', 'late_parent'):
        namespace['__annotations__'] = annotations
    model = type(name, (*mixins, parent), namespace)
    if declaration == 'late':
        model.__annotations__ = annotations
    if declaration == 'late_parent':
        anchor.__annotations__ = annotations
    if declaration == 'registry':
        assert registered == [model]
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    assert not hasattr(model, 'docs')
    assert 'docs' not in {member.name for member in fields(model)}
    args = ('single_core', 'warmup', 1, 0., 0., 1., 0) if base is Progress else ('single_core',)
    snapshot: Any = model(*args)
    assert snapshot.docs is None
    snapshot.docs = 'Recorded by the consumer'
    restored = pickle.loads(pickle.dumps(snapshot))
    assert restored.docs == 'Recorded by the consumer'
    assert 'docs' not in asdict(restored)
    del snapshot.docs
    assert not hasattr(snapshot, 'docs')


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
def test_schema_preparation_preserves_annotations_assigned_by_a_mixin(base: type) -> None:
    class AssignedAnnotations:
        def __init_subclass__(cls, **kwargs: object) -> None:
            cls.__annotations__ = {'source': str}
            super().__init_subclass__(**kwargs)

    model: type = dataclass(frozen=True)(type('ConsumerSnapshot', (AssignedAnnotations, base), {
        'source': 'worker', 'docs': property(lambda _snapshot: 'Consumer notes'),
    }))
    args = ('single_core', 'warmup', 1, 0., 0., 1., 0) if base is Progress else ('single_core',)
    snapshot: Any = model(*args, source='server')
    assert snapshot.docs == 'Consumer notes'
    record = asdict(snapshot)
    assert record['source'] == 'server'
    assert 'docs' not in record


@pytest.mark.skipif(sys.version_info < (3, 14), reason='deferred class annotations require Python 3.14')
def test_classifying_deferred_docs_leaves_annotation_expressions_unevaluated() -> None:
    calls: List[object] = []

    def annotation() -> type:
        calls.append('expression')
        return str

    class Deferred(Progress):
        docs: annotation()  # type: ignore[valid-type]

    class Conditional(Progress):
        enabled = True
        if enabled:
            docs: 'Unavailable'  # type: ignore[name-defined]

    class Inactive(Progress):
        if TYPE_CHECKING:
            docs: str  # type: ignore[assignment]
        tag: Literal['docs']

    def callback(format_code: int) -> Dict[str, type]:
        calls.append(format_code)
        return {'docs': str}

    opaque = type('OpaqueSnapshot', (Progress,), {})
    cast(Any, opaque).__annotate__ = callback
    inherited = type('OpaqueDescendant', (opaque,), {})
    assert all('docs' not in {member.name for member in fields(model)} for model in (Deferred, Conditional))
    assert all('docs' in {member.name for member in fields(model)} for model in (Inactive, inherited))
    assert calls == []


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
@pytest.mark.parametrize('slots', [False, True])
@pytest.mark.parametrize('early_schema', [False, True])
def test_late_consumer_docs_property_stays_out_of_snapshot_records(
    base: type, slots: bool, early_schema: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def get_docs(snapshot: object) -> str:
        return vars(snapshot).get('private_note', 'Draft')

    def set_docs(snapshot: object, value: str) -> None:
        if type(value) is not str:
            raise TypeError('Private notes require text')
        vars(snapshot)['private_note'] = value

    name = 'PrivateSnapshot'
    namespace = {'__module__': __name__}
    if slots:
        model = make_dataclass(name, [('source', str, 'worker')], bases=(base,), frozen=True, slots=True,
                               namespace=namespace)  # type: ignore[call-arg]
    else:
        model = type(name, (base,), namespace)
    cast(Any, model).docs = property(get_docs, set_docs)
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    assert 'docs' not in {member.name for member in fields(model)}
    if early_schema:
        names = cast(Any, model).__get_pydantic_core_schema__(model, lambda cls: [member.name for member in fields(cls)])
        assert 'docs' not in names
    args = ('single_core', 'warmup', 1, 0., 0., 1., 0) if base is Progress else ('single_core',)
    snapshot: Any = model(*args)
    assert snapshot.docs == 'Draft'
    record = asdict(snapshot)
    assert 'docs' not in record
    restored = pickle.loads(pickle.dumps(snapshot))
    assert asdict(restored) == record
    assert restored.docs == 'Draft'
    object.__setattr__(restored, 'docs', 'Published')
    assert restored.docs == 'Published'


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
@pytest.mark.parametrize('protocol', range(pickle.HIGHEST_PROTOCOL + 1))
@pytest.mark.skipif(sys.version_info < (3, 10), reason='dataclass slots require Python 3.10 or newer')
def test_slot_archive_does_not_overwrite_a_later_consumer_property(
    base: type, protocol: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client can replace docs after saving a slotted record.

    Read both the raw state and the pickle after installing the property.
    Neither the saved translations nor omitted measurement columns may
    displace the client's trailing source field.
    """
    def set_docs(_snapshot: object, value: str) -> None:
        if type(value) is not str:
            raise TypeError('Notes require text')

    name = 'StoredSnapshot'
    model = make_dataclass(name, [('source', str, 'worker')], bases=(base,), frozen=True, slots=True,
                           namespace={'__module__': __name__})  # type: ignore[call-arg]
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    args = ('single_core', 'warmup', 1, 0., 0., 1., 0) if base is Progress else ('single_core',)
    snapshot = model(*args)
    snapshot.docs['EN'] = 'Archived workload'
    data = pickle.dumps(snapshot, protocol=protocol)
    state = snapshot.__reduce_ex__(protocol)[2]
    cast(Any, model).docs = property(lambda _snapshot: 'Consumer note', set_docs)

    blank: Any = object.__new__(model)
    cast(Any, model).__setstate__(blank, state)
    restored = pickle.loads(data)
    for item in (blank, restored):
        assert item.benchmark == 'single_core'
        assert item.source == 'worker'
        assert item.docs == 'Consumer note'
        assert 'docs' not in asdict(item)


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
def test_pydantic_schema_hook_delegates_to_a_consumer_mixin(base: type) -> None:
    class WorkloadPolicy:
        @classmethod
        def __get_pydantic_core_schema__(cls, source: type, handler: Callable[[type], str]) -> Tuple[type, str]:
            return cls, handler(source)

    model = type('FilteredSnapshot', (base, WorkloadPolicy), {})
    delegated = cast(Any, model).__get_pydantic_core_schema__(model, lambda source: source.__name__)
    assert delegated == (model, 'FilteredSnapshot')


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
def test_pydantic_dataclasses_keep_saved_docs(base: type) -> None:
    pydantic = pytest.importorskip('pydantic', minversion='2.0')
    values: Dict[str, object] = {'benchmark': 'single_core'}
    if base is Progress:
        values.update(phase='warmup', workers=1, fraction=0., phase_elapsed_seconds=0.,
                      phase_duration_seconds=1., iterations=0)

    adapter = pydantic.TypeAdapter(base)
    snapshot = adapter.validate_python(values)
    assert snapshot.docs == benchset.BENCHMARKS_DOCS['single_core']
    saved = {'EN': 'Original workload', 'RU': 'Прежняя нагрузка'}
    snapshot.docs.update(saved)
    payload = adapter.dump_json(snapshot)
    assert json.loads(payload)['docs'] == saved
    assert adapter.validate_json(payload).docs == saved
    assert adapter.validate_python({**values, 'docs': {}}).docs == {}


def test_pydantic_dataclasses_keep_extra_and_positional_consumer_fields() -> None:
    pydantic = pytest.importorskip('pydantic', minversion='2.0')
    pydantic_dataclasses = import_module('pydantic.dataclasses')
    model = type('Checkpoint', (Progress,), {'__annotations__': {'tag': str}})
    extended = pydantic_dataclasses.dataclass(frozen=True, config=pydantic.ConfigDict(extra='allow'))(model)
    saved = {'EN': 'Original workload', 'RU': 'Прежняя нагрузка'}
    restored = extended('single_core', 'warmup', 1, 0., 0., 1., 0, 'first', docs=saved, source='station')
    assert (restored.docs, restored.tag, restored.source) == (saved, 'first', 'station')


def test_generated_parent_initializer_keeps_its_original_post_init_behavior() -> None:
    @dataclass(frozen=True)
    class StationProgress(Progress):
        station: str

    @dataclass(frozen=True, init=False)
    class RecordedProgress(StationProgress):
        label: InitVar[str] = ''

        def __post_init__(self, label: str) -> None:
            object.__setattr__(self, 'label', label)

    record = RecordedProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 'aisle')
    assert record.station == 'aisle'
    assert record.docs == benchset.BENCHMARKS_DOCS['multi_core']
    assert 'label' not in vars(record)
    record.__post_init__('operator note')
    assert vars(record)['label'] == 'operator note'


def test_consumer_initializer_resolves_docs_after_normalizing_benchmark_name() -> None:
    class CanonicalResult(BenchmarkResult):
        def __init__(self, supplied: str, docs: Optional[Dict[str, str]] = None) -> None:
            super().__init__(supplied, docs=docs)
            object.__setattr__(self, 'benchmark', supplied.casefold())

    @dataclass(frozen=True)
    class SampledProgress(Progress):
        origin: str

    class CanonicalProgress(SampledProgress):
        def __init__(self, supplied: str) -> None:
            super().__init__(supplied, 'warmup', 1, 0., 0., 1., 0, 'worker')
            object.__setattr__(self, 'benchmark', supplied.casefold())

    prepared = SampledProgress('multi_core', 'warmup', 1, 0., 0., 1., 0, 'worker')
    assert prepared.docs == benchset.BENCHMARKS_DOCS['multi_core']
    for snapshot in (CanonicalResult('MEMORY_LATENCY'), CanonicalProgress('MULTI_CORE')):
        assert asdict(snapshot)['docs'] == benchset.BENCHMARKS_DOCS[snapshot.benchmark]
    saved = {'EN': 'Historic workload', 'RU': 'Прежняя нагрузка'}
    assert CanonicalResult('MEMORY_LATENCY', docs=saved).docs == saved


@pytest.mark.parametrize('supplied', ['MEMORY_LATENCY', 'multi_core'])
@pytest.mark.parametrize('notes', ['inferred', 'edited', 'explicit', 'decoded'])
def test_initializer_can_read_docs_before_normalizing_the_benchmark(
    supplied: str, notes: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered = dict(benchset.BENCHMARKS_DOCS.get(supplied, {}))
    expected = registered.copy()
    if notes == 'inferred':
        expected = dict(benchset.BENCHMARKS_DOCS['memory_latency'])
    elif notes == 'edited':
        expected['EN'] = 'Operator observation'

    def normalize(snapshot: Union[BenchmarkResult, Progress]) -> None:
        assert asdict(snapshot)['docs'] == registered
        if notes == 'edited':
            snapshot.docs['EN'] = expected['EN']
        elif notes == 'explicit':
            object.__setattr__(snapshot, 'docs', snapshot.docs)
        elif notes == 'decoded':
            vars(snapshot)['docs'] = registered.copy()
        object.__setattr__(snapshot, 'benchmark', 'memory_latency')

    @dataclass(frozen=True)
    class AuditedResult(BenchmarkResult):
        def __post_init__(self) -> None:
            normalize(self)

    class AuditedProgress(Progress):
        def __init__(self, benchmark: str) -> None:
            super().__init__(benchmark, 'warmup', 1, 0., 0., 1., 0)
            normalize(self)

    result = AuditedResult(supplied)
    assert vars(result)['docs'] == expected
    for snapshot in (result, AuditedProgress(supplied)):
        assert snapshot.benchmark == 'memory_latency'
        assert snapshot.docs == expected
        assert type(snapshot.docs) is dict
        assert asdict(snapshot)['docs'] == expected
        assert snapshot.docs is vars(snapshot)['docs']

    AuditedProgress.__qualname__ = AuditedProgress.__name__
    monkeypatch.setattr(sys.modules[__name__], AuditedProgress.__name__, AuditedProgress, raising=False)
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        archived = pickle.dumps(AuditedProgress(supplied), protocol=protocol)
        restored = pickle.loads(archived)
        assert restored.benchmark == 'memory_latency'
        assert restored.docs == expected


def test_generated_snapshot_constructor_with_defaults_populates_documentation() -> None:
    model = make_dataclass('LatencySnapshot', [('benchmark', str, 'memory_latency')],
                           bases=(BenchmarkResult,), frozen=True)
    snapshot = model()
    assert vars(snapshot)['docs'] == benchset.BENCHMARKS_DOCS['memory_latency']


@pytest.mark.parametrize('decorated', [False, True])
def test_inherited_snapshot_initializer_keeps_its_signature_after_construction(decorated: bool) -> None:
    parent = make_dataclass('SampledProgress', [('station', str)], bases=(Progress,), frozen=True)
    model = type('InheritedProgress', (parent,), {})
    if decorated:
        model = dataclass(frozen=True, init=False)(model)
    initializer = signature(vars(parent)['__init__'])
    expected = initializer.replace(parameters=tuple(initializer.parameters.values())[1:])
    snapshot = model('single_core', 'warmup', 1, 0., 0., 1., 0, 'aisle')
    assert vars(snapshot)['docs'] == benchset.BENCHMARKS_DOCS['single_core']
    assert signature(model) == expected


@pytest.mark.parametrize('protocol', [0, 1])
@pytest.mark.parametrize('cooperative', [False, True])
@pytest.mark.parametrize('bind_options', [False, True])
def test_cold_plain_dataclass_restores_legacy_positional_archive(
    protocol: int, cooperative: bool, bind_options: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Registration:
        registered: bool

        def __init_subclass__(cls) -> None:
            cls.registered = True
            if cooperative:
                super().__init_subclass__()

    def restore(snapshot: Progress, values: Tuple[object, ...], *, checked: bool = False) -> None:
        assert checked is bind_options
        for member, value in zip(fields(snapshot), values):
            object.__setattr__(snapshot, member.name, value)

    name = 'StationProgressArchive'
    loader = partialmethod(restore, checked=True) if bind_options else restore
    model = make_dataclass(name, [('station', str)], bases=(Registration, Progress), frozen=True,
                           namespace={'__module__': __name__, '__getstate__': astuple, '__setstate__': loader})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)

    class StoredSnapshot:
        def __reduce__(self) -> Tuple[Callable[..., object], Tuple[type], Tuple[object, ...]]:
            values = ('single_core', 'warmup', 1, 0., 0., 1., 0, 'aisle 7')
            return object.__new__, (model,), values

    restored = pickle.loads(pickle.dumps(StoredSnapshot(), protocol=protocol))
    assert restored.registered
    assert restored.station == 'aisle 7'
    assert restored.docs == benchset.BENCHMARKS_DOCS['single_core']


@pytest.mark.parametrize('protocol', [0, 1])
def test_cold_dataclass_uses_inherited_mapping_loader_for_legacy_records(protocol: int, monkeypatch: pytest.MonkeyPatch) -> None:
    def restore(snapshot: Progress, values: Dict[str, object]) -> None:
        for member in fields(snapshot):
            object.__setattr__(snapshot, member.name, values[member.name])

    reader = make_dataclass('StationArchiveReader', [('station', str)], frozen=True,
                            namespace={'__getstate__': asdict, '__setstate__': restore})
    name = 'ForeignStationProgress'
    model = make_dataclass(name, [], bases=(reader, Progress), frozen=True, namespace={'__module__': __name__})
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    values = asdict(Progress('single_core', 'warmup', 1, 0., 0., 1., 0))
    del values['docs']
    values['station'] = 'aisle 7'

    class StoredSnapshot:
        def __reduce__(self) -> Tuple[Callable[..., object], Tuple[type], Dict[str, object]]:
            return object.__new__, (model,), values

    restored = pickle.loads(pickle.dumps(StoredSnapshot(), protocol=protocol))
    assert restored.station == 'aisle 7'
    assert restored.docs == benchset.BENCHMARKS_DOCS['single_core']


@pytest.mark.parametrize('protocol', [0, 1])
@pytest.mark.parametrize('by_type', [False, True])
@pytest.mark.parametrize('shape', ['named', 'positional', 'projected', 'text'])
@pytest.mark.parametrize('docs_state', ['legacy', 'translated', 'empty', 'default'])
def test_cold_dataclass_accepts_records_through_late_archive_reader(
    protocol: int, by_type: bool, shape: str, docs_state: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass(frozen=True)
    class CheckpointProgress(Progress):
        metadata: Dict[str, str]
        summary_cache: str = 'recomputed'

    def restore(snapshot: CheckpointProgress, state: object) -> None:
        members = fields(type(snapshot) if by_type else snapshot)
        if shape == 'text':
            record = json.loads(cast(str, state))
            for member in members:
                if member.name in record:
                    object.__setattr__(snapshot, member.name, record[member.name])
        elif shape == 'named':
            for member in members:
                object.__setattr__(snapshot, member.name, cast(Dict[str, object], state)[member.name])
        else:
            for member, value in zip(members, cast(Tuple[object, ...], state)):
                object.__setattr__(snapshot, member.name, value)

    name = CheckpointProgress.__name__
    CheckpointProgress.__qualname__ = name
    monkeypatch.setattr(sys.modules[__name__], name, CheckpointProgress, raising=False)
    monkeypatch.setattr(CheckpointProgress, '__setstate__', restore, raising=False)
    assert 'docs' in {member.name for member in fields(CheckpointProgress)}
    record = asdict(Progress('single_core', 'warmup', 1, 0., 0., 1., 0))
    expected = dict(benchset.BENCHMARKS_DOCS['single_core'])
    if docs_state == 'translated':
        expected = {'EN': 'Archived workload', 'RU': 'Сохранённая нагрузка'}
        record['docs'] = expected
    elif docs_state == 'empty':
        expected = {}
        record['docs'] = expected
    elif docs_state == 'default':
        record['docs'] = None
    else:
        del record['docs']
    record['metadata'] = {'worker': 'aisle 7'}
    if shape != 'projected':
        record['summary_cache'] = 'from archive'
    state = json.dumps(record) if shape == 'text' else record if shape == 'named' else tuple(record.values())

    class StoredSnapshot:
        def __reduce__(self) -> Tuple[Callable[..., object], Tuple[type], object]:
            return object.__new__, (CheckpointProgress,), state

    restored = pickle.loads(pickle.dumps(StoredSnapshot(), protocol=protocol))
    assert restored.metadata == {'worker': 'aisle 7'}
    assert restored.summary_cache == ('recomputed' if shape == 'projected' else 'from archive')
    assert restored.docs == expected


@pytest.mark.parametrize('protocol', [0, pickle.HIGHEST_PROTOCOL])
@pytest.mark.parametrize('matching_reader', [False, True])
def test_projected_positional_archive_retains_snapshot_docs(
    protocol: int, matching_reader: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = 'ProjectedCheckpoint'

    def declare_checkpoint() -> type:
        model = make_dataclass(name, [('station', str), ('summary_cache', str, 'recomputed')], bases=(Progress,),
                               frozen=True, namespace={'__module__': __name__})

        def save(snapshot: Progress) -> Tuple[object, ...]:
            return tuple(getattr(snapshot, member.name) for member in fields(snapshot) if member.name != 'summary_cache')

        def restore(snapshot: Progress, payload: Tuple[object, ...]) -> None:
            columns = (member for member in fields(snapshot) if not matching_reader or member.name != 'summary_cache')
            for member, value in zip(columns, payload):
                object.__setattr__(snapshot, member.name, value)

        monkeypatch.setattr(model, '__getstate__', save, raising=False)
        monkeypatch.setattr(model, '__setstate__', restore, raising=False)
        monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
        return model

    checkpoint = declare_checkpoint()('single_core', 'warmup', 1, 0., 0., 1., 0, 'aisle 7', 'discarded')
    saved = {'EN': 'Historical workload', 'RU': 'Сохранённая нагрузка'}
    checkpoint.docs.update(saved)
    archive = pickle.dumps(checkpoint, protocol=protocol)
    declare_checkpoint()
    restored = pickle.loads(archive)
    assert restored.station == 'aisle 7'
    assert restored.summary_cache == 'recomputed'
    assert restored.docs == saved


@pytest.mark.parametrize('protocol', range(pickle.HIGHEST_PROTOCOL + 1))
@pytest.mark.skipif(sys.version_info < (3, 10), reason='dataclass slots require Python 3.10 or newer')
def test_slotted_dataclass_keeps_stock_reader_over_inherited_mapping_loader(protocol: int, monkeypatch: pytest.MonkeyPatch) -> None:
    class MappingArchive:
        def __setstate__(self, state: Dict[str, object]) -> None:
            vars(self).update(state)

    name = 'SlottedStationArchive'
    model = make_dataclass(name, [('station', str)], bases=(Progress, MappingArchive),
                           namespace={'__module__': __name__}, frozen=True, slots=True)  # type: ignore[call-arg]
    monkeypatch.setattr(sys.modules[__name__], name, model, raising=False)
    snapshot = model('multi_core', 'warmup', 1, 0., 0., 1., 0, 'aisle 7')
    snapshot.docs['RU'] = 'Сохранённое описание'
    assert asdict(pickle.loads(pickle.dumps(snapshot, protocol=protocol))) == asdict(snapshot)


@pytest.mark.parametrize('package', ['msgspec', 'orjson'])
@pytest.mark.parametrize('slots', [False, True])
@pytest.mark.parametrize('post_init', [False, True])
def test_fast_json_serializers_only_export_snapshot_fields(package: str, slots: bool, post_init: bool) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    serializer = pytest.importorskip(package)
    encode = serializer.json.encode if package == 'msgspec' else serializer.dumps
    options: Dict[str, Any] = {'slots': True} if slots else {}
    if post_init:
        def normalize(snapshot: Progress) -> None:
            supplied = cast(str, asdict(snapshot)['benchmark'])
            object.__setattr__(snapshot, 'benchmark', supplied.casefold())

        options['namespace'] = {'__post_init__': normalize}
    model = make_dataclass('LocalObservation', [('policy', ClassVar[str], 'internal label')],
                           bases=(Progress,), frozen=True, **options)
    record = model('SINGLE_CORE' if post_init else 'single_core', 'warmup', 1, 0., 0., 1., 0)
    encoded = json.loads(encode(record))
    assert 'policy' not in encoded
    assert encoded['docs'] == benchset.BENCHMARKS_DOCS[record.benchmark]
    assert encoded == asdict(record)


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
@pytest.mark.parametrize('consumer_first', [False, True])
@pytest.mark.parametrize('slots', [False, True])
def test_dataclass_merge_keeps_the_consumers_existing_docs_field(base: type, consumer_first: bool, slots: bool) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    has_default = consumer_first and base is BenchmarkResult
    declared: List[Any] = [('docs', str, 'Draft')] if has_default else [('docs', str)]
    consumer = make_dataclass('Label', declared, frozen=True)
    bases = (consumer, base) if consumer_first else (base, consumer)
    options: Dict[str, Any] = {'slots': True} if slots else {}
    model = make_dataclass('MeasuredSnapshot', [], bases=bases, frozen=True, **options)
    columns = [member.name for member in fields(model)]
    assert columns.index('docs') > columns.index('benchmark') if consumer_first else columns[0] == 'docs'
    assert next(member for member in fields(model) if member.name == 'docs').type is str
    assert get_type_hints(model)['docs'] is str
    assert get_type_hints(vars(model)['__init__'])['docs'] is str

    values: Dict[str, object] = {'benchmark': 'multi_core'}
    if base is Progress:
        values.update(phase='warmup', workers=1, fraction=0., phase_elapsed_seconds=0.,
                      phase_duration_seconds=1., iterations=0)
    if has_default:
        assert model(**values).docs == 'Draft'
    else:
        with pytest.raises(TypeError, match='docs'):
            model(**values)
    snapshot = model(**values, docs='Station notes')
    assert asdict(snapshot)['docs'] == snapshot.docs == 'Station notes'


@pytest.mark.parametrize('base', [Progress, BenchmarkResult])
def test_dataclass_diamond_keeps_the_consumer_docs_type(base: type) -> None:
    carrier = make_dataclass('AutomaticSnapshot', [], bases=(base,), frozen=True)
    consumer = make_dataclass('LabelledSnapshot', [('docs', str, 'Draft')], bases=(base,), frozen=True)
    model = make_dataclass('MergedSnapshot', [], bases=(carrier, consumer), frozen=True)
    args = ('single_core', 'warmup', 1, 0., 0., 1., 0) if base is Progress else ('single_core',)
    assert get_type_hints(vars(model)['__init__'])['docs'] is str
    assert model(*args).docs == 'Draft'
    assert asdict(model(*args, docs='Station notes'))['docs'] == 'Station notes'


@pytest.mark.parametrize('scope', ['foreign', 'local', 'unregistered'])
def test_inherited_docs_keep_their_original_annotation_namespace(scope: str, monkeypatch: pytest.MonkeyPatch) -> None:
    module = ModuleType('benchset_external_consumer')
    monkeypatch.setitem(sys.modules, module.__name__, module)
    declaration = 'docs: Optional[Label]' if scope == 'foreign' else 'Label = str\n    docs: Label'
    exec(f'''from __future__ import annotations
from dataclasses import dataclass
from typing import Optional

@dataclass(frozen=True)
class Notes:
    {declaration}
''', vars(module))

    if scope == 'unregistered':
        monkeypatch.delitem(sys.modules, module.__name__)
    model = make_dataclass('MeasuredSnapshot', [], bases=(Progress, module.Notes), frozen=True)
    if scope == 'foreign':
        vars(module)['Label'] = str
    expected = Optional[str] if scope == 'foreign' else str
    # Older typing versions cannot resolve the origin class's locals or missing module itself.
    if scope == 'foreign' or sys.version_info >= (3, 14):
        assert get_type_hints(model)['docs'] == expected
    assert get_type_hints(vars(model)['__init__'])['docs'] == expected
    snapshot = model('Recorded by the consumer', 'single_core', 'warmup', 1, 0., 0., 1., 0)
    assert asdict(snapshot)['docs'] == 'Recorded by the consumer'


@pytest.mark.parametrize('kind', ['classvar', 'bare_classvar', 'initvar', 'optional_initvar'])
@pytest.mark.parametrize('slots', [False, True])
def test_inherited_docs_pseudofields_keep_their_original_kind(kind: str, slots: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    module = ModuleType('benchset_external_notes')
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec('''from __future__ import annotations
from dataclasses import InitVar, dataclass
from typing import ClassVar, Optional

Label = str

@dataclass(frozen=True)
class ClassNotes:
    docs: ClassVar[str] = 'Shared label'

@dataclass(frozen=True)
class BareNotes:
    docs: ClassVar = 'Shared label'

@dataclass(frozen=True)
class InitialNotes:
    docs: InitVar[Label]

    def __post_init__(self, docs):
        object.__setattr__(self, 'initial_note', docs)

@dataclass(frozen=True)
class OptionalNotes(InitialNotes):
    docs: InitVar[Optional[Label]]
''', vars(module))
    names = {'classvar': 'ClassNotes', 'bare_classvar': 'BareNotes',
             'initvar': 'InitialNotes', 'optional_initvar': 'OptionalNotes'}
    bases = (Progress, vars(module)[names[kind]])
    if slots:
        model = make_dataclass('ObservedSnapshot', [], bases=bases, frozen=True, slots=True)  # type: ignore[call-arg]
    else:
        model = dataclass(frozen=True)(type('ObservedSnapshot', bases, {}))
    args = ('multi_core', 'warmup', 1, 0., 0., 1., 0)
    assert 'docs' not in {member.name for member in fields(model)}
    if kind in ('initvar', 'optional_initvar'):
        note = None if kind == 'optional_initvar' else 'Transient note'
        snapshot = model(note, *args)
        assert snapshot.initial_note == note
        if sys.version_info >= (3, 11):
            expected = Optional[str] if kind == 'optional_initvar' else str
            assert get_type_hints(model)['docs'].type == expected
            assert get_type_hints(vars(model)['__init__'])['docs'].type == expected
    else:
        assert 'docs' not in signature(model).parameters
        snapshot = model(*args)
        assert snapshot.docs == 'Shared label'
        if kind == 'classvar':
            assert get_type_hints(model)['docs'] == ClassVar[str]
        elif sys.version_info >= (3, 11):
            assert get_type_hints(model)['docs'] is ClassVar
    assert 'docs' not in asdict(snapshot)


@pytest.mark.parametrize('property_owner', ['snapshot', 'mixin', 'intermediate', 'combined'])
@pytest.mark.parametrize('slots', [False, True])
def test_consumer_docs_field_and_property_follow_separate_inheritance(
    property_owner: str, slots: bool,
) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    class Formatting:
        @property
        def docs(self) -> str:
            return vars(self)['note'].upper()

        @docs.setter
        def docs(self, value: str) -> None:
            vars(self)['note'] = value

    notes = make_dataclass('Notes', [('docs', str)], frozen=True)
    bases: Tuple[type, ...]
    namespace = {}
    if property_owner == 'snapshot':
        bases = (Progress, notes)
        namespace = {'docs': vars(Formatting)['docs']}
    elif property_owner == 'mixin':
        bases = (Progress, Formatting, notes)
    else:
        intermediate = type('RecordedNotes', (Progress, notes), {'docs': vars(Formatting)['docs']})
        assert 'docs' not in {member.name for member in fields(intermediate)}
        catalog = make_dataclass('CatalogProgress', [], bases=(Progress,), frozen=True)
        bases = (intermediate,) if property_owner == 'intermediate' else (catalog, intermediate)
    options: Dict[str, Any] = {'slots': True} if slots else {}
    model = make_dataclass('ObservedSnapshot', [], bases=bases, frozen=True, namespace=namespace, **options)
    snapshot = model('station notes', 'multi_core', 'warmup', 1, 0., 0., 1., 0)
    assert asdict(snapshot)['docs'] == ('station notes' if slots else 'STATION NOTES')


@pytest.mark.parametrize('dataclass_default', [False, True])
@pytest.mark.parametrize('slots', [False, True])
@pytest.mark.skipif(sys.version_info < (3, 10), reason='keyword-only dataclass fields require Python 3.10')
def test_explicit_docs_uses_the_inherited_default_and_its_own_field_options(dataclass_default: bool, slots: bool) -> None:
    class Presentation:
        docs = 'Shared notes'

    mixin = make_dataclass('Notes', [('docs', str, 'Shared notes')], frozen=True) if dataclass_default else Presentation
    model = make_dataclass('ObservedSnapshot', [('docs', str)], bases=(Progress, mixin), frozen=True,
                           kw_only=True, slots=slots)  # type: ignore[call-arg]
    args = ('multi_core', 'warmup', 1, 0., 0., 1., 0)
    assert signature(model).parameters['docs'].kind is Parameter.KEYWORD_ONLY
    assert asdict(model(*args))['docs'] == 'Shared notes'
    assert asdict(model(*args, docs='Explicit note'))['docs'] == 'Explicit note'


@pytest.mark.parametrize('quoted', [False, True])
@pytest.mark.skipif(sys.version_info < (3, 14), reason='Python 3.14 resolves deferred class annotations')
def test_inherited_forward_annotation_uses_defining_class_locals(quoted: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    module = ModuleType('benchset_external_labels')
    monkeypatch.setitem(sys.modules, module.__name__, module)
    hint = repr('list[Label]') if quoted else 'list[Label]'
    exec(f'''from __future__ import annotations
from dataclasses import dataclass, field

@dataclass(frozen=True)
class Notes:
    class Label:
        pass

    docs: {hint} = field(default_factory=list, kw_only=True)
''', vars(module))
    model = make_dataclass('ObservedSnapshot', [], bases=(Progress, module.Notes), frozen=True)
    annotated = get_type_hints(model)['docs']
    assert get_origin(annotated) is list
    assert get_args(annotated) == (module.Notes.Label,)
    assert get_type_hints(vars(model)['__init__'])['docs'] == annotated


@pytest.mark.parametrize('generated_slots', [False, True])
def test_consumer_docs_property_survives_dataclass_slots(generated_slots: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if generated_slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def consumer_docs(snapshot: Any) -> Dict[str, str]:
        return {'EN': snapshot.source}

    name = 'ConsumerDocsEvent'
    namespace: Dict[str, Any] = {
        '__module__': __name__, '__doc__': 'Consumer-owned documentation.', 'docs': property(consumer_docs),
    }
    options: Dict[str, Any] = {}
    if generated_slots:
        options['slots'] = True
    else:
        namespace['__slots__'] = ('source',)
    event = make_dataclass(name, [('source', str)], bases=(Progress,), namespace=namespace, frozen=True, **options)
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    values = ('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'Consumer notes')
    names = [member.name for member in fields(event)]
    snapshot = event(*values)
    assert snapshot.docs == {'EN': 'Consumer notes'}
    assert 'docs' not in names
    assert names == list(asdict(snapshot))
    if generated_slots:
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            restored = pickle.loads(pickle.dumps(snapshot, protocol=protocol))
            assert restored.docs == snapshot.docs
            assert asdict(restored) == asdict(snapshot)
        derived = make_dataclass('DerivedDocsEvent', [], bases=(event,), frozen=True, slots=True)(*values)  # type: ignore[call-arg]
        assert derived.docs == snapshot.docs
        assert 'docs' not in asdict(derived)


def test_consumer_docs_annotations_do_not_hold_classes_or_force_evaluation() -> None:
    if sys.version_info < (3, 14):
        pytest.skip('Deferred class annotations require Python 3.14 or newer')
    annotationlib = import_module('annotationlib')

    @dataclass(frozen=True)
    class ParentProgress(Progress):
        pass

    def temporary() -> 'weakref.ReferenceType[type]':
        class Temporary(ParentProgress):
            @property
            def docs(self) -> Dict[str, str]:
                return {'EN': 'Consumer notes'}

        return weakref.ref(Temporary)

    reference = temporary()
    gc.collect()
    assert reference() is None
    assert 'docs' in {member.name for member in fields(ParentProgress)}

    @dataclass(frozen=True, slots=True)
    class Captioned(ParentProgress):
        caption: str

        @property  # type: ignore[misc]
        def docs(self) -> Dict[str, str]:
            return {'EN': self.caption}

    annotation_strings = annotationlib.get_annotations(Captioned, format=annotationlib.Format.STRING)
    assert annotation_strings['caption'] == 'str'
    assert annotation_strings['docs'] == 'ClassVar[Dict[str, str]]'
    item = Captioned('multi_core', 'warmup', 1, 0., 0., 1., 0, 'Consumer notes')
    assert item.docs == {'EN': 'Consumer notes'}
    assert 'docs' not in asdict(item)


@pytest.mark.parametrize('descriptor_kind', ['cached', 'method', 'owner-aware'])
def test_slotted_snapshots_preserve_named_consumer_descriptors(
    descriptor_kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    def consumer_docs(snapshot: Any) -> Dict[str, str]:
        return {'EN': snapshot.source}

    class NamedDocs:
        def __set_name__(self, owner: type, name: str) -> None:
            assert name == 'docs'
            self.owner = owner

        def __get__(self, snapshot: Any, owner: type) -> Any:
            assert owner is self.owner
            return self if snapshot is None else consumer_docs(snapshot)

    descriptors = {'cached': cached_property(consumer_docs), 'method': consumer_docs, 'owner-aware': NamedDocs()}
    name = 'ConsumerDescriptorEvent'
    event = make_dataclass(name, [('source', str)], bases=(Progress,), frozen=True, slots=True,
                           namespace={'__module__': __name__, 'docs': descriptors[descriptor_kind]})
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, 'Consumer notes')
    restored = pickle.loads(pickle.dumps(snapshot))
    for item in (snapshot, restored):
        assert (item.docs() if descriptor_kind == 'method' else item.docs) == {'EN': 'Consumer notes'}
        assert 'docs' not in asdict(item)


@pytest.mark.parametrize(('mixin_first', 'generated_slots'), [(True, False), (True, True), (False, True), (False, False)])
def test_consumer_docs_from_mixins_remain_visible(mixin_first: bool, generated_slots: bool) -> None:
    if generated_slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    class Consumer:
        docs = 'Consumer notes'

    bases = (Consumer, Progress) if mixin_first else (Progress, Consumer)
    if generated_slots:
        event = make_dataclass('MixedEvent', [], bases=bases, frozen=True, slots=True)  # type: ignore[call-arg]
    elif mixin_first:
        event = make_dataclass('MixedEvent', [], bases=bases, frozen=True)
    else:
        event = type('MixedEvent', bases, {})
    names = [member.name for member in fields(event)]
    args = ('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    snapshot = event(*args)
    assert snapshot.docs == 'Consumer notes'
    assert 'docs' not in names
    assert names == list(asdict(snapshot))
    Consumer.docs = 'Updated notes'
    assert snapshot.docs == event(*args).docs == 'Updated notes'
    if not mixin_first:
        object.__setattr__(snapshot, 'docs', 'Instance notes')
        assert snapshot.docs == 'Instance notes'
        object.__delattr__(snapshot, 'docs')
        assert snapshot.docs == 'Updated notes'
        with pytest.raises(AttributeError, match='docs'):
            object.__delattr__(snapshot, 'docs')
        delattr(Consumer, 'docs')
        with pytest.raises(AttributeError, match='docs'):
            _ = snapshot.docs


@pytest.mark.parametrize('slots', [False, True])
def test_consumer_dataclass_mixin_preserves_its_docs_property(slots: bool) -> None:
    if slots and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    @dataclass(frozen=True)
    class Consumer:
        notes: str = 'Consumer notes'

        @property
        def docs(self) -> Dict[str, str]:
            return {'EN': self.notes}

    options: Dict[str, Any] = {'slots': True} if slots else {}
    event = make_dataclass('MixedEvent', [], bases=(Consumer, Progress), frozen=True, **options)
    names = [member.name for member in fields(event)]
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    assert 'docs' not in names
    assert names == list(asdict(snapshot))
    assert snapshot.docs == {'EN': 'Consumer notes'}


def test_consumer_data_descriptor_uses_the_current_mro() -> None:
    class Consumer:
        @property
        def docs(self) -> str:
            return vars(self)['_notes']

        @docs.setter
        def docs(self, text: str) -> None:
            object.__setattr__(self, '_notes', text.upper())

        @docs.deleter
        def docs(self) -> None:
            object.__setattr__(self, '_notes', 'Cleared notes')

    mixed = type('MixedEvent', (Progress, Consumer), {})
    alternative = type('AlternativeEvent', (Progress,), {'docs': property(lambda _snapshot: 'Child notes')})
    child = type('ChildEvent', (mixed, alternative), {})
    args = ('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    snapshot = mixed(*args)
    object.__setattr__(snapshot, 'docs', 'consumer notes')
    assert snapshot.docs == 'CONSUMER NOTES'
    object.__delattr__(snapshot, 'docs')
    assert snapshot.docs == 'Cleared notes'
    assert child(*args).docs == 'Child notes'


def test_plain_snapshot_method_does_not_enter_the_serialized_schema() -> None:
    class Consumer:
        def docs(self) -> str:
            return 'Consumer notes'

    event = type('PlainEvent', (Progress, Consumer), {})
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    assert 'docs' not in json.loads(json.dumps(asdict(snapshot)))
    assert snapshot.docs() == 'Consumer notes'


def test_consumer_docs_property_preserves_other_annotations() -> None:
    class Note:
        description = 'Consumer notes'

    @dataclass(frozen=True)
    class Event(Progress):
        note: Note

        @property  # type: ignore[misc]
        def docs(self) -> Dict[str, str]:
            return {'EN': self.note.description}

    names = [member.name for member in fields(Event)]
    snapshot = Event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, Note())
    assert 'docs' not in names
    assert names == list(asdict(snapshot))
    assert get_type_hints(Event)['note'] is Note
    assert snapshot.docs == {'EN': 'Consumer notes'}


@pytest.mark.parametrize('parent_is_slotted', [False, True])
def test_snapshot_field_order_matches_precomputed_columns(parent_is_slotted: bool) -> None:
    if parent_is_slotted and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    base: type = Progress
    if parent_is_slotted:
        base = make_dataclass('SlottedEvent', [('tag', str, 'first')], bases=(Progress,), frozen=True, slots=True)  # type: ignore[call-arg]
    event = make_dataclass('ConsumerEvent', [('source', str, 'initial')], bases=(base,), frozen=True)
    names = [member.name for member in fields(event)]
    snapshot = event('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8, source='Consumer notes')
    data = asdict(snapshot)
    assert names == list(data)
    assert dict(zip(names, data.values()))['source'] == 'Consumer notes'


@pytest.mark.parametrize('restore_first', [False, True])
def test_slotted_dataclass_supports_mixins_with_direct_hooks(restore_first: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10 or newer')

    class DirectRegistration(_DirectAttributeAccess):
        registered: bool

        def __init_subclass__(cls) -> None:
            cls.registered = True

    args = ('multi_core', 'warmup', 1, 0.5, 1.0, 2.0, 8)
    namespace = {'__module__': __name__}
    name = 'DirectConsumerEvent'
    members = [('tag', str, 'default')]
    archived = b''
    if restore_first:
        members_before_docs = [(member.name, member.type) for member in fields(Progress) if member.init]
        previous = make_dataclass(name, [*members_before_docs, *members], namespace=namespace, frozen=True, slots=True)
        with monkeypatch.context() as patch:
            patch.setattr(sys.modules[__name__], name, previous, raising=False)
            archived = pickle.dumps(previous(*args, tag='archived'), protocol=2)

    event = make_dataclass(name, members, bases=(DirectRegistration, Progress), namespace=namespace,
                           frozen=True, slots=True)
    monkeypatch.setattr(sys.modules[__name__], name, event, raising=False)
    snapshot = pickle.loads(archived) if restore_first else event(*args, tag='archived')
    assert snapshot.registered
    assert snapshot.tag == 'archived'
    assert asdict(snapshot)['docs'] == benchset.BENCHMARKS_DOCS['multi_core']
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert asdict(pickle.loads(pickle.dumps(snapshot, protocol=protocol))) == asdict(snapshot)


@pytest.mark.parametrize('benchmark', BENCHMARKS)
@pytest.mark.parametrize('status', [0, 1, 2])
@pytest.mark.parametrize('has_ratio', [0, 1, 7, 2**32 - 1])
@pytest.mark.parametrize('ratio', [0.0, 0.5, 1.0, 2.0, 1 / 3, 1e-100, 123456.78901234567])
def test_ctypes_maps_multiplier_without_recalculation_and_respects_status_and_presence(
    monkeypatch: pytest.MonkeyPatch, benchmark: str, status: int, has_ratio: int, ratio: float,
) -> None:
    """Honor native status/presence without recomputing or losing double precision.

    The wire fixture leaves nonzero C padding after the uint32 presence flag;
    reading that padding as part of a wider flag must not fabricate a ratio.
    """
    native = Native()
    library = ResultLibrary(status, None, 0)
    library.value.pi_equivalent = ratio
    library.value.has_pi_equivalent = has_ratio
    monkeypatch.setattr(native, 'lib', library)
    result = native.execute(123, benchmark, 0.5, 1.5, None)
    assert_result_references(result)
    expected = ratio if status == 0 and has_ratio else None
    assert result.pi_equivalent == expected
    if expected is not None:
        assert type(result.pi_equivalent) is float
    # The deliberately unrelated score catches wrapper recalculation and
    # worker normalization. The Rust core is responsible for deriving ratios.
    assert result.score == (123.5 if status == 0 else None)
    assert result.workers == 2**32 - 1
    assert result.unstable


@pytest.mark.parametrize('failure_at', ['config', 'result', 'sample'])
def test_extended_result_failures_clean_up_once_and_recovery_has_fresh_ratio(
    monkeypatch: pytest.MonkeyPatch, failure_at: str,
) -> None:
    native = Native()
    library = CallbackLibrary()
    monkeypatch.setattr(native, 'lib', library)
    monkeypatch.setattr(api, 'Native', lambda: native)
    runner = BenchmarkRunner()
    if failure_at == 'config':
        original = native_api.Config

        class BrokenConfig(native_api.Config):
            def __init__(self, *_arguments: object) -> None:
                raise RuntimeError('config unavailable')

        monkeypatch.setattr(native_api, 'Config', BrokenConfig)
    else:
        name = 'benchset_result_v2' if failure_at == 'result' else 'benchset_sample'
        original = getattr(library, name)
        monkeypatch.setattr(library, name, lambda *_arguments: 0)
    result = runner.run('single_core', warmup_seconds=0, measurement_seconds=0.02)
    assert_result_references(result)
    assert result.status == 'failed'
    assert result.score is result.pi_equivalent is None
    assert library.created == library.freed == [1]
    if failure_at == 'config':
        monkeypatch.setattr(native_api, 'Config', original)
    else:
        monkeypatch.setattr(library, name, original)
    library.value.pi_equivalent = 2.125
    recovered = runner.run('single_core', warmup_seconds=0, measurement_seconds=0.02)
    assert_result_references(recovered)
    assert recovered.success
    assert recovered.pi_equivalent == 2.125
    assert library.created == library.freed == [1, 2]


def test_same_version_legacy_library_reports_missing_symbols_without_allocating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allocations: List[int] = []

    class LegacyLibrary:
        def __init__(self) -> None:
            self.benchset_abi_version = lambda: 1
            self.benchset_version = lambda: __version__.encode('utf-8')
            self.benchset_create = lambda: allocations.append(1)
            # The original ABI-1 binary exports all original entry points, but
            # predates the additive multiplier and calibration getters.
            for name in ('benchset_run', 'benchset_cancel', 'benchset_result',
                         'benchset_sample', 'benchset_reason', 'benchset_free'):
                setattr(self, name, lambda *_arguments: None)

    monkeypatch.setattr(ctypes, 'CDLL', lambda _path: LegacyLibrary())
    runner = BenchmarkRunner()
    result = runner.run('single_core', warmup_seconds=0, measurement_seconds=0.01)
    assert_result_references(result)
    assert result.status == 'failed'
    assert result.score is result.pi_equivalent is None
    assert result.reason == 'native library is missing required symbol: benchset_result_v2'
    assert not allocations
    assert not runner._active
    assert runner._native is runner._handle is None


@pytest.mark.parametrize(('abi_version', 'version'), [
    (0, __version__), (2, __version__), (1, 'older-package'),
])
def test_incompatible_library_is_rejected_before_resolving_new_symbols(
    monkeypatch: pytest.MonkeyPatch, abi_version: int, version: str,
) -> None:
    class OldLibrary:
        def __init__(self) -> None:
            self.benchset_abi_version = lambda: abi_version
            self.benchset_version = lambda: version.encode('utf-8')

        def __getattr__(self, name: str) -> None:
            pytest.fail('incompatible native library was asked for symbol ' + name)

    library = OldLibrary()
    monkeypatch.setattr(ctypes, 'CDLL', lambda _path: library)
    with pytest.raises(RuntimeError, match='version/ABI'):
        Native()


def test_globals_remain_identical_and_readable_during_callbacks_and_after_terminal_states() -> None:
    machine = PI_REFERENCE_MACHINE
    reference_run = PI_REFERENCE_RUN
    snapshot = (asdict(machine), asdict(reference_run))
    runner = BenchmarkRunner()
    observations: List[Tuple[str, str]] = []

    def progress(value: Progress) -> None:
        assert benchset.PI_REFERENCE_MACHINE is machine
        assert benchset.PI_REFERENCE_RUN is reference_run
        assert (asdict(machine), asdict(reference_run)) == snapshot
        observations.append((value.benchmark, value.phase))
        if value.phase == 'completed':
            runner.cancel()  # A terminal cancellation preserves a completed multiplier.

    completed = runner.run('single_core', warmup_seconds=0, measurement_seconds=0.03, on_progress=progress)
    assert_short_native_result_references_and_multiplier(completed)
    assert observations[-1] == ('single_core', completed.status)

    def cancelled(value: Progress) -> None:
        progress(value)
        if value.phase == 'measurement':
            runner.cancel()

    cancelled_result = runner.run('multi_core', warmup_seconds=0, measurement_seconds=1, on_progress=cancelled)
    assert_result_references(cancelled_result)
    assert cancelled_result.status == 'cancelled'
    assert cancelled_result.pi_equivalent is None
    failure = runner.run('unknown', warmup_seconds=0, measurement_seconds=0.01)
    assert_result_references(failure)
    assert failure.status == 'failed'
    assert failure.pi_equivalent is None
    recovered = runner.run('multi_core', warmup_seconds=0, measurement_seconds=0.02, on_progress=progress)
    assert_short_native_result_references_and_multiplier(recovered)
    assert (asdict(machine), asdict(reference_run)) == snapshot


def test_retained_result_metadata_outlives_runner_and_is_readable_during_later_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = Native()
    library = CallbackLibrary()
    monkeypatch.setattr(native, 'lib', library)
    monkeypatch.setattr(api, 'Native', lambda: native)
    runner = BenchmarkRunner()
    retained = runner.run('single_core', warmup_seconds=0, measurement_seconds=0.02)
    assert retained.success
    assert_result_references(retained)
    assert library.created == library.freed == [1]
    runner_reference = weakref.ref(runner)
    del runner
    gc.collect()
    assert runner_reference() is None
    snapshot = (asdict(retained.reference_machine), asdict(retained.reference_run))

    backend = ManagedNative()
    started, release = Event(), Event()
    execute = backend.execute

    def blocked(*args: Any) -> BenchmarkResult:
        started.set()
        assert release.wait(5)
        return execute(*args)

    monkeypatch.setattr(backend, 'execute', blocked)
    monkeypatch.setattr(api, 'Native', lambda: backend)
    later_runner = BenchmarkRunner()
    results: List[BenchmarkResult] = []
    observations: List[str] = []

    def observe(progress: Progress) -> None:
        assert_result_references(retained)
        assert (asdict(retained.reference_machine), asdict(retained.reference_run)) == snapshot
        observations.append(progress.phase)

    thread = Thread(target=lambda: results.append(later_runner.run('multi_core', on_progress=observe)))
    thread.start()
    try:
        assert started.wait(5)
        assert later_runner._handle == 123
        assert_result_references(retained)
        assert_result_references(BenchmarkResult('multi_core'))
        assert (asdict(retained.reference_machine), asdict(retained.reference_run)) == snapshot
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert len(results) == 1
    assert_result_references(results[0])
    assert observations == ['completed']
    assert backend.calls == ['create', 'execute', 'free']
    later_runner.cancel()
    assert_result_references(retained)
    assert (asdict(retained.reference_machine), asdict(retained.reference_run)) == snapshot


@pytest.mark.parametrize(('stop_index', 'status'), [(0, 'failed'), (0, 'cancelled'), (1, 'failed'), (1, 'cancelled'), (1, 'completed')])
def test_run_all_preserves_individual_native_multipliers_and_forwarded_settings(
    monkeypatch: pytest.MonkeyPatch, stop_index: int, status: str,
) -> None:
    names: List[str] = []
    callback = lambda _progress: None

    def execute(benchmark: str, *, warmup_seconds: float, measurement_seconds: float,
                on_progress: Optional[Callable[[Progress], None]]) -> BenchmarkResult:
        assert (warmup_seconds, measurement_seconds, on_progress) == (0.25, 0.75, callback)
        current_status = status if len(names) == stop_index else 'completed'
        ratio = 0.5 if benchmark == 'single_core' else 2.0
        names.append(benchmark)
        return BenchmarkResult(benchmark, status=current_status, score=123.5 if current_status == 'completed' else None,
                               pi_equivalent=ratio if current_status == 'completed' else None)

    monkeypatch.setattr(BenchmarkRunner, 'run', lambda _self, name, **options: execute(name, **options))
    mock_suite(monkeypatch)
    results = run_all(warmup_seconds=0.25, measurement_seconds=0.75, on_progress=callback).results
    for result in results:
        assert_result_references(result)
    assert names == list(BENCHMARKS[:stop_index + 1])
    assert [value.pi_equivalent for value in results] == [
        (0.5 if value.benchmark == 'single_core' else 2.0) if value.success else None for value in results
    ]


@pytest.mark.parametrize('ratio', [None, 0.0, 0.5, 1.0, 2.0, 1 / 3, 1e-100, 123456789012345.67])
def test_cli_renders_native_multiplier_including_zero_tiny_large_and_unavailable(ratio: Optional[float]) -> None:
    result = BenchmarkResult('multi_core', status='completed', score=123.5, pi_equivalent=ratio)
    output = io.StringIO()
    cli.render(result, output)
    text = output.getvalue()
    ratio_line = next(line for line in text.splitlines() if line.startswith('Pi equivalent'))
    machine_line = next(line for line in text.splitlines() if line.startswith('Reference machine'))
    assert PI_REFERENCE_MACHINE.name in machine_line
    assert PI_REFERENCE_MACHINE.short_name in machine_line
    assert ('—' if ratio is None else f'{ratio:.12g} \u00d7 pi') in ratio_line
    assert '123.500' in text
    assert 'iterations/s' in text


@pytest.mark.parametrize(('status', 'code'), [('completed', 0), ('cancelled', 130), ('failed', 1)])
@pytest.mark.parametrize('benchmark', ['all', 'single_core', 'multi_core'])
def test_cli_preserves_native_ratio_streams_exit_status_and_selection(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: str, code: int, benchmark: str,
) -> None:
    """Display each authoritative ratio and derive a non-unit aggregate from them.

    Completed unstable results still contribute to the non-unit mean, guarding
    against filtering them out or hardcoding a unit summary in CLI orchestration.
    Failure and cancellation still route unavailable scores to stderr.
    """
    calls: List[str] = []

    def execute(_self: BenchmarkRunner, name: str, **_options: Any) -> BenchmarkResult:
        calls.append(name)
        ratio = 0.5 if name == 'single_core' else 8.0
        return BenchmarkResult(name, status=status, score=123.5 if status == 'completed' else None,
                               pi_equivalent=ratio if status == 'completed' else None,
                               unstable=status == 'completed')

    monkeypatch.setattr(BenchmarkRunner, 'run', execute)
    mock_suite(monkeypatch)
    assert cli.main(['--bench', benchmark, '--warmup', '0', '--duration', '0.01']) == code
    captured = capsys.readouterr()
    expected_calls = list(BENCHMARKS) if benchmark == 'all' else [benchmark]
    if status != 'completed':
        expected_calls = expected_calls[:1]
    assert calls == expected_calls
    text = captured.out if status == 'completed' else captured.err
    assert bool(captured.out) == (status == 'completed')
    assert bool(captured.err) == (status != 'completed')
    assert sum(line.startswith('Pi equivalent') for line in text.splitlines()) == len(expected_calls)
    if benchmark == 'all':
        assert 'Full Pi equivalent : ' + ('2 × pi' if status == 'completed' else '—') in text  # noqa: RUF001
    else:
        assert 'Full Pi equivalent' not in text
    for name in expected_calls:
        assert name in text
        if status == 'completed':
            assert ('0.5 \u00d7 pi' if name == 'single_core' else '8 \u00d7 pi') in text
        else:
            assert '—' in text


@pytest.mark.parametrize('benchmark', BENCHMARKS)
def test_short_native_run_uses_recorded_denominator_and_requested_runtime_options(benchmark: str) -> None:
    result = run(benchmark, warmup_seconds=0.0, measurement_seconds=0.02)
    assert_short_native_result_references_and_multiplier(result)
    assert (result.warmup_seconds, result.measurement_seconds) == (0.0, 0.02)
