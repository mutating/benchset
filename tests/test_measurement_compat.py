"""Backward compatibility of measurement fields with existing result subclasses."""

import copy
import gc
import json
import pickle
import sys
import weakref
from abc import ABCMeta
from collections import namedtuple
from dataclasses import (
    FrozenInstanceError,
    asdict,
    astuple,
    dataclass,
    field,
    fields,
    make_dataclass,
    replace,
)
from enum import Enum, IntEnum
from functools import wraps
from inspect import Parameter, getfullargspec, isfunction, signature, unwrap
from io import BytesIO
from types import SimpleNamespace
from typing import Any, ClassVar, Dict, List, Optional, Tuple, Type, Union

import pytest

from benchset import BenchmarkResult, Progress, SuiteResult, models
from tests.helpers import LEGACY_RESULT_FIELDS, legacy_result_args

_REQUIRES_SLOTS = pytest.mark.skipif(sys.version_info < (3, 10), reason='dataclass slots require Python 3.10')
_SLOTTED = pytest.param(True, marks=_REQUIRES_SLOTS)
_POLICY = ('mode', 'max_deviation_percent', 'confidence_percent', 'target_met')
_logged_init: Any


def _slot_options(slots: bool) -> Dict[str, Any]:
    """Python 3.8 and 3.9 require omitting slots even when it is false."""
    return {'slots': True} if slots else {}


def _archive_client(name: str, columns: List[Any], slots: bool, save: Any, load: Any) -> Any:
    """Install both hooks after decoration because Python 3.10 replaces slotted dataclass hooks."""
    client: Any = make_dataclass(name, columns, bases=(BenchmarkResult,), frozen=True,
                                 namespace={'__module__': __name__}, **_slot_options(slots))
    client.__getstate__, client.__setstate__ = save, load
    return client


def test_dynamic_client_constructor_receives_measurement_keywords() -> None:
    """A client initializer compiled from a string still owns its keyword arguments.

    Give it the filename shared by exec and dataclasses. Inspect the call
    before super() because the finished record can mask stripped keywords.
    """
    received = []

    class Client(BenchmarkResult):
        def __init__(self, benchmark: str, **kwargs: Any) -> None:
            received.append(kwargs)
            super().__init__(benchmark, **kwargs)

    Client.__init__.__code__ = Client.__init__.__code__.replace(co_filename='<string>')
    result = Client('single_core', mode='auto', confidence_percent=92)
    assert received == [{'mode': 'auto', 'confidence_percent': 92}]
    assert (result.mode, result.confidence_percent) == ('auto', 92)


def test_snapshot_keywords_match_serialized_fields() -> None:
    """Serializers can read the signature or the initializer's annotations.

    Compare both with the field schema. Only the public wrapper accepts
    docs, and adding measurement keywords must leave Progress unchanged.
    """
    for model, policy in ((BenchmarkResult, _POLICY), (Progress, ())):
        spec = getfullargspec(model)
        schema = {f.name: f for f in fields(model)}
        assert spec.kwonlyargs == [*policy, 'docs']
        assert spec.kwonlydefaults == {name: schema[name].default for name in spec.kwonlyargs}
        for name in policy:
            assert spec.annotations[name] == model.__init__.__annotations__[name] == schema[name].type
        assert model.__init__.__annotations__['docs'] == spec.annotations['docs']
        assert 'docs' not in unwrap(model.__init__).__annotations__


def test_fixed_result_can_replay_positional_fields() -> None:
    """A schema reader collecting positional fields must still pass exactly 18 values on 3.8 and 3.9.

    Older dataclasses lack the kw_only flag. A cross-version exporter
    defaults it to false and forwards just the positional values.
    """
    record = BenchmarkResult('single_core', measurement_seconds=3)
    args = [getattr(record, f.name) for f in fields(record) if f.init and not getattr(f, 'kw_only', False)]
    assert len(args) == 18
    assert asdict(BenchmarkResult(*args)) == asdict(record)
    assert replace(record, mode='auto').mode == 'auto'


@pytest.mark.parametrize('slots', [False, _SLOTTED])
@pytest.mark.parametrize('mode', [4, 'auto'])
def test_pickle_reader_reuses_result_initializer(monkeypatch: pytest.MonkeyPatch, slots: bool, mode: Any) -> None:
    """A client can replay its constructor inside __setstate__ to rerun validation.

    Publish the dynamic dataclass for pickle. Compare every field because
    missing slots raise on access while class defaults can mask data loss.
    """
    def save(record: Any) -> Any:
        return {f.name: getattr(record, f.name) for f in fields(record) if f.init}

    def load(record: Any, values: Any) -> None:
        record.__init__(**values)

    client = _archive_client('Saved', [('host', str, 'local')], slots, save, load)
    monkeypatch.setitem(globals(), 'Saved', client)
    item = client('single_core', measurement_seconds=4, host='remote')
    if mode == 'auto':
        item = replace(item, mode='auto', confidence_percent=90, max_deviation_percent=2, target_met=False)
    restored = pickle.loads(pickle.dumps(item))
    assert asdict(restored) == asdict(item)
    assert restored.mode == mode


class _SavingResult(BenchmarkResult):
    def __getstate__(self) -> Dict[str, Any]:
        return dict(vars(self), docs=self.docs.copy())


@pytest.mark.parametrize('mode', [4, 'auto'])
def test_pickle_without_client_reader_releases_old_docs(mode: Any) -> None:
    """Repeated exports of one live result must not pin previous translations.

    The writer copies docs but lets pickle restore the dictionary. Inspect
    cache ownership because plain strings cannot be weakly referenced.
    """
    item = _SavingResult('single_core', measurement_seconds=4, mode=mode)
    for index in range(8):
        item.docs['EN'] = f'revision {index}'
        archive = pickle.dumps(item)
    item.docs.clear()
    gc.collect()
    assert not any(source is item for source in models._LIVE_ARCHIVE_COPIES.values())
    restored = pickle.loads(archive)
    assert (restored.mode, restored.docs['EN']) == (mode, 'revision 7')


@pytest.mark.parametrize('access', ['docs', 'fields', 'lazy'])
def test_result_without_client_reader_does_not_index_docs(access: str) -> None:
    """Replaying a result must not accumulate obsolete dictionary IDs.

    Exercise direct subclass access and both field lookup paths. Removing
    docs simulates a legacy record whose translations are created on demand.
    Keep each map until the end of the loop to prevent ID reuse.
    """
    model = _SavingResult if access == 'docs' else BenchmarkResult
    item = model('single_core')
    maps = []
    for index in range(8):
        model.__init__(item, 'single_core', docs={'EN': str(index)})
        if access == 'lazy':
            vars(item).pop('docs')
        if access != 'docs':
            fields(item)
        maps.append(item.docs)
    del maps
    gc.collect()
    assert not any(source is item for source in models._LIVE_ARCHIVE_DOCS.values())


@dataclass(frozen=True)
class _ClientDocsResult(BenchmarkResult):
    docs: Dict[str, str] = field(default_factory=dict)

    def __getstate__(self) -> Dict[str, Any]:
        return asdict(self)

    def __setstate__(self, state: Dict[str, Any]) -> None:
        vars(self).update(state)


@pytest.mark.parametrize('access', ['fields', 'writer', 'pickle'])
def test_client_docs_bypass_catalog_caches(access: str) -> None:
    """A client reader owns its declared docs and needs no catalog history.

    Replay distinct maps into one live instance. Field lookup alone can
    retain IDs. A direct writer or an auto pickle can also retain strings
    when a default factory exposes the inherited docs descriptor.
    """
    item = _ClientDocsResult('single_core')
    if access == 'pickle':
        item = replace(item, mode='auto')
    maps = [{'EN': str(index)} for index in range(8)]
    for notes in maps:
        item.__setstate__({'docs': notes})
        if access == 'fields':
            fields(item)
        elif access == 'writer':
            assert item.__getstate__()['docs'] == notes
        else:
            assert pickle.loads(pickle.dumps(item)).docs == notes
    del maps, notes
    gc.collect()
    assert not any(source is item for source in models._LIVE_ARCHIVE_COPIES.values())
    assert not any(source is item for source in models._LIVE_ARCHIVE_DOCS.values())


@pytest.mark.parametrize('hook', ['__reduce__', '__reduce_ex__', 'disabled', 'positional'])
def test_custom_archive_mixin_does_not_retain_docs(monkeypatch: pytest.MonkeyPatch, hook: str) -> None:
    """A mixin behind BenchmarkResult must not opt custom archives into catalog tracking.

    Install a reducer on a temporary pickle-visible type, or disable the
    mixin's reader for an export-only client. Exercise both schema lookup
    and a copied map so neither IDs nor previous translations accumulate.
    The reader must stay bound to the original function and still receive
    the docs column without a cache hit.
    """
    def restore(item: Any, state: Any) -> None:
        if hook == 'positional':
            for member, value in zip(fields(item), state):
                object.__setattr__(item, member.name, value)
        else:
            vars(item).update(state)

    def reduce(item: Any, *_protocol: Any) -> Any:
        return type(item), (item.benchmark,), item.__getstate__()

    reader = type('Reader', (), {'__setstate__': None if hook == 'disabled' else restore})
    attrs: Dict[str, Any] = {'__module__': __name__}
    if hook == 'positional':
        attrs.update(__reduce__=reduce, __getstate__=lambda item: astuple(item))
    elif hook != 'disabled':
        attrs[hook] = reduce
    model = type('CustomArchive', (_SavingResult, reader), attrs)
    monkeypatch.setitem(globals(), 'CustomArchive', model)
    item = model('single_core', mode='auto')
    for index in range(8):
        item.docs['EN'] = str(index)
        fields(item)
        if hook == 'disabled':
            assert item.__getstate__()['docs'] == item.docs
        else:
            restored = pickle.loads(pickle.dumps(item))
            assert (restored.mode, restored.docs) == ('auto', item.docs)
    item.docs.clear()
    gc.collect()
    assert not any(source is item for source in models._LIVE_ARCHIVE_COPIES.values())
    assert not any(source is item for source in models._LIVE_ARCHIVE_DOCS.values())
    if hook != 'disabled':
        assert item.__setstate__.__func__ is restore


def test_custom_allocator_keeps_only_current_docs_indexed() -> None:
    """Replacing docs before a field lookup must release obsolete dictionary IDs.

    A custom allocator bypasses the normal constructor path. Keep the old
    maps alive to rule out ID reuse, then share the final one with another
    result. The last owner must retain its lookup until it too is released.
    """
    @dataclass(frozen=True)
    class Loaded(BenchmarkResult):
        def __new__(cls, *_args: Any, **_kwargs: Any) -> 'Loaded':
            return object.__new__(cls)

        def __setstate__(self, state: Dict[str, Any]) -> None:
            vars(self).update(state)

    item = Loaded('single_core')
    maps = [{'EN': str(i)} for i in range(8)]
    for notes in maps:
        object.__setattr__(item, 'docs', notes)
        fields(item)
    assert [key for key, source in models._LIVE_ARCHIVE_DOCS.items() if source is item] == [id(maps[-1])]
    other = Loaded('single_core')
    object.__setattr__(other, 'docs', maps[-1])
    fields(other)
    object.__setattr__(item, 'docs', maps[0])
    fields(item)
    assert models._LIVE_ARCHIVE_DOCS.get(id(maps[-1])) is other
    assert models._LIVE_ARCHIVE_DOCS.get(id(maps[0])) is item
    identities = id(item), id(other)
    owners = weakref.ref(item), weakref.ref(other)
    del item, other
    gc.collect()
    assert all(owner() is None for owner in owners)
    assert all(id(notes) not in models._LIVE_ARCHIVE_DOCS for notes in maps)
    assert all(identity not in models._ARCHIVE_DOC_IDS for identity in identities)


def test_unprepared_mixin_export_does_not_pin_previous_docs() -> None:
    """An unrelated allocator and class hook can bypass archive preparation.

    A reader after the result in the MRO must not make the fallback pickle
    descriptor retain translations from a client's direct exports.
    """
    class Foreign:
        def __init_subclass__(cls) -> None:
            pass

        def __new__(cls, *_args: Any, **_kwargs: Any) -> 'Foreign':
            return object.__new__(cls)

    class Loader:
        def __setstate__(self, state: Dict[str, Any]) -> None:
            vars(self).update(state)

    class Exporter(Foreign, _SavingResult, Loader):
        pass

    item = Exporter('single_core')
    for index in range(8):
        item.docs['EN'] = str(index)
        assert item.__getstate__()['docs'] == item.docs
    item.docs.clear()
    gc.collect()
    assert not any(source is item for source in models._LIVE_ARCHIVE_COPIES.values())


def test_prepared_mixin_still_reads_current_and_legacy_columns() -> None:
    """A real reader after BenchmarkResult must keep its positional adapter.

    Restore a copied tuple, then omit the columns absent from early archives.
    Without layout adaptation the client's trailing tag lands in mode.
    """
    class Reader:
        def __setstate__(self: Any, state: Tuple[Any, ...]) -> None:
            for member, value in zip(fields(self), state):
                object.__setattr__(self, member.name, value)

    @dataclass(frozen=True)
    class Tagged(BenchmarkResult, Reader):
        tag: str = 'missing'

        def __getstate__(self) -> Tuple[Any, ...]:
            return astuple(self)

    item = Tagged('single_core', tag='saved')
    item.docs['EN'] = 'export'
    current = Tagged('multi_core')
    current.__setstate__(item.__getstate__())
    assert (current.tag, current.docs) == ('saved', item.docs)
    legacy = Tagged('multi_core')
    legacy.__setstate__((*legacy_result_args(item), item.tag))
    assert legacy_result_args(legacy) == legacy_result_args(item)
    assert legacy.tag == 'saved'


@pytest.mark.parametrize('slots', [False, _SLOTTED])
def test_late_reader_keeps_direct_exports_without_pinning_docs(monkeypatch: pytest.MonkeyPatch, slots: bool) -> None:
    """A late reader on a custom allocator used the public layout before auto.

    Keep two exported tuples, clear the source map, then read the older one.
    Recreate the class before unpickling to ensure the allocator also handles
    a tagged pickle when no prior export has prepared the receiving class.
    """
    def declare() -> Any:
        def restore(item: Any, state: Any) -> None:
            for member, value in zip(fields(item), state):
                object.__setattr__(item, member.name, value)

        namespace = {'__module__': __name__, '__new__': lambda cls, *_a, **_kw: object.__new__(cls)}
        model: Any = make_dataclass('Late', [('tag', str, 'local')], bases=(BenchmarkResult,), frozen=True,
                                    namespace=namespace, **_slot_options(slots))
        model.__getstate__ = lambda item: astuple(item)
        model.__setstate__ = restore
        monkeypatch.setitem(globals(), 'Late', model)
        return model

    client = declare()
    item = client('single_core', tag='remote', mode='auto')
    states = []
    for revision in ('old', 'new'):
        item.docs['EN'] = revision
        states.append(item.__getstate__())
    item.docs.clear()
    gc.collect()
    assert not any(source is item for source in models._LIVE_ARCHIVE_COPIES.values())
    restored = client('multi_core')
    for state, revision in zip(states, ('old', 'new')):
        restored.__setstate__(state)
        assert (restored.mode, restored.tag, restored.docs['EN']) == ('auto', 'remote', revision)
    item.docs['EN'] = 'saved'
    data = pickle.dumps(item, protocol=4)
    declare()
    loaded = pickle.loads(data)
    assert (loaded.mode, loaded.tag, loaded.docs['EN']) == ('auto', 'remote', 'saved')


@pytest.mark.parametrize('name', _POLICY)
def test_plain_client_initializes_its_slot_after_super(name: str) -> None:
    """Let a legacy client initialize a slot itself, including when replace replays its constructor."""
    def init(self: BenchmarkResult, *args: Any, **kwargs: Any) -> None:
        BenchmarkResult.__init__(self, *args, **kwargs)
        setattr(self, name, 'client')

    model: Any = type('Client', (BenchmarkResult,), {'__slots__': (name,), '__init__': init})
    item = model('single_core')
    assert getattr(item, name) == getattr(replace(item), name) == 'client'
    assert name not in asdict(item)


@_REQUIRES_SLOTS
@pytest.mark.parametrize('base', [BenchmarkResult, Progress])
def test_slotted_mixin_retains_its_own_schema(base: type) -> None:
    """Defining a child must leave an unrelated slotted mixin usable by itself.

    The mixin has no instance dictionary. A snapshot field adapter on its
    original schema would therefore break asdict even on pre-existing instances.
    """
    mixin = make_dataclass('Mixin', [('mode', str, 'manual')], frozen=True, **_slot_options(True))
    item = mixin()
    original = vars(mixin)['__dataclass_fields__']
    type('Client', (mixin, base), {})
    assert asdict(item) == {'mode': 'manual'}
    assert vars(mixin)['__dataclass_fields__'] is original


@pytest.mark.parametrize('name', _POLICY)
def test_right_hand_mixin_preserves_positional_field(name: str) -> None:
    """A dataclass base on the right contributes the first positional argument, even without a default."""
    label = make_dataclass('Label', [(name, str)], frozen=True)
    model = make_dataclass('Client', [], bases=(BenchmarkResult, label), frozen=True)
    item = model('custom', 'single_core')
    assert item.benchmark == 'single_core'
    assert getattr(item, name) == getattr(replace(item), name) == 'custom'
    assert fields(item)[0].name == name


def test_right_hand_mixin_property_remains_visible() -> None:
    """The new fields must not hide a previously visible property behind the library base."""
    mixin = type('Label', (), {'mode': property(lambda self: self.benchmark.upper())})
    client: Any = type('Client', (BenchmarkResult, mixin), {})
    item = client('single_core')
    assert item.mode == 'SINGLE_CORE'
    assert replace(item, benchmark='multi_core').mode == 'MULTI_CORE'


@pytest.mark.parametrize('name', _POLICY)
@pytest.mark.parametrize('kind', ['property', 'classvar', 'init_false'])
@pytest.mark.parametrize('export', [vars, asdict])
def test_copy_result_into_client_with_read_only_field(name: str, kind: str, export: Any) -> None:
    """A result dictionary must still initialize a client with a read-only namesake.

    Exercise both the inherited and generated constructors. Check every other
    column after replace so ignoring a collision cannot discard the rest of
    an automatic measurement or change the original elapsed time.
    """
    client: Any
    if kind == 'property':
        client = type('Client', (BenchmarkResult,), {name: property(lambda _self: 'prod')})
    else:
        column: Any = (name, ClassVar[str], 'prod') if kind == 'classvar' else (name, str, field(init=False, default='prod'))
        client = make_dataclass('Client', [column], bases=(BenchmarkResult,), frozen=True)
    fixed = BenchmarkResult('single_core', measurement_seconds=3, elapsed_seconds=3.12)
    for source in (fixed, replace(fixed, mode='auto', max_deviation_percent=4, confidence_percent=97, target_met=False)):
        item = client(**export(source))
        for saved in (item, replace(item)):
            assert getattr(saved, name) == 'prod'
            for key in (*_POLICY, 'elapsed_seconds', 'measurement_seconds'):
                if key != name:
                    assert getattr(saved, key) == getattr(source, key)


@pytest.mark.parametrize('export', [vars, asdict])
def test_copy_fixed_result_preserves_client_defaults(export: Any) -> None:
    """A complete fixed row should not replace application defaults with a duration or None.

    A validating client accepted the same export before auto existed. Also
    replay a client row and pass explicit overrides to ensure that only
    redundant measurement defaults are ignored. A str subclass that rejects
    ordering catches unnecessary sorting when the export order is known.
    """
    class Key(str):
        __slots__ = ()

        def __lt__(self, other: str) -> bool:
            raise TypeError('keyword names cannot be sorted')

    @dataclass(frozen=True)
    class Report(BenchmarkResult):
        mode: str = 'prod'
        target_met: bool = True

        def __post_init__(self) -> None:
            if self.mode not in ('prod', 'dev'):
                raise ValueError('unknown client mode')

    fixed = BenchmarkResult('single_core', measurement_seconds=3, elapsed_seconds=3.12)
    item = Report(**export(fixed))
    assert (item.mode, item.target_met, item.elapsed_seconds) == ('prod', True, 3.12)
    row: Dict[str, Any] = {Key(k): v for k, v in export(fixed).items()}
    assert Report(**row).mode == 'prod'
    explicit = Report(**{**export(fixed), 'mode': 'dev', 'target_met': False})
    for saved in (explicit, replace(explicit), Report(**export(explicit))):
        assert (saved.mode, saved.target_met) == ('dev', False)


@pytest.mark.parametrize('export', [vars, asdict])
@pytest.mark.parametrize(('name', 'annotation', 'default', 'value'), [
    ('mode', object, 10, 3), ('target_met', object, True, None), ('target_met', bool, True, None),
])
def test_copy_client_row_with_fixed_lookalike(name: str, annotation: Any, default: Any, value: Any, export: Any) -> None:
    """Keep the client's own value even when it matches a redundant fixed column.

    A client exports its field at its own declaration position. Checking the
    field itself also works for asdict, which converts nested records to dicts.
    """
    model = make_dataclass('Client', [(name, annotation, default)], bases=(BenchmarkResult,), frozen=True)
    item = model('single_core', measurement_seconds=3, **{name: value})
    assert getattr(model(**export(item)), name) == value


@pytest.mark.parametrize(('source', 'profile'), [
    ('vars', 'prod'), ('asdict', 'prod'), ('json', 'prod'), ('sorted_json', 'prod'),
    ('vars', 10), ('asdict', 10), ('json', 10),
])
def test_copy_fixed_export_into_tagged_client(source: str, profile: Any) -> None:
    """Preserve the client's default when forwarding a complete result with an extra keyword.

    Decimal seconds become two distinct float objects after a JSON round trip.
    Exercise both common JSON key orders and both positions of the host tag.
    Numeric profiles require the original order to identify a duration.
    """
    model: Any = make_dataclass('Report', [('mode', type(profile), profile), ('host', str, 'local')],
                                bases=(BenchmarkResult,), frozen=True)

    fixed = BenchmarkResult('single_core', measurement_seconds=.018, elapsed_seconds=.019)
    row: Any = vars(fixed) if source == 'vars' else asdict(fixed)
    if source.endswith('json'):
        row = json.loads(json.dumps(row, sort_keys=source == 'sorted_json'))
        assert model(**row).mode == profile
    for item in (model(host='remote', **row), model(**row, host='remote')):
        assert (item.mode, item.host, item.elapsed_seconds) == (profile, 'remote', .019)


@pytest.mark.parametrize('stage', ['direct', 'replace', 'vars', 'asdict', 'sorted_json'])
def test_numeric_client_profile_can_equal_duration(stage: str) -> None:
    """A string default does not restrict the client's valid profile types.

    Start with an explicit number. When replaying a stored record, give the
    decoder the value independently so the initial constructor cannot hide a
    second bug. Even sorted JSON must preserve this valid client number.
    """
    @dataclass(frozen=True)
    class Report(BenchmarkResult):
        mode: Union[str, float] = 'prod'

    item = Report('single_core', mode=3., measurement_seconds=3.)
    if stage != 'direct':
        object.__setattr__(item, 'mode', 3.)
        if stage == 'replace':
            item = replace(item)
        elif stage == 'sorted_json':
            item = Report(**json.loads(json.dumps(asdict(item), sort_keys=True)))
        else:
            item = Report(**(vars(item) if stage == 'vars' else asdict(item)))
    assert item.mode == item.measurement_seconds == 3.


@pytest.mark.parametrize('export', ['init', 'non_null', 'copy', 'deepcopy', 'pickle', 'label', 'verdict'])
@pytest.mark.parametrize('profile', ['prod', 10])
def test_projected_fixed_row_preserves_client_columns(export: str, profile: Any) -> None:
    """Legacy readers can filter a row, restore a copy or supply just one client value.

    Each transfer keeps elapsed time. The constructor must ignore the
    redundant duration and empty verdict independently so that an explicit
    client field cannot reset the default of the other one. A numeric
    profile also rules out a fallback based solely on incompatible types.
    """
    @dataclass(frozen=True)
    class Report(BenchmarkResult):
        mode: Union[str, float] = profile
        target_met: bool = True

    fixed = BenchmarkResult('single_core', measurement_seconds=.018, elapsed_seconds=.019)
    if export == 'init':
        row = {f.name: getattr(fixed, f.name) for f in fields(fixed) if f.init}
    elif export == 'non_null':
        row = asdict(fixed, dict_factory=lambda entries: {k: v for k, v in entries if v is not None})
    elif export == 'pickle':
        row = vars(pickle.loads(pickle.dumps(fixed)))
    elif export in ('copy', 'deepcopy'):
        row = vars(copy.copy(fixed) if export == 'copy' else copy.deepcopy(fixed))
    else:
        row = asdict(fixed)
        if export == 'label':
            row['mode'] = 'dev'
        else:
            row['target_met'] = False
    saved = Report(**row)
    assert (saved.mode, saved.target_met) == ('dev' if export == 'label' else profile, export != 'verdict')
    assert (saved.measurement_seconds, saved.elapsed_seconds) == (.018, .019)


@pytest.mark.parametrize('exclude', ['exclude_none', 'exclude_defaults'])
@pytest.mark.parametrize('profile', ['prod', 10])
def test_type_adapter_accepts_projected_fixed_result(exclude: str, profile: Any) -> None:
    """A compact Pydantic export must not replace a string or numeric profile with the duration."""
    pydantic = pytest.importorskip('pydantic', minversion='2.0')

    @dataclass(frozen=True)
    class Report(BenchmarkResult):
        mode: Union[str, float] = profile

    fixed = BenchmarkResult('single_core', measurement_seconds=.018, elapsed_seconds=.019)
    row = pydantic.TypeAdapter(BenchmarkResult).dump_python(fixed, **{exclude: True})
    assert row['mode'] == .018
    assert 'confidence_percent' not in row
    saved = pydantic.TypeAdapter(Report).validate_python(row)
    assert (saved.mode, saved.measurement_seconds, saved.elapsed_seconds) == (profile, .018, .019)


@pytest.mark.parametrize('adapter', [False, True])
@pytest.mark.parametrize('client', [False, True])
def test_type_adapter_distinguishes_compact_exports_from_client_json(adapter: bool, client: bool) -> None:
    """A compact result omits docs and null fields, while sorted client JSON can explicitly store null.

    Both the standard library and Pydantic must preserve the source values.
    Sorting erases declaration order, so the application label is essential
    for distinguishing a saved client row from the numeric duration.
    """
    @dataclass(frozen=True)
    class Report(BenchmarkResult):
        mode: str = 'prod'
        target_met: Optional[bool] = True
        host: str = 'local'

    fixed = BenchmarkResult('single_core', measurement_seconds=.018, elapsed_seconds=.019)
    item = Report('single_core', measurement_seconds=.018, mode='dev', target_met=None, host='lab')
    if adapter:
        pydantic = pytest.importorskip('pydantic', minversion='2.0')
        reader = pydantic.TypeAdapter(Report)
        if client:
            payload = json.dumps(reader.dump_python(item, mode='json'), sort_keys=True)
        else:
            payload = pydantic.TypeAdapter(BenchmarkResult).dump_json(fixed, exclude_none=True, exclude={'docs'})
        saved = reader.validate_json(payload)
    elif client:
        saved = Report(**json.loads(json.dumps(asdict(item), sort_keys=True)))
    else:
        row = {f.name: getattr(fixed, f.name) for f in fields(fixed) if f.init and getattr(fixed, f.name) is not None}
        saved = Report(**row)
    assert (saved.mode, saved.target_met, saved.host) == (('dev', None, 'lab') if client else ('prod', True, 'local'))
    assert saved.measurement_seconds == .018
    assert saved.elapsed_seconds == (item.elapsed_seconds if client else fixed.elapsed_seconds)


@pytest.mark.parametrize('adapter', [False, True])
@pytest.mark.parametrize(('name', 'default'), [('confidence_percent', 95), ('target_met', True)])
def test_type_adapter_sorted_nullable_client_field(adapter: bool, name: str, default: Any) -> None:
    """A sorted client export must keep an explicit null even when mode is inherited.

    The original order is gone and the numeric mode equals the duration.
    Prefer the declared nullable value to a non-null application default.
    """
    annotation: Any = Optional[bool] if name == 'target_met' else Optional[float]
    model: Any = make_dataclass('Report', [(name, annotation, default), ('host', str, 'local')],
                                bases=(BenchmarkResult,), frozen=True)
    item = model('single_core', measurement_seconds=2.5, host='external', **{name: None})
    assert getattr(item, name) is None
    if adapter:
        reader = pytest.importorskip('pydantic', minversion='2.0').TypeAdapter(model)
        saved = reader.validate_json(json.dumps(reader.dump_python(item, mode='json'), sort_keys=True))
        assert saved == item
    else:
        saved = model(**json.loads(json.dumps(asdict(item), sort_keys=True)))
    assert (getattr(saved, name), saved.host, saved.mode) == (None, 'external', 2.5)


@pytest.mark.parametrize('adapter', [False, True])
def test_type_adapter_preserves_labels_on_compact_failure(adapter: bool) -> None:
    """A failed run can have no elapsed time or docs in a compact export.

    Drop false values or use Pydantic's default exclusion. Even when only
    the reason and requested seconds survive, the mode is a client label.
    """
    @dataclass(frozen=True)
    class Report(BenchmarkResult):
        mode: str = 'prod'

    failed = BenchmarkResult('unknown', measurement_seconds=3, reason='unknown benchmark')
    if adapter:
        pydantic = pytest.importorskip('pydantic', minversion='2.0')
        row = pydantic.TypeAdapter(BenchmarkResult).dump_python(failed, exclude_defaults=True, exclude={'docs'})
        saved = pydantic.TypeAdapter(Report).validate_python(row)
    else:
        row = {key: value for key, value in asdict(failed).items() if value}
        saved = Report(**row)
    assert set(row).isdisjoint({'docs', 'elapsed_seconds', 'target_met'})
    assert (saved.mode, saved.reason, saved.measurement_seconds) == ('prod', failed.reason, 3)


@pytest.mark.parametrize('numeric', [False, True])
def test_replace_does_not_treat_client_arguments_as_exports(numeric: bool) -> None:
    """Arguments collected by replace belong to the client even if they resemble a filtered fixed row.

    The client's own numeric mode can equal the duration. Likewise, an
    optional verdict can be explicitly cleared while the default is true.
    """
    columns: List[Any] = [('mode', int, 10)] if numeric else [('mode', str, 'prod'), ('target_met', Optional[bool], True)]
    model: Any = make_dataclass('Report', columns, bases=(BenchmarkResult,), frozen=True)
    values: Dict[str, object] = {'mode': 3} if numeric else {'mode': 'dev', 'target_met': None}
    item = model('single_core', measurement_seconds=3, **values)
    for clone in (item, replace(item), replace(item, **values)):
        assert {key: getattr(clone, key) for key in values} == values


@pytest.mark.parametrize('decorated', [True, False])
@pytest.mark.parametrize('export', [vars, asdict])
def test_handwritten_constructor_receives_original_profile(decorated: bool, export: Any) -> None:
    """Intercept redundant settings before a client binds and validates its own keyword.

    Both an annotated dataclass and a plain subclass can accept the profile
    explicitly while forwarding remaining fields to super. Give the plain
    constructor eager annotations and only a default to identify its label
    after JSON sorting. Before 3.14, __annotate__ is just client metadata. Keep
    reflection, explicit labels, auto inputs and the caller's data intact.
    Capture the forwarded arguments before super() normalizes the record
    to check that owning mode does not hide the other measurement fields.
    """
    forwarded = []

    def initialize(self: BenchmarkResult, *args: Any, mode: str = 'prod', **kwargs: Any) -> None:
        if not isinstance(mode, str):
            raise ValueError('expected a profile name')
        forwarded.append(kwargs)
        BenchmarkResult.__init__(self, *args, **kwargs)
        object.__setattr__(self, 'mode', mode)

    if not decorated:
        initialize.__annotations__ = {}
        if sys.version_info < (3, 14):
            vars(initialize)['__annotate__'] = object()
    model: Any = type('Report', (BenchmarkResult,), {'__init__': initialize})
    if decorated:
        model.__annotations__ = {'mode': str}
        model.mode = 'prod'
        model = dataclass(frozen=True)(model)
    row = export(BenchmarkResult('single_core', measurement_seconds=3, elapsed_seconds=3.1))
    saved = model(**row)
    assert (saved.mode, saved.elapsed_seconds, row['mode']) == ('prod', 3.1, 3)
    assert model(**dict(sorted(row.items()))).mode == 'prod'
    assert model(**{**row, 'mode': 'dev'}).mode == 'dev'
    assert model(**{**row, 'mode': 'auto'}).mode == 'auto'
    automatic = BenchmarkResult('single_core', mode='auto', max_deviation_percent=3, confidence_percent=92, target_met=True)
    assert model(**export(automatic)).mode == 'auto'
    assert tuple(forwarded[-1][name] for name in _POLICY[1:]) == (3, 92, True)
    assert signature(model.__init__) == signature(initialize)
    assert getfullargspec(model.__init__) == getfullargspec(initialize)


@pytest.mark.skipif(sys.version_info < (3, 14), reason='requires deferred function annotations')
@pytest.mark.parametrize('decorated', [False, True])
def test_handwritten_constructor_can_reference_its_own_class(decorated: bool) -> None:
    """A profile adapter must let Python bind the class before resolving its name.

    Check both the direct __wrapped__ link used by decorators and
    getfullargspec, which ignores it, before the first allocation. A frozen
    dataclass also inspects its constructor before the local name is bound.
    """
    def decorate(model: type) -> type:
        return dataclass(frozen=True)(model) if decorated else model

    @decorate
    class Report(BenchmarkResult):
        def __init__(self, *args: Any, mode: str = 'prod', source: Optional[Report] = None, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            object.__setattr__(self, 'mode', mode)
            object.__setattr__(self, 'source', source)

    init: Any = Report.__init__
    original = unwrap(init)
    assert init.__wrapped__ is original
    expected = signature(original)
    assert expected.parameters['source'].annotation == Optional[Report]
    assert signature(init) == signature(init, follow_wrapped=False) == expected
    assert getfullargspec(init) == getfullargspec(original)
    assert init.__annotations__ == original.__annotations__
    assert signature(Report) == expected.replace(parameters=list(expected.parameters.values())[1:])
    row = vars(BenchmarkResult('single_core', measurement_seconds=3))
    saved: Any = Report(**row)
    assert saved.mode == 'prod'
    assert signature(saved.__init__) == signature(Report)
    child: Any = Report(**{**row, 'mode': 'dev'}, source=saved)
    assert child.mode == 'dev'
    assert child.source is saved


@pytest.mark.skipif(sys.version_info < (3, 14), reason='requires deferred function annotations')
@pytest.mark.parametrize('already_bound', [False, True])
def test_handwritten_constructor_preserves_late_annotation_bindings(already_bound: bool) -> None:
    """An unrelated annotation can be missing or rebound after the client class body.

    Use a private module namespace to change the binding without touching
    test globals. Neither string inspection nor an ordinary call should
    freeze External. A sorted export needs the type behind the Label alias
    even when External is still unknown.
    """
    from annotationlib import Format  # type: ignore[import-not-found]  # noqa: PLC0415

    namespace: Dict[str, Any] = {'BenchmarkResult': BenchmarkResult, 'Label': str}
    if already_bound:
        namespace['External'] = int
    exec("""class Report(BenchmarkResult):
    def __init__(self, *args, mode: Label = 'prod', source: External = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        object.__setattr__(self, 'mode', mode)
""", namespace)
    model = namespace['Report']
    original = unwrap(model.__init__)
    for target in (model, model.__init__):
        params = signature(target, annotation_format=Format.STRING).parameters  # type: ignore[call-arg]
        assert (params['mode'].annotation, params['source'].annotation) == ('Label', 'External')
    assert model('single_core').mode == 'prod'
    if already_bound:
        namespace['External'] = model
    row = dict(sorted(vars(BenchmarkResult('single_core', measurement_seconds=3)).items()))
    assert model(**row).mode == 'prod'
    namespace['External'] = model
    assert signature(model.__init__).parameters['source'].annotation is model
    assert getfullargspec(model.__init__) == getfullargspec(original)


def test_handwritten_constructor_keeps_function_copy_semantics() -> None:
    """Reflection and copying must keep treating an adapted constructor as a function.

    Inspect both sides of the first export, since a cached field schema
    can otherwise make an initially copyable constructor fail to copy.
    """
    class Report(BenchmarkResult):
        def __init__(self, *args: Any, mode: str = 'prod', **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            object.__setattr__(self, 'mode', mode)

    init = Report.__init__
    assert isfunction(init)
    assert copy.copy(init) is init
    assert Report(**vars(BenchmarkResult('single_core'))).mode == 'prod'
    assert copy.deepcopy(init) is init


@pytest.mark.parametrize('dispatch', ['direct', 'parent', 'wrapped'])
def test_handwritten_constructor_forwarding_to_captured_initializer(dispatch: str) -> None:
    """A captured dataclass initializer still needs docs and policy adaptation.

    Save the generated function before any allocation so calling it bypasses
    later changes on Base. A named parent call retrieves the unbound
    constructor while a replay is pending. Remove a type-only name so this
    lookup must leave annotations deferred on Python 3.14. With wraps,
    both reflection APIs must keep reporting the published base signature.
    """
    @dataclass(frozen=True)
    class Base(BenchmarkResult):
        host: str = 'local'

    initialize = Base.__init__

    class Source:
        pass

    def expose(method: Any) -> Any:
        return wraps(initialize)(method) if dispatch == 'wrapped' else method

    class Report(Base):
        @expose
        def __init__(self, *args: Any, mode: str = 'prod', source: Optional[Source] = None, **kwargs: Any) -> None:
            initialize(self, *args, **kwargs)
            object.__setattr__(self, 'mode', mode)
            object.__setattr__(self, 'source', source)

    class Child(Report):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            Report.__init__(self, *args, **kwargs)

    model = Child if dispatch == 'parent' else Report
    del Source
    row = vars(BenchmarkResult('single_core', mode='auto', confidence_percent=98, target_met=False))
    saved = model(**{**row, 'host': 'client', 'docs': {'name': 'custom'}})
    assert saved.docs == {'name': 'custom'}
    assert (saved.host, saved.mode, saved.confidence_percent, saved.target_met) == ('client', 'auto', 98, False)
    if dispatch == 'wrapped':
        assert signature(Report.__init__, follow_wrapped=False) == signature(initialize)
        assert getfullargspec(Report.__init__) == getfullargspec(initialize)
    assert replace(saved, confidence_percent=99).confidence_percent == 99


@pytest.mark.parametrize('source', ['vars', 'init', 'adapter'])
def test_type_adapter_optional_profile_on_filtered_result(source: str) -> None:
    """Filtering all nulls and docs must still preserve the client's optional profile.

    Exercise both orders of the remaining fields and validate a Pydantic
    JSON export. The caller can still set an explicit profile on that row.
    """
    @dataclass(frozen=True)
    class Report(BenchmarkResult):
        mode: Optional[str] = None  # type: ignore[assignment]

    fixed = BenchmarkResult('single_core', measurement_seconds=1.5)
    if source == 'adapter':
        pydantic = pytest.importorskip('pydantic', minversion='2.0')
        payload = pydantic.TypeAdapter(BenchmarkResult).dump_json(fixed, exclude_none=True, exclude={'docs'})
        saved = pydantic.TypeAdapter(Report).validate_json(payload)
        row = json.loads(payload)
    else:
        values = vars(fixed) if source == 'vars' else {f.name: getattr(fixed, f.name) for f in fields(fixed) if f.init}
        row = {k: v for k, v in values.items() if v is not None and k != 'docs'}
        saved = Report(**row)
    assert (saved.mode, saved.measurement_seconds) == (None, 1.5)
    assert Report(**{**row, 'mode': 'dev'}).mode == 'dev'


@pytest.mark.parametrize('annotation', [bool, 'bool'])
def test_sorted_base_row_keeps_non_nullable_client_default(annotation: Any) -> None:
    """A fixed result's empty verdict cannot replace a required boolean with None.

    Check both runtime types and postponed annotations without evaluating
    arbitrary client code to resolve a type hint.
    """
    model = make_dataclass('Report', [('target_met', annotation, True)], bases=(BenchmarkResult,), frozen=True)
    row = asdict(BenchmarkResult('single_core', measurement_seconds=2.5))
    saved = model(**json.loads(json.dumps(row, sort_keys=True)))
    assert saved.target_met is True
    assert saved.mode == 2.5


@pytest.mark.parametrize('decorator', ['stdlib', 'pydantic'])
def test_type_adapter_preserves_client_declarations(decorator: str) -> None:
    """A Pydantic dataclass must see the same client fields as a standard dataclass.

    Both Pydantic paths bypass the standard initializer. Check genuine client
    values before and after validation of a fixed result from the library.
    """
    pydantic = pytest.importorskip('pydantic', minversion='2.0')
    decorate = dataclass if decorator == 'stdlib' else pydantic.dataclasses.dataclass

    @decorate(frozen=True)
    class Report(BenchmarkResult):
        mode: str = 'prod'
        host: str = 'local'

    model: Any = Report
    client = model('single_core', mode='dev', host='remote')
    assert (client.mode, client.host) == ('dev', 'remote')
    adapter = pydantic.TypeAdapter(Report)
    row = asdict(BenchmarkResult('single_core', measurement_seconds=.018, elapsed_seconds=.019))
    for item in (adapter.validate_python(row), adapter.validate_json(json.dumps(row)), Report(**row)):
        assert (item.mode, item.host, item.elapsed_seconds) == ('prod', 'local', .019)
    assert row['mode'] == .018
    saved = adapter.validate_json(adapter.dump_json(client, warnings='error'))
    assert (saved.mode, saved.host) == ('dev', 'remote')


def test_undecorated_client_schema_before_allocation() -> None:
    """Inspecting inherited fields must not trick a later decorator into skipping new declarations.

    Check the same class before and after decoration. Only the decorated
    form should own a field table, which Pydantic uses to detect dataclasses.
    """
    class Report(BenchmarkResult):
        mode: str = 'prod'
        host: str = 'local'

    assert 'mode' not in {f.name for f in fields(Report)}
    assert '__dataclass_fields__' not in vars(Report)
    model: Any = dataclass(frozen=True)(Report)
    item = model('single_core', mode='dev', host='remote')
    assert (item.mode, item.host) == ('dev', 'remote')


def test_validation_row_preserves_client_inputs() -> None:
    """Check the pre-validation callback without an optional Pydantic installation.

    Simulate its keyword envelope with the public args and kwargs attributes.
    Only a fresh mapping may drop redundant values. Positional arguments,
    existing objects and explicit labels must be preserved.
    """
    model: Any = make_dataclass('Report', [('mode', str, 'prod')], bases=(BenchmarkResult,), frozen=True)
    schema = {'type': 'dataclass', 'post_init': True, 'schema': {'type': 'dataclass-args'}}
    hook = model.__get_pydantic_core_schema__(model, lambda _: schema)['schema']
    assert hook['type'] == 'function-before'
    prepare = hook['function']['function']
    ArgsKwargs = namedtuple('ArgsKwargs', ['args', 'kwargs'], module='pydantic_core._pydantic_core')
    fixed = BenchmarkResult('single_core', measurement_seconds=.018, elapsed_seconds=.019)
    row = asdict(fixed)
    expected = {key: value for key, value in row.items() if key != 'mode'}
    assert prepare(row) == expected
    assert prepare(ArgsKwargs((), row)) == ArgsKwargs((), expected)
    assert row == asdict(fixed)
    explicit = ArgsKwargs(('single_core',), {'mode': 'dev'})
    assert prepare(explicit) == explicit
    assert prepare(fixed) is fixed


@pytest.mark.parametrize('name', _POLICY)
def test_consumer_annotation_stays_required(name: str) -> None:
    """Do not let a newly inherited class default turn an existing required keyword into an optional one."""
    if sys.version_info < (3, 10):
        pytest.skip('keyword-only fields require Python 3.10')
    client = make_dataclass('Client', [(name, str)], bases=(BenchmarkResult,), frozen=True, kw_only=True)
    with pytest.raises(TypeError, match=name):
        client('single_core')
    assert getattr(client('single_core', **{name: 'custom'}), name) == 'custom'


@pytest.mark.parametrize('own_docs', [False, True])
def test_forwarded_generated_constructor_keeps_auto_settings(own_docs: bool) -> None:
    """Forward all arguments to a generated parent before it has any direct instances.

    This exercises constructor and field discovery for replace without a
    post-init hook that could independently normalize the measurement. A
    fixed copy should not forward any new keys to the legacy wrapper.
    """
    parent: Any = make_dataclass('Parent', [('docs', str, 'own')] if own_docs else [], bases=(BenchmarkResult,), frozen=True)
    calls = []

    class Child(parent):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls.append(set(kwargs))
            super().__init__(*args, **kwargs)

    item = Child('single_core', measurement_seconds=3)
    assert item.mode == 3
    auto = replace(item, mode='auto', target_met=False)
    assert replace(item, measurement_seconds=8).mode == 8
    assert calls[-1].isdisjoint(_POLICY)
    assert (auto.mode, auto.max_deviation_percent, auto.confidence_percent, auto.target_met) == ('auto', 5, 95, False)
    assert replace(auto, reason='saved').target_met is False


@pytest.mark.parametrize('forward', [True, False])
def test_consumer_sees_normalized_measurement_during_construction(forward: bool) -> None:
    """Check derived fields inside post-init and on return, including a wrapper forwarding to super.

    Copying the same record with a different duration and switching to auto
    must use the current call's values before client validation executes.
    """
    observed: List[Tuple[object, ...]] = []

    @dataclass(frozen=True)
    class Tagged(BenchmarkResult):
        tag: str = 'original'

        def __post_init__(self) -> None:
            observed.append((self.mode, self.max_deviation_percent, self.confidence_percent))

    class Forward(Tagged):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)

    model: Any = Forward if forward else Tagged
    fixed = model('single_core', measurement_seconds=3)
    changed = replace(fixed, measurement_seconds=8)
    auto = replace(fixed, mode='auto', max_deviation_percent=2)
    assert (fixed.mode, changed.mode, auto.mode, auto.confidence_percent) == (3, 8, 'auto', 95)
    assert observed == [(3, None, None), (8, None, None), ('auto', 2, 95)]


@dataclass(frozen=True)
class _Consumer(BenchmarkResult):
    tag: str = 'original'

    def __getstate__(self) -> Any:
        if self.benchmark == 'single_core':
            return {f.name: getattr(self, f.name) for f in fields(self)}
        return tuple(getattr(self, f.name) for f in fields(self))

    def __setstate__(self, state: Any) -> None:
        if isinstance(state, dict):
            for f in fields(self):
                object.__setattr__(self, f.name, state[f.name])
        else:
            for f, value in zip(fields(self), state):
                object.__setattr__(self, f.name, value)


def _dump_pre_auto(monkeypatch: pytest.MonkeyPatch, item: Any) -> bytes:
    """Hide the policy fields only while the client's writer inspects its schema."""
    model = type(item)
    schema = {key: member for key, member in model.__dataclass_fields__.items() if key not in _POLICY}
    with monkeypatch.context() as patch:
        patch.setattr(model, '__dataclass_fields__', schema)
        return pickle.dumps(item)


@pytest.mark.parametrize('benchmark', ['single_core', 'multi_core'], ids=['mapping', 'positional'])
@pytest.mark.parametrize('own_docs', [True, False])
@pytest.mark.parametrize('slots', [_SLOTTED, False])
def test_consumer_pickle_reads_pre_auto_layout(
    benchmark: str, monkeypatch: pytest.MonkeyPatch, own_docs: bool, slots: bool,
) -> None:
    """Replay a client reader that uses fields() for named or positional records.

    Temporarily omit the new columns from the writer's field list to
    reproduce a pre-auto pickle. Re-save both legacy and automatic records to
    ensure that selecting an older schema cannot discard newly written fields.
    Also feed the reader a row predating catalog docs. An unexpected docs
    column would shift the trailing tag or request a missing dictionary key.
    """
    columns = [('docs', str, 'custom')] if own_docs else []
    model = _archive_client('Reader', [*columns, ('tag', str, 'original')], slots,
                            vars(_Consumer)['__getstate__'], unwrap(vars(_Consumer)['__setstate__']))
    monkeypatch.setitem(globals(), 'Reader', model)
    item = model(benchmark, measurement_seconds=7, tag='saved')
    restored = pickle.loads(_dump_pre_auto(monkeypatch, item))
    assert restored.tag == 'saved'
    assert restored.mode == restored.measurement_seconds == 7
    assert restored.docs == item.docs
    auto = replace(restored, mode='auto', confidence_percent=99)
    for record in (restored, auto):
        assert asdict(pickle.loads(pickle.dumps(record))) == asdict(record)
    if not own_docs:
        row = {name: getattr(item, name) for name in (*LEGACY_RESULT_FIELDS, 'tag')}
        legacy = model.__new__(model)
        legacy.__setstate__(row if benchmark == 'single_core' else tuple(row.values()))
        assert asdict(legacy) == asdict(item)
    assert auto.mode == 'auto'
    assert auto.confidence_percent == 99


def test_inherited_client_constructor_can_set_mode() -> None:
    """An inherited client initializer must retain the same write and delete access as a direct one."""
    class Client(BenchmarkResult):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.mode = 'manual'  # type: ignore[misc,assignment]

    class Child(Client):
        pass

    item: Any = Child('single_core')
    assert item.mode == replace(item).mode == 'manual'
    del item.mode
    assert 'mode' not in vars(item)


@pytest.mark.parametrize('name', _POLICY)
def test_generated_parent_leaves_client_property_alone(name: str) -> None:
    """A generated constructor inherited by an undecorated client must not assign its read-only property."""
    parent = make_dataclass('Parent', [('tag', str, 'first')], bases=(BenchmarkResult,), frozen=True)
    client: Any = type('Client', (parent,), {name: property(lambda self: self.tag.upper())})
    item = client('single_core', measurement_seconds=3)
    assert getattr(item, name) == 'FIRST'
    assert getattr(replace(item, tag='second'), name) == 'SECOND'


@pytest.mark.parametrize('name', _POLICY)
def test_consumer_docs_and_policy_field_keep_positional_order(name: str) -> None:
    """A schema prepared for custom docs must still respect the client's other declarations."""
    client = make_dataclass('Client', [('docs', str, 'app'), ('tag', str, 'orig'), (name, str, 'manual')],
                            bases=(BenchmarkResult,), frozen=True)
    base = BenchmarkResult('single_core')
    args = legacy_result_args(base)
    result = client(*args, 'saved-docs', 'saved-tag', 'booking')
    assert legacy_result_args(result) == args
    assert (result.docs, result.tag, getattr(result, name)) == ('saved-docs', 'saved-tag', 'booking')


def test_auto_selector_from_string_enum_is_consistent() -> None:
    """String choices supplied by a configuration enum must select auto on construction and replacement too."""
    class Choice(str, Enum):
        AUTO = 'auto'

    options: Any = {'mode': Choice.AUTO, 'confidence_percent': 90}
    for result in (BenchmarkResult('single_core', **options), replace(BenchmarkResult('single_core'), **options)):
        assert (result.mode, result.max_deviation_percent, result.confidence_percent) == ('auto', 5, 90)
        assert type(result.mode) is str


@pytest.mark.parametrize('kind', ['base', 'derived', 'slots'])
def test_type_adapter_derives_defaults_from_saved_measurement(kind: str) -> None:
    """Pydantic loads dictionaries without invoking __init__, including older records missing mode."""
    pydantic = pytest.importorskip('pydantic', minversion='2.0')
    if kind == 'slots' and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10')
    model = BenchmarkResult if kind == 'base' else make_dataclass(
        'Tagged', [('tag', str, 'saved')], bases=(BenchmarkResult,), frozen=True, **_slot_options(kind == 'slots'),
    )
    adapter = pydantic.TypeAdapter(model)
    fixed = adapter.validate_python({'benchmark': 'single_core', 'measurement_seconds': 7})
    assert fixed.mode == 7
    auto = adapter.validate_python({'benchmark': 'single_core', 'mode': 'auto'})
    assert (auto.mode, auto.max_deviation_percent, auto.confidence_percent) == ('auto', 5, 95)
    edited = replace(auto, confidence_percent=99, target_met=True)
    assert adapter.validate_json(adapter.dump_json(edited)) == edited
    # A repeated schema reference must go through the same normalization.
    pair = pydantic.TypeAdapter(Tuple[model, model])  # type: ignore[valid-type]
    first, second = pair.validate_python([{'benchmark': 'single_core', 'measurement_seconds': 7},
                                         {'benchmark': 'single_core', 'mode': 'auto'}])
    assert first.mode == 7
    assert second.confidence_percent == 95


@pytest.mark.parametrize('slots', [False, _SLOTTED])
@pytest.mark.parametrize('allocator', [BenchmarkResult, object])
@pytest.mark.parametrize('mixin', [True, False])
def test_custom_allocator_can_forward_only_the_class(slots: bool, allocator: Any, mixin: bool) -> None:
    """A cooperative allocator can omit all arguments when asking the base to allocate storage.

    The generated initializer still needs the auto keywords and must populate
    slotted records for both direct construction and dataclasses.replace.
    """
    def allocate(cls: Any, *_args: Any, **_kwargs: Any) -> BenchmarkResult:
        return allocator.__new__(cls)

    namespace = {'__new__': allocate}
    bases = (type('Mixin', (), namespace), BenchmarkResult) if mixin else (BenchmarkResult,)
    client = make_dataclass('Client', [], bases=bases, frozen=True,
                            namespace={} if mixin else namespace, **_slot_options(slots))
    item = client('single_core', measurement_seconds=7)
    assert asdict(item)['mode'] == 7
    assert replace(item, mode='auto').confidence_percent == 95
    assert client('single_core', mode='auto', confidence_percent=98).confidence_percent == 98


@pytest.mark.parametrize('slots', [False, _SLOTTED])
def test_manual_allocation_accepts_auto_on_init(slots: bool) -> None:
    """Call __new__ without data so no outer allocator can prepare the auto keywords for __init__."""
    direct: Any = make_dataclass('Direct', [], bases=(BenchmarkResult,), frozen=True, **_slot_options(slots))
    blank = direct.__new__(direct)
    blank.__init__('single_core', mode='auto')
    assert (blank.mode, blank.confidence_percent) == ('auto', 95)


@pytest.mark.parametrize('when', ['early', 'post'])
def test_client_assignment_survives_initialization(when: str) -> None:
    """Keep a pre-existing client attribute set before super or during post-init, including on a copy."""
    class Early(BenchmarkResult):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.mode = 'app'  # type: ignore[misc,assignment]
            super().__init__(*args, **kwargs)

    @dataclass(frozen=True)
    class Late(BenchmarkResult):
        def __post_init__(self) -> None:
            object.__setattr__(self, 'mode', 'app')

    model: Any = Early if when == 'early' else Late
    item = model('single_core')
    assert item.mode == replace(item).mode == 'app'


@pytest.mark.parametrize('name', _POLICY)
@pytest.mark.parametrize('kind', ['direct', 'parent', 'post_init'])
@pytest.mark.parametrize('slots', [_SLOTTED, False])
def test_early_client_assignment_survives_generated_init(name: str, kind: str, slots: bool) -> None:
    """A value installed before super must survive initialization and replace.

    Inheriting a new slot moves that value out of vars(). Exercise both
    base and generated constructors, including validation inside post-init.
    """
    def validate(record: Any) -> None:
        assert getattr(record, name) == 'client'

    def init(record: Any, *args: Any, **kwargs: Any) -> None:
        object.__setattr__(record, name, 'client')
        parent.__init__(record, *args, **kwargs)

    options = _slot_options(slots)
    parent: Any = BenchmarkResult
    if kind == 'direct':
        client: Any = make_dataclass('Client', [], bases=(parent,), frozen=True, namespace={'__init__': init}, **options)
    else:
        attrs = {'__post_init__': validate} if kind == 'post_init' else {}
        parent = make_dataclass('Parent', [('host', str, 'local')], bases=(parent,), frozen=True, namespace=attrs, **options)
        client = type('Client', (parent,), {'__init__': init})
    item = client('single_core', measurement_seconds=5)
    assert getattr(item, name) == 'client'
    assert getattr(replace(item, reason='saved'), name) == 'client'


@pytest.mark.parametrize('protocol', range(pickle.HIGHEST_PROTOCOL + 1))
@pytest.mark.parametrize('slots', [_SLOTTED, False])
def test_first_read_of_client_owned_archive(monkeypatch: pytest.MonkeyPatch, protocol: int, slots: bool) -> None:
    """Read a positional pre-auto record before the destination class has ever been instantiated.

    A fresh class under the same global name emulates a program restart.
    Plain clients use a custom reader, while slotted ones have a stock
    reader and a mode field of their own. Both own their docs.
    """
    columns = [('docs', str, 'local'), ('tag', str, 'initial')]
    attrs: Any = {'__module__': __name__}
    options: Any = {}
    if slots:
        columns.append(('mode', str, 'client'))
        options['slots'] = True
    else:
        attrs['__getstate__'] = vars(_Consumer)['__getstate__']
        attrs['__setstate__'] = unwrap(vars(_Consumer)['__setstate__'])
    base = BenchmarkResult('multi_core', measurement_seconds=7)
    payload = [*legacy_result_args(base), 'original', 'saved']
    if slots:
        payload.append('custom')
    source = type('ColdClient', (), {'__module__': __name__, '__getstate__': lambda _self: payload})
    monkeypatch.setattr(sys.modules[__name__], 'ColdClient', source, raising=False)
    archive = pickle.dumps(source(), protocol)
    target = make_dataclass('ColdClient', columns, bases=(BenchmarkResult,), frozen=True, namespace=attrs, **options)
    monkeypatch.setattr(sys.modules[__name__], 'ColdClient', target)
    item = pickle.loads(archive)
    assert legacy_result_args(item) == legacy_result_args(base)
    assert (item.docs, item.tag, item.mode) == ('original', 'saved', 'custom' if slots else 7)
    assert item.max_deviation_percent is item.confidence_percent is item.target_met is None


@pytest.mark.parametrize('declared', [True, False])
def test_client_can_assign_its_attribute_after_construction(declared: bool) -> None:
    """Plain subclasses could store their own attributes even without overriding the constructor."""
    attrs: Any = {'__annotations__': {'mode': str}} if declared else {}
    client: Any = type('Client', (BenchmarkResult,), attrs)
    item = client('single_core')
    item.mode = 'manual'
    assert item.mode == 'manual'
    del item.mode
    assert 'mode' not in vars(item)


@pytest.mark.parametrize('slots', [_SLOTTED, False])
@pytest.mark.parametrize('publish', [True, False])
def test_wrapped_initializer_keeps_policy_fields(slots: bool, publish: bool) -> None:
    """Exercise constructor tracing with either functools.wraps or a closure alone.

    The decorator must still run once per instance while the inherited
    measurement fields stay readable by repr, asdict and replace.
    """
    model: Any = make_dataclass('Client', [], bases=(BenchmarkResult,), frozen=True, **_slot_options(slots))
    init = model.__init__
    calls = []

    def trace(self: Any, *args: Any, **kwargs: Any) -> None:
        calls.append(self)
        init(self, *args, **kwargs)

    model.__init__ = wraps(init)(trace) if publish else trace
    item = model('single_core', measurement_seconds=8)
    assert asdict(item)['mode'] == 8
    assert 'mode=8' in repr(item)
    auto = replace(item, mode='auto')
    assert auto.confidence_percent == 95
    assert calls == [item, auto]


class _ClientMeta(type):
    def __init__(cls, *args: Any) -> None:
        super().__init__(*args)


@pytest.mark.parametrize('meta', [type, ABCMeta, _ClientMeta])
@pytest.mark.parametrize('layout', ['direct', 'inherited', 'both'])
def test_module_level_constructor_tracing(monkeypatch: pytest.MonkeyPatch, layout: str, meta: type) -> None:
    """A logger forwarding to a module global must preserve explicit auto keywords, also on replace.

    Install the original initializer in the logger's globals, so there is
    neither a closure pointing to it nor a functools.wraps link. Remove
    the annotation's name before copying to simulate a type-only import
    on Python 3.14+, where annotations are evaluated lazily. Creating the
    parent after the child also exercises two layers of replay adapters.
    Neither an inherited nor an ordinary metaclass initializer hides the logger.
    """
    parent: Any = dataclass(frozen=True)(meta('Logged', (BenchmarkResult,), {}))
    calls = []

    class ClientOption:
        pass

    def trace(self: Any, *args: Any, **kwargs: ClientOption) -> None:
        calls.append(self)
        _logged_init(self, *args, **kwargs)

    monkeypatch.setitem(globals(), '_logged_init', parent.__init__)
    parent.__init__ = trace
    model = parent if layout == 'direct' else type('Child', (parent,), {})
    item = model('single_core', measurement_seconds=7, mode='auto', confidence_percent=99, target_met=True)
    expected = [item]
    if layout == 'both':
        expected.append(parent('single_core'))
    del ClientOption
    clone = replace(item, max_deviation_percent=2)
    assert (item.mode, item.confidence_percent, item.target_met) == ('auto', 99, True)
    assert (clone.mode, clone.max_deviation_percent, clone.confidence_percent, clone.target_met) == ('auto', 2, 99, True)
    assert calls == [*expected, clone]


def test_replay_respects_a_metaclass_initializer_descriptor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Copying a row must honor a metaclass that intercepts class-level constructor lookup.

    Install the property after the first row so it intercepts the adapted
    initializer without affecting dataclass creation.
    """
    class Meta(type):
        pass

    @dataclass(frozen=True)
    class Client(BenchmarkResult, metaclass=Meta):
        tag: str = 'host'

    # On 3.8 and 3.9 only the base signature describes the adapted keywords.
    client: Type[BenchmarkResult] = Client
    item = client('single_core', mode='auto')
    original = Client.__init__
    seen = []

    def lookup(owner: type) -> Any:
        seen.append(owner)
        return original

    monkeypatch.setattr(Meta, '__init__', property(lookup))
    assert replace(item).mode == 'auto'
    assert seen == [Client]


@pytest.mark.parametrize('wrapped', [False, True])
def test_shared_validation_schema_keeps_the_measurement_callback(wrapped: bool) -> None:
    """Model the reference Pydantic uses for repeated results without requiring the optional dependency.

    Both direct and repeated records must pass through the public schema's
    normalizer. It must run inside client validators, with the shared
    reference staying on the outermost schema. Progress has no measurement
    fields, so callers must retain the same schema for later updates.
    """
    original: Any = {'type': 'dataclass'}
    if wrapped:
        original = {'type': 'function-after', 'schema': {'type': 'function-wrap', 'schema': original}}
    original['ref'] = 'result'
    progress: Any = Progress
    assert progress.__get_pydantic_core_schema__(Progress, lambda _: original) is original
    hook: Any = BenchmarkResult
    schema = hook.__get_pydantic_core_schema__(BenchmarkResult, lambda _: original)
    assert schema['ref'] == 'result'
    if wrapped:
        assert schema['type'] == 'function-after'
        assert schema['schema']['type'] == 'function-wrap'
        schema = schema['schema']['schema']
    assert schema['type'] == 'function-wrap'
    assert 'ref' not in schema['schema']
    item = BenchmarkResult('single_core', measurement_seconds=8)
    object.__setattr__(item, 'mode', 60)
    normalize = schema['function']['function']
    assert normalize(item, lambda value: value).mode == 60
    assert normalize({}, lambda _value: item).mode == 8


@pytest.mark.parametrize('decorator', ['stdlib', 'pydantic'])
def test_type_adapter_resolves_measurement_before_client_validation(decorator: str) -> None:
    """An application validator must see the same mode and targets as the caller.

    Nest after and wrap validators and use both a legacy mapping and new
    JSON. Checking inside the validators catches normalization that runs late.
    """
    pydantic = pytest.importorskip('pydantic', minversion='2.0')
    decorate = dataclass if decorator == 'stdlib' else pydantic.dataclasses.dataclass
    seen = []

    @decorate(frozen=True)
    class Logged(BenchmarkResult):
        @pydantic.model_validator(mode='wrap')
        @classmethod
        def check(cls, row: Any, handler: Any) -> Any:
            record = handler(row)
            seen.append(record.mode)
            return record

        @pydantic.model_validator(mode='after')
        def validate_goal(self) -> Any:
            seen.append((self.max_deviation_percent, self.confidence_percent))
            return self

    adapter = pydantic.TypeAdapter(Logged)
    fixed = adapter.validate_python({'benchmark': 'single_core', 'measurement_seconds': 9})
    auto = adapter.validate_json('{"benchmark": "single_core", "mode": "auto"}')
    assert seen == [9, (None, None), 'auto', (5, 95)]
    assert fixed.mode == 9
    assert (auto.mode, auto.max_deviation_percent, auto.confidence_percent) == ('auto', 5, 95)


@pytest.mark.parametrize('own_docs', [True, False])
def test_plain_child_of_generated_parent_owns_its_mode(own_docs: bool) -> None:
    """A generated parent must leave the child's mode alone both before and after super, with either docs owner."""
    parent: Any = make_dataclass('Parent', [('docs', str, 'local')] if own_docs else [], bases=(BenchmarkResult,), frozen=True)

    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        self.mode = 'manual'
        super(client, self).__init__(*args, **kwargs)

    client: Any = type('Client', (parent,), {'__init__': init})
    item = client('single_core', measurement_seconds=7)
    assert item.mode == replace(item).mode == 'manual'
    item.mode = 'custom'
    assert item.mode == 'custom'


@pytest.mark.parametrize('slots', [_SLOTTED, False])
def test_client_computes_duration_in_post_init(slots: bool) -> None:
    """Do not read deferred slots too early or publish the previous duration after a client computes it."""
    def convert(self: Any) -> None:
        object.__setattr__(self, 'measurement_seconds', self.duration_ms / 1000)

    model = make_dataclass('Derived', [('measurement_seconds', float, field(init=False)), ('duration_ms', int, 2000)],
                           bases=(BenchmarkResult,), frozen=True, namespace={'__post_init__': convert}, **_slot_options(slots))
    item = model('single_core')
    assert item.mode == item.measurement_seconds == 2
    updated = replace(item, duration_ms=7000)
    assert updated.mode == updated.measurement_seconds == 7
    assert replace(updated, mode='auto').mode == 'auto'


@pytest.mark.parametrize('protocol', [0, 1])
@pytest.mark.parametrize('automatic', [True, False])
def test_first_copy_after_legacy_pickle_preserves_or_switches_policy(
    monkeypatch: pytest.MonkeyPatch, protocol: int, automatic: bool,
) -> None:
    """Protocols 0 and 1 bypass __new__. Replace must work before any normal instance prepares the class.

    Swap in a newly declared class under the writer's name to simulate a
    different interpreter reading an automatic record or a pre-auto dictionary.
    Record the first call to ensure an old record sends no implicit policy
    keywords to a wrapper, even though new fields are publicly initializable.
    """
    calls = []

    def model() -> Any:
        parent = make_dataclass('Parent', [('tag', str, 'original')], bases=(BenchmarkResult,), frozen=True)

        def trace(self: Any, *args: Any, **kwargs: Any) -> None:
            calls.append(set(kwargs))
            super(cls, self).__init__(*args, **kwargs)

        cls: Any = type('Cold', (parent,), {'__module__': __name__, '__init__': trace})
        monkeypatch.setitem(globals(), 'Cold', cls)
        return cls

    item = model()('single_core', measurement_seconds=7, tag='saved', mode='auto',
                   max_deviation_percent=3, confidence_percent=99, target_met=True)
    if not automatic:
        for key in _POLICY:
            del vars(item)[key]
    data = pickle.dumps(item, protocol)
    model()
    calls.clear()
    restored = pickle.loads(data)
    clone = replace(restored, reason='copied') if automatic else replace(restored, mode='auto')
    assert (clone.mode, clone.measurement_seconds, clone.tag) == ('auto', 7, 'saved')
    assert (clone.max_deviation_percent, clone.confidence_percent, clone.target_met) == (
        (3, 99, True) if automatic else (5, 95, None)
    )
    assert calls[0].intersection(_POLICY) == (set(_POLICY) if automatic else {'mode'})


@pytest.mark.parametrize('kind', ['method', 'slot', 'annotation'])
@pytest.mark.parametrize('generated', [False, True])
def test_client_attributes_do_not_participate_in_result_identity(kind: str, generated: bool) -> None:
    """Ignore a client's unrelated mode in inherited repr, equality and hashing.

    The parent generated those methods before seeing the subclass. An unset
    slot must be safe to log, and assigning to a client's mutable attribute
    must not invalidate a dictionary that already contains the result.
    """
    parent = (make_dataclass('Parent', [('tag', str, 'saved')], bases=(BenchmarkResult,), frozen=True)
              if generated else BenchmarkResult)
    attrs: Any = {'method': {'mode': lambda self: self.benchmark},
                  'slot': {'__slots__': ('mode',)}, 'annotation': {'__annotations__': {'mode': str}}}[kind]
    client: Any = type('Client', (parent,), attrs)
    item = client('single_core')
    other = replace(item)
    assert item == other
    assert item != replace(item, measurement_seconds=8)
    assert 'mode=' not in repr(item)
    cached = {item: 'saved'}
    assert cached[other] == 'saved'
    if kind != 'method':
        item.mode = 'manual'
        assert item == other
        assert cached[item] == 'saved'
        del item.mode
        assert cached[item] == 'saved'
        assert 'mode=' not in repr(item)
    if generated:
        assert item != replace(item, tag='new')
        assert "tag='saved'" in repr(item)


@pytest.mark.parametrize('name', _POLICY[1:])
def test_post_init_owns_computed_client_values(name: str) -> None:
    """Do not clear a value computed by an existing post-init hook when the mode stays numeric."""
    @dataclass(frozen=True)
    class Client(BenchmarkResult):
        def __post_init__(self) -> None:
            object.__setattr__(self, name, self.score is not None and self.score > 10)

    item = Client('single_core', score=11)
    assert getattr(item, name) is getattr(replace(item), name) is True
    assert getattr(replace(item, score=4), name) is False


@pytest.mark.parametrize('slots', [False, _SLOTTED])
def test_policy_fields_accept_input_before_first_instance(slots: bool) -> None:
    """A loader caching init fields before its first result must retain the complete auto record."""
    model = make_dataclass('Client', [('tag', str, 'saved')], bases=(BenchmarkResult,), frozen=True, **_slot_options(slots))
    record = dict(benchmark='single_core', measurement_seconds=8, mode='auto',
                  max_deviation_percent=3, confidence_percent=90, target_met=True)
    assert {f.name for f in fields(BenchmarkResult) if f.init} >= set(_POLICY)
    schema = {f.name: f.default for f in fields(model) if f.init}
    item = model(**{key: value for key, value in record.items() if key in schema})
    assert (item.mode, item.max_deviation_percent, item.confidence_percent, item.target_met) == ('auto', 3, 90, True)
    assert schema == {f.name: f.default for f in fields(model) if f.init}


@pytest.mark.parametrize('generated', [True, False])
def test_mutable_client_attributes_keep_dictionary_keys_stable(generated: bool) -> None:
    """Legacy undecorated clients can set even unhashable attributes without altering value semantics."""
    parent = make_dataclass('Parent', [], bases=(BenchmarkResult,), frozen=True) if generated else BenchmarkResult
    client: Any = type('Client', (parent,), {})
    item, other = client('single_core'), client('single_core')
    cache = {item: 'saved'}
    for name in _POLICY:
        setattr(item, name, {'application': name})
        assert cache[item] == cache[other] == 'saved'
        assert item == other
        delattr(item, name)
        assert cache[item] == 'saved'
    assert item != replace(item, measurement_seconds=3)


def test_dynamic_application_mode_does_not_activate_auto() -> None:
    """A legacy initializer can set mode to the literal auto without enabling a measurement policy on copy."""
    class Client(BenchmarkResult):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.mode = 'auto'  # type: ignore[misc]

    item = Client('single_core')
    clone = replace(item)
    assert clone.mode == item.mode == 'auto'
    assert clone.confidence_percent is clone.max_deviation_percent is None
    assert clone == item


class _Profile(Enum):
    LOCAL = 1


class _Priority(IntEnum):
    HIGH = 2


@pytest.mark.parametrize('slots', [False, _SLOTTED])
@pytest.mark.parametrize('profile', ['performance', _Profile.LOCAL, _Priority.HIGH])
def test_copy_result_with_computed_mode(slots: bool, profile: Any) -> None:
    """Changing an unrelated field must retain the goal hidden by an application label.

    The hook computes its own mode on each construction. Check direct
    dictionary replay as well as replace, including an explicit switch to
    a numeric duration that must clear all three automatic values. Even
    integer-valued enums are client labels when installed by the hook.
    """
    def label(item: Any) -> None:
        object.__setattr__(item, 'mode', profile)

    model: Any = make_dataclass('Report', [('host', str, 'local')], bases=(BenchmarkResult,), frozen=True,
                                namespace={'__post_init__': label}, **_slot_options(slots))
    item = replace(model('single_core', measurement_seconds=8), mode='auto', max_deviation_percent=4,
                   confidence_percent=97, target_met=False)
    assert item.mode is profile
    assert (item.max_deviation_percent, item.confidence_percent, item.target_met) == (4, 97, False)
    clone = replace(item, host='server')
    assert asdict(clone) == {**asdict(item), 'host': 'server'}
    assert asdict(model(**asdict(item))) == asdict(item)
    fixed = replace(item, mode=3, measurement_seconds=3)
    assert fixed.mode == item.mode
    assert fixed.max_deviation_percent is fixed.confidence_percent is fixed.target_met is None


@pytest.mark.parametrize('profile', ['performance', _Profile.LOCAL, _Priority.HIGH])
@pytest.mark.parametrize('mode', [3, 'auto'])
def test_type_adapter_copy_with_validated_constructor(profile: Any, mode: Any) -> None:
    """Pydantic dataclasses validate replace arguments before calling the client hook.

    A label installed after validation must survive a second validation
    while preserving the original fixed or automatic measurement.
    """
    pydantic = pytest.importorskip('pydantic', minversion='2.0')

    @pydantic.dataclasses.dataclass(frozen=True)
    class Report(BenchmarkResult):
        tag: str = 'original'

        def __post_init__(self) -> None:
            object.__setattr__(self, 'mode', profile)

    item: Any = Report('single_core', measurement_seconds=3, mode=mode, max_deviation_percent=4,
                       confidence_percent=97, target_met=False)
    clone = replace(item, tag='saved')
    assert clone.mode is profile
    assert asdict(clone) == {**asdict(item), 'tag': 'saved'}
    assert clone.confidence_percent == (97 if mode == 'auto' else None)


@pytest.mark.parametrize('label', ['performance', 'auto'])
@pytest.mark.parametrize('post_init', [False, True])
def test_type_adapter_keeps_client_labels_distinct_from_auto(label: str, post_init: bool) -> None:
    """A client label alone cannot enable automatic measurement or invalidate the model's own JSON.

    Cover both kinds of initializer. Pydantic calls post-init when loading,
    but bypasses a regular constructor, so compare the common public data.
    """
    pydantic = pytest.importorskip('pydantic', minversion='2.7')

    @dataclass(frozen=True)
    class Hook(BenchmarkResult):
        def __post_init__(self) -> None:
            object.__setattr__(self, 'mode', label)

    class Plain(BenchmarkResult):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.mode = label  # type: ignore[misc]

    model: Any = Hook if post_init else Plain
    adapter = pydantic.TypeAdapter(model)
    fixed = model('single_core', measurement_seconds=8)
    assert fixed.mode == label
    restored = adapter.validate_json(adapter.dump_json(fixed, warnings='error'))
    assert restored.mode == (label if post_init else 8)
    assert restored.measurement_seconds == 8
    assert restored.max_deviation_percent is restored.confidence_percent is restored.target_met is None


@pytest.mark.parametrize('name', ['mode', 'target_met'])
def test_type_adapter_respects_post_init_on_new_and_existing_records(name: str) -> None:
    """Pydantic must neither overwrite a hook's computed value nor mutate a frozen dictionary key."""
    pydantic = pytest.importorskip('pydantic', minversion='2.0')

    @dataclass(frozen=True)
    class Client(BenchmarkResult):
        def __post_init__(self) -> None:
            object.__setattr__(self, name, 'performance' if name == 'mode' else bool(self.score))

    expected = 'performance' if name == 'mode' else True
    item = Client('single_core', score=10)
    cache = {item: 'stored'}
    adapter = pydantic.TypeAdapter(Client)
    assert adapter.validate_python(item) is item
    assert getattr(item, name) == expected
    assert cache[item] == 'stored'
    loaded = adapter.validate_python({'benchmark': 'single_core', 'score': 10})
    assert getattr(loaded, name) == expected


@pytest.mark.parametrize('name', _POLICY)
@pytest.mark.parametrize('mode', [3, 'auto'])
@pytest.mark.parametrize('before', [False, True])
def test_type_adapter_round_trips_computed_client_labels(name: str, mode: Any, before: bool) -> None:
    """An undeclared client label must not make the adapter reject its own output.

    Exercise strict serialization as well as decoding. The hook reconstructs
    its label, and the other automatic settings must survive unchanged.
    A before validator adds an extra layer around the dataclass arguments.
    """
    pydantic = pytest.importorskip('pydantic', minversion='2.7')

    @dataclass(frozen=True)
    class Report(BenchmarkResult):
        profile: str = 'performance'

        if before:
            @pydantic.model_validator(mode='before')
            @classmethod
            def validate_row(cls, record: Any) -> Any:
                return record

        def __post_init__(self) -> None:
            object.__setattr__(self, name, self.profile)

    item = replace(Report('single_core', measurement_seconds=3), mode=mode, confidence_percent=97,
                   max_deviation_percent=4, target_met=False)
    adapter = pydantic.TypeAdapter(Report)
    restored = adapter.validate_json(adapter.dump_json(item, warnings='error'))
    assert getattr(restored, name) == 'performance'
    assert asdict(restored) == asdict(item)


@pytest.mark.parametrize('mode', [3, 'auto'])
def test_post_init_schema_preserves_client_serializers(mode: Any) -> None:
    """Check serializer selection and exported inputs without an optional Pydantic install.

    Model the schema beneath a before validator. A custom serializer must
    win over the fallback, and unrelated fields must be left alone.
    """
    client: Any = make_dataclass('Report', [('profile', str, 'performance')], bases=(BenchmarkResult,), frozen=True,
                                 namespace={'__post_init__': lambda self: object.__setattr__(self, 'mode', self.profile)})
    custom = {'type': 'function-plain', 'function': str}
    members: Any = {name: {} for name in (*_POLICY, 'profile')}
    members['mode'] = {'type': 'default', 'schema': {'type': 'float'}}
    members['confidence_percent']['serialization'] = custom
    arguments = {'type': 'dataclass-args', 'fields': [{'name': k, 'schema': v} for k, v in members.items()]}
    validator = {'type': 'function-before', 'schema': arguments}
    schema = {'type': 'dataclass', 'post_init': True, 'schema': validator}
    client.__get_pydantic_core_schema__(client, lambda _: schema)
    assert members['profile'] == {}
    assert members['confidence_percent']['serialization'] is custom
    item = replace(client('single_core', measurement_seconds=3), mode=mode, max_deviation_percent=4, target_met=False)
    assert item.mode == 'performance'
    for name, expected in [('mode', mode), ('max_deviation_percent', 4 if mode == 'auto' else None),
                           ('target_met', False if mode == 'auto' else None)]:
        serialize = members[name]['serialization']['function']
        assert serialize(item, getattr(item, name), SimpleNamespace(field_name=name)) == expected


@pytest.mark.parametrize('slots', [False, _SLOTTED])
def test_generated_constructor_advertises_measurement_keywords(slots: bool) -> None:
    """A loader using inspect.signature before its first row must bind all auto keys without shifting a client field."""
    model = make_dataclass('Client', [('tag', str, 'saved')], bases=(BenchmarkResult,), frozen=True, **_slot_options(slots))
    parameters = signature(model)
    public = {f.name for f in fields(BenchmarkResult) if f.init}
    assert set(_POLICY) <= public.intersection(parameters.parameters)
    bound = parameters.bind('single_core', measurement_seconds=8, mode='auto',
                            max_deviation_percent=3, confidence_percent=90, target_met=True)
    item = model(*bound.args, **bound.kwargs)
    assert item.mode == 'auto'
    assert signature(model) == parameters
    assert all(parameters.parameters[k].kind == Parameter.KEYWORD_ONLY for k in _POLICY)
    assert parameters.parameters['tag'].kind == Parameter.POSITIONAL_OR_KEYWORD


def test_client_keeps_explicit_methods_and_disabled_hash() -> None:
    """Adapting inherited methods must leave client equality, repr and an explicit unhashable type intact."""
    class Client(BenchmarkResult):
        __hash__ = None  # type: ignore[assignment]

        def mode(self) -> str:  # type: ignore[override]
            return 'local'

        def __repr__(self) -> str:
            return self.mode()

        def __eq__(self, other: object) -> bool:
            return isinstance(other, Client)

    item = Client('single_core')
    assert item == Client('multi_core')
    assert repr(item) == 'local'
    with pytest.raises(TypeError, match='unhashable'):
        hash(item)


def test_client_post_init_can_read_its_declared_mode() -> None:
    """A generated subclass declaring a mode of its own still needs its validation hook to run once."""
    observed = []

    def validate(self: Any) -> None:
        observed.append(self.mode)

    client = make_dataclass('Client', [('mode', str, 'normal')], bases=(BenchmarkResult,), frozen=True,
                            namespace={'__post_init__': validate})
    item = client('single_core')
    updated = replace(item, mode='fast')
    assert (item.mode, updated.mode) == ('normal', 'fast')
    assert observed == ['normal', 'fast']


@pytest.mark.parametrize('aggregate', [False, True])
def test_type_adapter_accepts_existing_subclass_without_mutation(aggregate: bool) -> None:
    """Base and suite validators both accept subclass instances and must leave client data and hashes intact."""
    pydantic = pytest.importorskip('pydantic', minversion='2.0')

    @dataclass(frozen=True)
    class Scored(BenchmarkResult):
        def __post_init__(self) -> None:
            object.__setattr__(self, 'target_met', bool(self.score))

    item = Scored('single_core', score=12)
    cached = {item: 'saved'}
    if aggregate:
        suite = pydantic.TypeAdapter(SuiteResult).validate_python({'results': (item,), 'aggregated_scores': {}})
        restored = suite.results[0]
    else:
        restored = pydantic.TypeAdapter(BenchmarkResult).validate_python(item)
    assert restored is item
    assert item.target_met is True
    assert cached[item] == 'saved'


def test_signature_preserves_inherited_docs_with_deferred_annotations() -> None:
    """Building a generated initializer must not eagerly resolve a mixin's annotations.

    Python 3.14.3 inspects a constructor while the consumer's docs
    annotation is still deferred. Keep both that positional field and
    the keyword-only measurement input in the resulting signature.
    """
    mixin = make_dataclass('Label', [('docs', str)], frozen=True)
    model = make_dataclass('Client', [], bases=(BenchmarkResult, mixin), frozen=True)
    assert signature(model).parameters['mode'].kind == Parameter.KEYWORD_ONLY
    bound = signature(model).bind('manual', 'single_core', mode='auto')
    item = model(*bound.args, **bound.kwargs)
    assert (item.docs, item.benchmark, item.mode) == ('manual', 'single_core', 'auto')


@pytest.mark.parametrize('slots', [False, _SLOTTED])
@pytest.mark.parametrize('by_name', [False, True])
def test_explicit_parent_call_sets_all_measurement_fields(
    monkeypatch: pytest.MonkeyPatch, slots: bool, by_name: bool,
) -> None:
    """A legacy child may name Parent.__init__ directly instead of binding through super.

    Register the temporary type so pickle really reads the initialized
    slots. A field called instance must not collide with the receiver,
    whether the latter is passed by position or by its original name.
    """
    parent: Any = make_dataclass('Parent', [('instance', str, 'client')], bases=(BenchmarkResult,),
                                 frozen=True, **_slot_options(slots))

    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        if by_name:
            parent.__init__(self=self, **kwargs)
        else:
            parent.__init__(self, *args, **kwargs)

    child: Any = type('DirectChild', (parent,), {'__module__': __name__, '__init__': init})
    monkeypatch.setitem(globals(), 'DirectChild', child)
    item = child(benchmark='single_core', measurement_seconds=7)
    assert replace(item, instance='vm3').instance == 'vm3'
    assert 'mode=7' in repr(item)
    assert asdict(item)['mode'] == replace(item).mode == 7
    assert pickle.loads(pickle.dumps(item)).mode == 7
    auto = replace(item, mode='auto', confidence_percent=97)
    assert (auto.mode, auto.confidence_percent, auto.max_deviation_percent) == ('auto', 97, 5)
    assert replace(auto).confidence_percent == 97


def test_type_adapter_does_not_renormalize_custom_constructor() -> None:
    """Even validating an exact instance twice must preserve custom fields set after super().__init__."""
    pydantic = pytest.importorskip('pydantic', minversion='2.0')

    @dataclass(frozen=True)
    class Client(BenchmarkResult):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            object.__setattr__(self, 'target_met', bool(self.score))

    item = Client('single_core', score=8)
    adapter = pydantic.TypeAdapter(Client)
    assert adapter.validate_python(adapter.validate_python(item)) is item
    assert item.target_met is True


@pytest.mark.parametrize('mixin', [False, True])
def test_inherited_or_traced_post_init_sees_and_keeps_values(mixin: bool) -> None:
    """An inherited validation hook or a traced initializer must see defaults once and retain its own output."""
    seen = []

    def record(self: Any) -> None:
        seen.append((self.mode, self.confidence_percent))
        object.__setattr__(self, 'mode', 'fast')
        object.__setattr__(self, 'target_met', bool(self.score))

    hooks = {'__post_init__': record}
    bases = (type('Recorder', (), hooks), BenchmarkResult) if mixin else (BenchmarkResult,)
    model: Any = make_dataclass('Client', [], bases=bases, frozen=True, namespace={} if mixin else hooks)
    if not mixin:
        init = model.__init__

        @wraps(init)
        def trace(self: Any, *args: Any, **kwargs: Any) -> None:
            init(self, *args, **kwargs)

        model.__init__ = trace

    item = model('single_core', measurement_seconds=8, score=1)
    clone = replace(item, mode='auto')
    assert seen == [(8, None), ('auto', 95)]
    for snapshot in (item, clone):
        assert (snapshot.mode, snapshot.target_met) == ('fast', True)


@pytest.mark.parametrize('benchmark', ['single_core', 'multi_core'])
def test_old_archive_with_client_mode_property(monkeypatch: pytest.MonkeyPatch, benchmark: str) -> None:
    """A client property removes mode but leaves three new columns to skip in pre-auto dicts and tuples.

    Use the same reflective reader with matching old writer fields. A shifted
    tuple silently moves the tag into the first percentage column.
    """
    model: Any = make_dataclass('Labeled', [('tag', str, 'original')], bases=(BenchmarkResult,), frozen=True, namespace={
        '__module__': __name__, 'mode': property(lambda _self: 'custom'),
        '__getstate__': vars(_Consumer)['__getstate__'], '__setstate__': unwrap(vars(_Consumer)['__setstate__']),
    })
    monkeypatch.setitem(globals(), 'Labeled', model)
    item = model(benchmark, tag='saved')
    restored = pickle.loads(_dump_pre_auto(monkeypatch, item))
    assert (restored.tag, restored.mode) == ('saved', 'custom')
    assert restored.max_deviation_percent is restored.confidence_percent is restored.target_met is None


@_REQUIRES_SLOTS
def test_client_can_defer_duration_slot_until_after_construction() -> None:
    """A draft result may fill its duration slot later. Reading the unset slot in the constructor breaks legacy callers."""
    model = make_dataclass('Draft', [('measurement_seconds', float, field(init=False, repr=False, compare=False))],
                           bases=(BenchmarkResult,), frozen=True, **_slot_options(True))
    item = model('single_core')
    object.__setattr__(item, 'measurement_seconds', 3)
    assert item.measurement_seconds == 3
    assert replace(item, mode='auto').confidence_percent == 95


def test_ordered_parent_compares_only_client_record_fields() -> None:
    """Sorting a plain child should use the parent row, never a bound method colliding with mode."""
    parent = make_dataclass('Row', [('row', int, 0)], bases=(BenchmarkResult,), frozen=True, order=True)
    client: Any = type('Child', (parent,), {'mode': lambda _self: 'cached'})
    first, second = (client('single_core', row=row) for row in (1, 2))
    assert sorted([second, first]) == [first, second]
    assert first <= second
    assert second > first
    assert second >= first


@pytest.mark.parametrize('field_type', [str, dict])
@pytest.mark.parametrize('generated_parent', [False, True])
def test_inherited_comparison_ignores_child_fields(field_type: type, generated_parent: bool) -> None:
    """An eq=False child uses its parent's keys, even if it owns a field now named mode.

    A mutable client value must remain hashable as part of a cached result.
    The ordered parent adds its own row number, which must still break ties.
    """
    parent = (make_dataclass('Row', [('row', int, 1)], bases=(BenchmarkResult,), frozen=True, order=True)
              if generated_parent else BenchmarkResult)
    model: Any = make_dataclass('Cached', [('mode', field_type, field(default_factory=field_type)), ('extra', int, 0)],
                                bases=(parent,), frozen=True, eq=False, repr=False)
    a = model('single_core')
    b = replace(a, mode={'host': 'x'} if field_type is dict else 'remote', extra=1)
    assert a == b
    assert {a: 'cached'}[b] == 'cached'
    assert 'mode=' not in repr(a)
    assert 'extra=' not in repr(a)
    assert a != replace(a, score=7)
    if generated_parent:
        assert a <= b
        assert b <= a
        assert a < replace(b, row=2)


def _versioned_model(envelope: str, init_only: bool, *, slots: bool = False, own_docs: bool = False,
                     derived: int = 0) -> Any:
    def columns(item: Any) -> List[str]:
        if envelope == 'compact':
            return [f.name for f in fields(item) if f.init and f.name not in ('samples', 'docs')]
        return [f.name for f in fields(item) if not init_only or f.init]

    def save(item: Any) -> Any:
        data = {name: getattr(item, name) for name in columns(item)}
        row = tuple(data.values())
        meta = {'version': 1}
        return {
            'bare': row, 'compact': row, 'tuple': (1, row), 'mapping': {'version': 1, 'result': row},
            'meta': ({'version': 1}, row), 'extended': {'version': 1, 'source': 'cli', 'result': row},
            'shared': {'version': meta, 'source': meta, 'result': row},
            'nested': {'version': 1, 'result': (2, row)}, 'flat': (1, *row), 'string': ('v1', *row),
            'named': {'version': 1, 'result': data}, 'named_tuple': (1, data),
        }[envelope]

    def load(item: Any, state: Any) -> None:
        if envelope == 'compact':
            object.__setattr__(item, 'samples', ())
            if own_docs:
                object.__setattr__(item, 'docs', 'custom')
        if envelope == 'nested':
            state = state['result'][1]
        elif envelope in ('tuple', 'named_tuple', 'meta'):
            state = state[1]
        elif envelope in ('mapping', 'named', 'extended', 'shared'):
            state = state['result']
        elif envelope in ('flat', 'string'):
            state = state[1:]
        names = columns(item)
        if isinstance(state, dict):
            state = [state[name] for name in names]
        for name, value in zip(names, state):
            object.__setattr__(item, name, value)

    declarations: List[Any] = [('tag', str, 'original')]
    if own_docs:
        declarations.insert(0, ('docs', str, 'custom'))
    if derived:
        declarations.extend((name, str, field(init=False, default='local')) for name in ('host', 'timestamp', 'group', 'uploader')[:derived])
    return _archive_client('Versioned', declarations, slots, save, load)


@pytest.mark.parametrize(('envelope', 'init_only'), [
    *((kind, inputs) for kind in ('tuple', 'mapping', 'flat', 'string', 'bare', 'named', 'named_tuple')
      for inputs in (False, True)),
    ('compact', True),
])
@pytest.mark.parametrize('slots', [False, _SLOTTED])
@pytest.mark.parametrize('own_docs', [False, True])
def test_versioned_archive_preserves_client_columns(
    monkeypatch: pytest.MonkeyPatch, envelope: str, init_only: bool, slots: bool, own_docs: bool,
) -> None:
    """Read a versioned pre-auto row and then round-trip auto through the same application format.

    Removing policy fields only while writing reproduces the old record
    shape. Some applications store just the constructor inputs, excluding
    docs and their own init=False fields. Four such fields make the new
    input row exactly as wide as the old full row, so size alone is ambiguous.
    Compact archives also skip samples and require the writer's version marker.
    """
    model = _versioned_model(envelope, init_only, slots=slots, own_docs=own_docs, derived=4)
    monkeypatch.setitem(globals(), 'Versioned', model)
    item = model('single_core', measurement_seconds=7, tag='saved')
    old = pickle.loads(_dump_pre_auto(monkeypatch, item))
    assert (old.mode, old.tag, old.confidence_percent) == (7, 'saved', None)
    auto = pickle.loads(pickle.dumps(replace(old, mode='auto', confidence_percent=98, target_met=True)))
    assert (auto.mode, auto.tag, auto.confidence_percent, auto.target_met) == ('auto', 'saved', 98, True)


@pytest.mark.parametrize('aggregate', [False, True])
def test_type_adapter_serializes_integer_duration_without_warnings(aggregate: bool) -> None:
    """An integer duration is legal on construction or replace, including for strict suite serializers."""
    pydantic = pytest.importorskip('pydantic', minversion='2.7')
    for item in (BenchmarkResult('single_core', measurement_seconds=7),
                 replace(BenchmarkResult('single_core', mode='auto'), mode=7, measurement_seconds=7)):
        value = SuiteResult.from_results((item,)) if aggregate else item
        adapter = pydantic.TypeAdapter(type(value))
        decoded = adapter.validate_json(adapter.dump_json(value, warnings='error'))
        restored = decoded.results[0] if aggregate else decoded
        assert restored.measurement_seconds == restored.mode == 7
        assert restored.confidence_percent is None


@pytest.mark.parametrize('benchmark', ['single_core', 'multi_core'])
@pytest.mark.parametrize('mode', [7, 'auto'])
def test_direct_archive_reader_accepts_current_fields(benchmark: str, mode: Any) -> None:
    """Direct calls to the consumer state hooks bypass pickle's format marker.

    The shared consumer writes a full dictionary or tuple, so the reader
    can identify all current columns from their names or the full width.
    """
    item: Any = _Consumer(benchmark, measurement_seconds=7)
    item = replace(item, mode=mode, target_met=False, tag='archive')
    loaded: Any = _Consumer.__new__(_Consumer)
    loaded.__setstate__(item.__getstate__())
    assert asdict(loaded) == asdict(item)
    assert set(vars(loaded)) == set(vars(item))


@pytest.mark.parametrize('init_only', [True, False])
@pytest.mark.parametrize('mode', [7, 'auto'])
@pytest.mark.parametrize('envelope', ['tuple', 'mapping', 'flat', 'named', 'meta', 'extended', 'nested', 'shared'])
@pytest.mark.parametrize('derived', [0, 1, 4])
def test_direct_versioned_state_restores_inner_record(init_only: bool, mode: Any, envelope: str, derived: int) -> None:
    """Direct state replay must keep the client tag after the policy columns.

    The caller stores a version alongside a tuple or dictionary and may
    project out docs and derived values. Four derived columns make the
    projected width match a legacy record. Shared headers exercise the
    reader's cycle guard. No pickle reducer adds a tag.
    """
    model = _versioned_model(envelope, init_only, derived=derived)
    record = replace(model('single_core', measurement_seconds=7, tag='saved'), mode=mode, confidence_percent=91)
    replay = model.__new__(model)
    replay.__setstate__(record.__getstate__())
    assert asdict(replay) == asdict(record)
    existing = model('multi_core')
    existing.__setstate__(record.__getstate__())
    assert (existing.mode, existing.tag, existing.confidence_percent) == (record.mode, 'saved', record.confidence_percent)


@pytest.mark.parametrize('protocol', [0, 1, 2, pickle.HIGHEST_PROTOCOL])
def test_consumer_without_pickle_state(monkeypatch: pytest.MonkeyPatch, protocol: int) -> None:
    """State-free clients must still serialize when protocols 0 and 1 omit the third reduction element."""
    attrs = {'__module__': __name__, '__getstate__': lambda _self: None,
             '__setstate__': lambda *_args: pytest.fail('No state to apply')}
    model: Any = make_dataclass('Stateless', [('docs', str, 'local')], bases=(BenchmarkResult,), frozen=True, namespace=attrs)
    monkeypatch.setitem(globals(), 'Stateless', model)
    for mode in (7, 'auto'):
        item = model('single_core', measurement_seconds=7, mode=mode)
        assert type(pickle.loads(pickle.dumps(item, protocol))) is model


@pytest.mark.parametrize('name', _POLICY)
def test_frozen_client_field_stays_frozen_on_plain_descendant(name: str) -> None:
    """A consumer's own frozen field must remain protected or mutation can invalidate cached keys."""
    parent = make_dataclass('Row', [(name, str, 'saved')], bases=(BenchmarkResult,), frozen=True)
    child: Any = type('Child', (parent,), {})
    item = child('single_core')
    cache = {item: 'saved'}
    with pytest.raises(FrozenInstanceError):
        setattr(item, name, 'changed')
    with pytest.raises(FrozenInstanceError):
        delattr(item, name)
    assert cache[replace(item)] == 'saved'


@pytest.mark.parametrize('property_only', [True, False])
def test_multiple_generations_of_client_fields(property_only: bool) -> None:
    """Overriding mode on a parent must not hide the remaining policy names from its children.

    Instantiate the child first to exercise merging a fresh parent schema.
    The 18 positional values are the original BenchmarkResult constructor.
    """
    parent = make_dataclass('Row', [('row', int, 0)], bases=(BenchmarkResult,), frozen=True,
                            namespace={'mode': property(lambda _self: 'client')})
    own: List[Any] = [('label', str, 'default')]
    attrs = {'target_met': property(lambda self: bool(self.score))} if property_only else {}
    declarations: Any = own if property_only else [*own, ('target_met', bool, False)]
    child = make_dataclass('Child', declarations, namespace=attrs, bases=(parent,), frozen=True)
    base = BenchmarkResult('single_core', score=1)
    args = legacy_result_args(base)
    item = child(*args, 7, 'saved', *([] if property_only else [True]))
    assert legacy_result_args(item) == args
    assert (item.row, item.label, item.target_met, item.mode) == (7, 'saved', True, 'client')
    assert replace(item, score=0).target_met is not property_only


@pytest.mark.parametrize('ordered', [False, True])
def test_excluded_duration_stays_out_of_client_keys(ordered: bool) -> None:
    """Derived numeric mode must not reintroduce a duration excluded from equality and ordering."""
    client = make_dataclass('Row', [('measurement_seconds', float, field(default=0., compare=False))],
                            bases=(BenchmarkResult,), frozen=True, order=ordered)
    a = client('single_core', measurement_seconds=7)
    b = replace(a, measurement_seconds=3)
    assert a == b
    assert {a: 'saved'}[b] == 'saved'
    if ordered:
        assert not a > b
        assert not b > a
        assert sorted([a, replace(a, mode='auto')])[0] is a


@pytest.mark.parametrize('name', _POLICY)
def test_post_init_metadata_does_not_change_hash(name: str) -> None:
    """Legacy post-init hooks may attach mutable data without making the frozen client unhashable."""
    @dataclass(frozen=True)
    class Client(BenchmarkResult):
        def __post_init__(self) -> None:
            object.__setattr__(self, name, {'cached': True})

    item = Client('single_core')
    cache = {item: 'saved'}
    getattr(item, name).clear()
    assert cache[Client('single_core')] == 'saved'


@pytest.mark.parametrize('protocol', [0, 1, 2, pickle.HIGHEST_PROTOCOL])
@pytest.mark.parametrize('kind', ['progress', 'custom', 'fixed'])
def test_old_reader_accepts_unchanged_archives(kind: str, protocol: int) -> None:
    """Unchanged records must remain readable by clients with the previous tuple constructors.

    Substitute the original state types in the unpickler. For slotted
    records also check the positional payload, where extra columns could
    otherwise turn the application's last field into a duration.
    """
    if kind != 'custom' and sys.version_info < (3, 10):
        pytest.skip('dataclass slots require Python 3.10')
    old = {
        '_CatalogArchiveState': namedtuple('Catalog', 'payload docs'),
        '_ConsumerArchiveState': namedtuple('Consumer', 'payload docs_position named_path'),
    }

    class LegacyReader(pickle.Unpickler):
        def find_class(self, module: str, name: str) -> Any:
            if module == 'benchset.models' and name in old:
                return old[name]
            return super().find_class(module, name)

    options: Any = {'slots': True} if kind != 'custom' else {
        'namespace': {'__getstate__': vars(_Consumer)['__getstate__'], '__setstate__': unwrap(vars(_Consumer)['__setstate__'])},
    }
    base = BenchmarkResult if kind == 'fixed' else Progress
    model: Any = make_dataclass('Record', [('source', str, 'client')], bases=(base,), frozen=True, **options)
    progress_args = ('single_core', 'measurement', 1, 0., 1., 2., 3)
    item = model('single_core') if kind == 'fixed' else model(*progress_args)
    state = item.__reduce_ex__(protocol)[2]
    loaded = LegacyReader(BytesIO(pickle.dumps(state, protocol))).load()
    assert len(loaded) == (3 if kind == 'custom' else 2)
    if kind == 'custom':
        assert loaded.payload['source'] == 'client'
    else:
        expected = legacy_result_args(item) if kind == 'fixed' else progress_args
        assert loaded.payload == [*expected, 'client']


@pytest.mark.parametrize('reader', ['default', 'init', 'copy', 'summary'])
@pytest.mark.parametrize('protocol', [0, pickle.HIGHEST_PROTOCOL])
def test_legacy_constructor_reads_fixed_state(monkeypatch: pytest.MonkeyPatch, reader: str, protocol: int) -> None:
    """Old workers may forward a saved dictionary directly to the previous constructor.

    Enforce its key set in the reader, then load the same bytes with the
    current client. Exercise the default pickle state and a shallow copy,
    and check that compacting fixed records never loses an automatic goal.
    """
    def load(item: Any, state: Any) -> None:
        if strict:
            assert set(state).isdisjoint(_POLICY)
        item.__init__(**state)

    attrs: Any = {'__module__': __name__}
    if reader != 'default':
        attrs['__setstate__'] = load
    if reader == 'copy':
        attrs['__getstate__'] = lambda item: vars(item).copy()
    if reader == 'summary':
        attrs['__getstate__'] = lambda item: {k: v for k, v in vars(item).items() if k != 'docs'}
    client: Any = type('Worker', (BenchmarkResult,), attrs)
    monkeypatch.setitem(globals(), 'Worker', client)
    fixed = client('single_core', measurement_seconds=3)
    original = vars(fixed).copy()
    data = pickle.dumps(fixed, protocol)
    strict = True
    if reader == 'default':
        # A pre-auto process builds the class without the new field defaults.
        with monkeypatch.context() as patch:
            patch.setitem(globals(), 'Worker', type('Worker', (), {}))
            legacy = pickle.loads(data)
        assert set(vars(legacy)).isdisjoint(_POLICY)
    else:
        legacy = pickle.loads(data)
    assert legacy.measurement_seconds == 3
    assert vars(fixed) == original
    strict = False
    restored = pickle.loads(data)
    assert asdict(restored) == asdict(fixed)
    assert vars(restored) == original
    auto = replace(fixed, mode='auto', max_deviation_percent=3, confidence_percent=98, target_met=True)
    assert asdict(pickle.loads(pickle.dumps(auto, protocol))) == asdict(auto)


@pytest.mark.parametrize('name', _POLICY)
@pytest.mark.parametrize('use_fields', [False, True])
def test_fixed_client_label_stays_compatible_with_old_reader(
    name: str, use_fields: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A computed client label on a fixed result must not require an auto-aware unpickler.

    An old init-field writer regenerated its labels on load. A vars()
    writer already saved them. Check both wire layouts and their readers.
    """
    @dataclass(frozen=True)
    class Worker(BenchmarkResult):
        profile: str = 'performance'

        def __post_init__(self) -> None:
            object.__setattr__(self, name, self.profile)

        def __getstate__(self) -> Any:
            if not use_fields:
                return vars(self).copy()
            return {f.name: getattr(self, f.name) for f in fields(self) if f.init}

        def __setstate__(self, state: Any) -> None:
            if use_fields:
                self.__init__(**state)  # type: ignore[misc]
            else:
                vars(self).update(state)

    Worker.__qualname__ = 'Worker'
    monkeypatch.setitem(globals(), 'Worker', Worker)
    item = Worker('single_core', measurement_seconds=3)
    state: Any = item.__reduce_ex__(4)[2]
    if use_fields:
        assert type(state) is dict
        assert set(state) == {*LEGACY_RESULT_FIELDS, 'profile'}
    else:
        assert state.payload == {k: v for k, v in vars(item).items() if k == name or k not in _POLICY}
    assert asdict(pickle.loads(pickle.dumps(item))) == asdict(item)


@pytest.mark.parametrize('slots', [False, _SLOTTED])
def test_legacy_reader_keeps_post_init_output(slots: bool) -> None:
    """A reader that reruns a client constructor must keep the fields computed there.

    Mimic an old writer with the original constructor's field names. The
    reader reflects over the old columns and reruns the generated initializer.
    """
    def load(item: Any, data: Any) -> None:
        item.__init__(**{f.name: data[f.name] for f in fields(item) if f.init})

    def compute(item: Any) -> None:
        object.__setattr__(item, 'mode', 'local')

    model: Any = make_dataclass('Logged', [], bases=(BenchmarkResult,), frozen=True, namespace={'__post_init__': compute},
                                **_slot_options(slots))
    # The 3.10 decorator replaces an explicitly defined slotted reader.
    model.__setstate__ = load
    item = model('single_core', measurement_seconds=7)
    values = {name: getattr(item, name) for name in LEGACY_RESULT_FIELDS}
    target = model.__new__(model)
    target.__setstate__(pickle.loads(pickle.dumps(values)))
    assert asdict(target) == asdict(item)


@pytest.mark.parametrize('protocol', [0, pickle.HIGHEST_PROTOCOL])
def test_fixed_pickle_restores_all_public_fields(protocol: int) -> None:
    """Clients exporting vars() after transport need the full result, including derived defaults."""
    original = BenchmarkResult('single_core', measurement_seconds=3)
    restored = pickle.loads(pickle.dumps(original, protocol))
    assert set(vars(restored)) == {f.name for f in fields(original)}
    assert vars(restored) == vars(original)


@pytest.mark.parametrize('section', ['dict', 'slots', 'both'])
def test_default_copy_respects_optional_state_sections(section: str) -> None:
    """The default copy protocol allows the dictionary or the slot mapping to be absent.

    Have the client select its own state. Neither an omitted dictionary
    nor an omitted slot may be filled with unrelated data during copying.
    """
    class Tagged(BenchmarkResult):
        __slots__ = ('tag',)
        tag: str

        def __getstate__(self) -> Any:
            return (None if section == 'slots' else vars(self), None if section == 'dict' else {'tag': self.tag})

    original = Tagged('single_core', measurement_seconds=3)
    object.__setattr__(original, 'tag', 'host')
    for clone in (copy.copy(original), copy.deepcopy(original)):
        assert vars(clone) == ({} if section == 'slots' else vars(original))
        assert getattr(clone, 'tag', None) == (None if section == 'dict' else 'host')


def test_custom_state_preserves_application_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even a dictionary with exactly the public keys may encode an application-specific mode.

    A storage handler substitutes a format discriminator and consumes it
    before reconstructing the fixed result. It must survive compaction.
    """
    def save(item: Any) -> Any:
        return {**vars(item), 'mode': 'summary'}

    def load(item: Any, state: Any) -> None:
        assert state.pop('mode') == 'summary'
        item.__init__(**state)

    client: Any = type('Summary', (BenchmarkResult,), {'__getstate__': save, '__setstate__': load, '__module__': __name__})
    monkeypatch.setitem(globals(), 'Summary', client)
    record = client('single_core', measurement_seconds=9)
    assert asdict(pickle.loads(pickle.dumps(record))) == asdict(record)


@pytest.mark.parametrize('protocol', [0, 1, 2, pickle.HIGHEST_PROTOCOL])
def test_read_legacy_consumer_state(monkeypatch: pytest.MonkeyPatch, protocol: int) -> None:
    """Legacy protocols 0 and 1 reconstruct tuples without calling their constructor.

    Publish the old three-field archive under its original name only while
    writing. The current loader must accept it even when no defaults run.
    """
    attrs = {'__module__': __name__, '__getstate__': vars(_Consumer)['__getstate__'],
             '__setstate__': unwrap(vars(_Consumer)['__setstate__'])}
    model: Any = make_dataclass('Event', [('source', str, 'cli')], bases=(Progress,), frozen=True, namespace=attrs)
    item = model('single_core', 'measurement', 1, 0., 1., 2., 3, source='saved')
    saved = item.__reduce_ex__(protocol)[2]
    _ConsumerArchiveState = namedtuple('_ConsumerArchiveState', 'payload docs_position named_path', module=models.__name__)
    with monkeypatch.context() as patch:
        patch.setattr(models, '_ConsumerArchiveState', _ConsumerArchiveState)
        archive = pickle.dumps(_ConsumerArchiveState(*saved[:3]), protocol)
    restored = model.__new__(model)
    restored.__setstate__(pickle.loads(archive))
    assert asdict(restored) == asdict(item)


@_REQUIRES_SLOTS
@pytest.mark.parametrize('own', [None, 'docs', 'mode', 'confidence_percent'])
def test_slotted_reader_replaces_previous_auto_policy(own: Any) -> None:
    """Restoring a pre-auto positional row over a populated object must clear all obsolete settings.

    Fixed records keep the old wire layout. Replay the compact pickle state
    and its bare row, including fields with a name already used by the client.
    """
    columns = [(own, str, 'local')] if own else []
    client: Any = make_dataclass('Saved', [*columns, ('tag', str, '')], bases=(BenchmarkResult,), frozen=True, **_slot_options(True))
    fixed = client('single_core', measurement_seconds=4, tag='old')
    state = fixed.__reduce_ex__(4)[2]
    for data in (state, getattr(state, 'payload', state)):
        current = client('multi_core', measurement_seconds=6, mode='auto', confidence_percent=93, target_met=True, tag='new')
        current.__setstate__(data)
        assert asdict(current) == asdict(fixed)


@_REQUIRES_SLOTS
@pytest.mark.parametrize('mode', [4, 'auto'])
@pytest.mark.parametrize('protocol', [0, pickle.HIGHEST_PROTOCOL])
def test_slotted_reader_understands_custom_getter(monkeypatch: pytest.MonkeyPatch, mode: Any, protocol: int) -> None:
    """A client may save a summary and leave restoration to the slotted dataclass.

    Drop samples while preserving all other columns. Test both copies and
    archives so a misplaced docs column cannot silently overwrite the tag.
    """
    def save(item: Any) -> Any:
        return [() if f.name == 'samples' else getattr(item, f.name) for f in fields(item)]

    client: Any = make_dataclass('Summary', [('tag', str, '')], bases=(BenchmarkResult,), namespace={'__module__': __name__},
                                 frozen=True, **_slot_options(True))
    # Python 3.10 unconditionally installs its own getter during decoration.
    client.__getstate__ = save
    monkeypatch.setitem(globals(), 'Summary', client)
    item = client('single_core', measurement_seconds=4, samples=(models.Sample(1, 1, 1, 1),), mode=mode, tag='remote',
                  confidence_percent=93, target_met=False)
    expected = {**asdict(item), 'samples': ()}
    for restored in (pickle.loads(pickle.dumps(item, protocol)), copy.copy(item), copy.deepcopy(item)):
        assert asdict(restored) == expected


@pytest.mark.parametrize('benchmark', ['single_core', 'multi_core'])
def test_replaying_old_state_replaces_previous_auto_policy(benchmark: str) -> None:
    """A client reusing a record for legacy state must not keep the previous automatic verdict.

    Recreate both old formats with catalog docs after the client tag.
    Load them directly onto an existing automatic record.
    """
    legacy = _Consumer(benchmark, measurement_seconds=9, tag='old')
    current = replace(_Consumer('multi_core', measurement_seconds=7), mode='auto', confidence_percent=93, target_met=True)
    row = {name: getattr(legacy, name) for name in (*LEGACY_RESULT_FIELDS, 'tag', 'docs')}
    current.__setstate__(row if benchmark == 'single_core' else tuple(row.values()))
    assert asdict(current) == asdict(legacy)


def test_extended_comparison_uses_the_parent_record() -> None:
    """Extending the parent methods with super() must not pull mutable application data into cache keys."""
    class Tagged(BenchmarkResult):
        def __init__(self, benchmark: str, tag: str = 'client', **kwargs: Any) -> None:
            super().__init__(benchmark, **kwargs)
            self.tag = tag

        def __eq__(self, other: object) -> bool:
            return isinstance(other, Tagged) and super().__eq__(other) and self.tag == other.tag

        def __hash__(self) -> int:
            return hash((super().__hash__(), self.tag))

    item: Any = Tagged('single_core', measurement_seconds=5)
    other = Tagged('single_core', measurement_seconds=5)
    cache = {item: 'saved'}
    item.mode = 'client'
    assert item == other
    assert cache[item] == cache[other] == 'saved'
    assert item != Tagged('single_core', tag='other', measurement_seconds=5)
    assert item != Tagged('single_core', measurement_seconds=9)


def test_base_results_keep_the_policy_in_their_identity() -> None:
    """Only subclasses need legacy comparison. Distinct policy snapshots must remain distinct keys on the base type."""
    fixed = BenchmarkResult('single_core', measurement_seconds=7)
    auto = replace(fixed, mode='auto')
    rows = [fixed, auto, replace(auto, confidence_percent=90), replace(auto, max_deviation_percent=3),
            replace(auto, target_met=True), replace(auto, target_met=False)]
    assert len(set(rows)) == len(rows)
    for row in rows:
        assert {row: 'saved'}[replace(row)] == 'saved'
    assert fixed != object()


@pytest.mark.parametrize('name', _POLICY[1:])
def test_super_post_init_keeps_child_computation(name: str) -> None:
    """Normalize once before the outermost hook so a parent sees and preserves the child's computed fields."""
    seen = []

    @dataclass(frozen=True)
    class Parent(BenchmarkResult):
        def __post_init__(self) -> None:
            seen.append((self.mode, getattr(self, name)))

    @dataclass(frozen=True)
    class Child(Parent):
        def __post_init__(self) -> None:
            object.__setattr__(self, name, bool(self.score and self.score > 10))
            super().__post_init__()

    item = Child('single_core', measurement_seconds=7, score=15)
    updated = replace(item, score=8)
    assert seen == [(7, True), (7, False)]
    assert getattr(item, name) is True
    assert getattr(updated, name) is False


@pytest.mark.parametrize('slots', [False, _SLOTTED])
def test_constructor_argspec_survives_first_use(slots: bool) -> None:
    """Legacy serializers use getfullargspec, which does not unwrap a constructor like signature does.

    Inspect the class and initializer after allocation. Python 3.10 looks
    up the wrapped initializer even when inspecting the class itself.
    """
    client: Any = make_dataclass('Remote', [('host', str, 'local')], bases=(BenchmarkResult,),
                                 frozen=True, **_slot_options(slots))
    before = getfullargspec(client.__init__)
    item = client('single_core', host='saved')
    for entry in (client, client.__init__):
        params = getfullargspec(entry)
        assert params.args == before.args
        assert params.args[:2] == ['self', 'benchmark']
        assert params.args[-1] == 'host'
        assert client(**{key: getattr(item, key) for key in params.args[1:]}).host == 'saved'


@_REQUIRES_SLOTS
@pytest.mark.parametrize('limit', [0, 7])
def test_slotted_auto_pickle_keeps_the_entire_record(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    """Only redundant fixed settings may be omitted from stock slotted pickles.

    An unlimited result still has a meaningful mode, accuracy and verdict.
    A trailing client field catches any policy columns shifted into its slot.
    """
    model: Any = make_dataclass('Remote', [('host', str, 'local')], bases=(BenchmarkResult,),
                                frozen=True, namespace={'__module__': __name__}, **_slot_options(True))
    monkeypatch.setitem(globals(), 'Remote', model)
    item = model('single_core', measurement_seconds=limit, mode='auto', confidence_percent=99,
                 max_deviation_percent=3, target_met=False, host='other')
    assert asdict(pickle.loads(pickle.dumps(item))) == asdict(item)


@pytest.mark.parametrize('slots', [False, _SLOTTED])
def test_copy_auto_into_client_with_own_mode(slots: bool) -> None:
    """A legacy mode field must not discard the three inherited settings when copying a real record.

    Model a worker that expands the result dictionary into its own dataclass,
    then uses replace to tag that record before storage.
    """
    client = make_dataclass('Logged', [('mode', str, 'manual'), ('host', str, 'client')],
                            bases=(BenchmarkResult,), frozen=True, **_slot_options(slots))
    source = BenchmarkResult('single_core', measurement_seconds=.02, mode='auto', max_deviation_percent=2,
                             confidence_percent=98, target_met=False)
    record = client(**vars(source))
    assert asdict(record) == {**asdict(source), 'host': 'client'}
    assert asdict(replace(record, host='server')) == {**asdict(source), 'host': 'server'}


@_REQUIRES_SLOTS
@pytest.mark.parametrize('name', [*_POLICY, 'docs'])
@pytest.mark.parametrize('protocol', [0, pickle.HIGHEST_PROTOCOL])
def test_fixed_slot_writer_keeps_client_columns(monkeypatch: pytest.MonkeyPatch, name: str, protocol: int) -> None:
    """A worker still using the old slotted reader zips its fields with values in declaration order.

    Check that exact list for a consumer-owned name, then verify that our
    current reader reconstructs the fixed settings omitted from the wire.
    """
    model: Any = make_dataclass('Logged', [(name, str, 'manual'), ('host', str, 'local')], bases=(BenchmarkResult,),
                                frozen=True, namespace={'__module__': __name__}, **_slot_options(True))
    monkeypatch.setitem(globals(), 'Logged', model)
    record = model('single_core', measurement_seconds=30, host='server')
    state = record.__reduce_ex__(protocol)[2]
    row = state if name == 'docs' else state.payload
    assert row == [*legacy_result_args(record), 'manual', 'server']
    assert asdict(pickle.loads(pickle.dumps(record, protocol))) == asdict(record)


@pytest.mark.parametrize('benchmark', ['single_core', 'multi_core'])
def test_fixed_consumer_keeps_pre_auto_payload(benchmark: str) -> None:
    """Existing reflective readers must still receive their original mapping or tuple for fixed records."""
    item = _Consumer(benchmark, measurement_seconds=7, tag='saved')
    state: Any = item.__reduce_ex__(pickle.HIGHEST_PROTOCOL)[2]
    if benchmark == 'single_core':
        assert state.payload == {k: v for k, v in vars(item).items() if k not in _POLICY}
    else:
        assert state.payload == (*legacy_result_args(item), 'saved', item.docs)
    assert asdict(pickle.loads(pickle.dumps(item))) == asdict(item)


def _local_class_serializer() -> Any:
    dill = pytest.importorskip('dill')
    if sys.version_info >= (3, 15):
        try:
            dill.dumps(lambda: None)
        except AttributeError as error:
            if error.name != 'co_lnotab':
                raise
            pytest.skip('Installed dill still requires code.co_lnotab')
    return dill


def test_dill_preserves_handwritten_constructor() -> None:
    """Shipping a local result by value must preserve its profile adapter.

    Replay a sorted export both before and after serialization. This primes
    the schema cache and verifies the restored class can adapt a fresh row.
    """
    dill = _local_class_serializer()

    class Report(BenchmarkResult):
        def __init__(self, *args: Any, mode: str = 'prod', **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            object.__setattr__(self, 'mode', mode)

    row = dict(sorted(vars(BenchmarkResult('single_core', measurement_seconds=3)).items()))
    saved = Report(**row)
    restored = dill.loads(dill.dumps(saved))
    assert restored.mode == type(restored)(**row).mode == 'prod'
    assert signature(type(restored).__init__) == signature(Report.__init__)


@pytest.mark.parametrize('allocate', [False, True])
def test_dill_preserves_local_client_hooks(allocate: bool) -> None:
    """Local classes travel by value in dill, including their allocation or validation hook.

    After a round trip, exercise the hook again through replace. A wrapper
    pointing dill at the wrong module pulls in unpicklable context variables.
    """
    dill = _local_class_serializer()

    @dataclass(frozen=True)
    class Logged(BenchmarkResult):
        host: str = 'local'

        if allocate:
            def __new__(cls, *_args: Any, **_kwargs: Any) -> 'Logged':
                item = super().__new__(cls)
                object.__setattr__(item, 'allocated', True)
                return item
        else:
            def __post_init__(self) -> None:
                object.__setattr__(self, 'host', self.host.upper())

    client: Type[BenchmarkResult] = Logged
    item = client('single_core', mode='auto', confidence_percent=98, target_met=False)
    restored = dill.loads(dill.dumps(item))
    assert asdict(restored) == asdict(item)
    updated = replace(restored, host='server')
    assert updated.host == ('server' if allocate else 'SERVER')
    if allocate:
        assert updated.allocated is True
    assert (updated.mode, updated.confidence_percent, updated.target_met) == ('auto', 98, False)
