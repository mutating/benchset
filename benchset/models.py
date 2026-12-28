"""Public measurement snapshots."""

import copyreg
import dataclasses
import sys
import typing
from collections import ChainMap, OrderedDict, UserDict, UserList, defaultdict, deque
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import copy
from dataclasses import MISSING, Field, dataclass, field, fields
from enum import Enum
from functools import (
    WRAPPER_ASSIGNMENTS,
    partial,
    partialmethod,
    singledispatchmethod,
    update_wrapper,
    wraps,
)
from importlib.metadata import version
from inspect import CO_VARARGS, CO_VARKEYWORDS, Signature, signature, unwrap
from itertools import dropwhile, islice
from threading import RLock
from types import (
    BuiltinMethodType,
    CodeType,
    FrameType,
    FunctionType,
    GetSetDescriptorType,
    MemberDescriptorType,
    MethodType,
    SimpleNamespace,
)
from typing import (
    TYPE_CHECKING,
    Callable,
    ClassVar,
    Dict,
    ForwardRef,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Literal,
    Mapping,
    NamedTuple,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    Union,
    cast,
)
from weakref import ReferenceType, WeakValueDictionary, ref

from benchset._metadata import (
    BENCHMARKS_DOCS,
    DATA,
    _catalog_key,
    _docs_for_name,
)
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
_DOCS_FIELD_METADATA: Mapping[str, bool] = {'benchset_docs': True}
# Serializers use None for an omitted field. Snapshot reads always resolve it to a dict.
if TYPE_CHECKING:  # pragma: no cover
    _CatalogDocsValue = Dict[str, str]
else:
    _CatalogDocsValue = Optional[Dict[str, str]]
_DEFAULT_CATALOG_DOCS = cast(_CatalogDocsValue, None)
_MISSING = object()
_FUNCTION = cast(type, FunctionType)
_METHOD = cast(type, MethodType)
_PARTIAL = cast(type, partial)
_PARTIAL_METHOD = cast(type, partialmethod)
_DISPATCH_METHOD = cast(type, singledispatchmethod)
_OBJECT_GETSTATE = cast(object, getattr(object, '__getstate__', None))
_DATACLASS_GETSTATE = cast(object, getattr(dataclasses, '_dataclass_getstate', _MISSING))
_DATACLASS_SETSTATE = cast(object, getattr(dataclasses, '_dataclass_setstate', _MISSING))
_DATACLASS_SETSTATE_CODE = cast(Optional[CodeType], getattr(_DATACLASS_SETSTATE, '__code__', None))
_DATACLASS_ADD_SLOTS = cast(object, getattr(dataclasses, '_add_slots', None))
_DATACLASS_ADD_SLOTS_CODE = cast(Optional[CodeType], getattr(_DATACLASS_ADD_SLOTS, '__code__', None))
_DATACLASS_GETSTATE_CODE = cast(Optional[CodeType], getattr(_DATACLASS_GETSTATE, '__code__', None))
_DATACLASS_FIELD = cast(object, getattr(dataclasses, '_FIELD', _MISSING))
_DATACLASS_CLASSVAR = cast(object, getattr(dataclasses, '_FIELD_CLASSVAR', _MISSING))
_DATACLASS_INITVAR = cast(object, getattr(dataclasses, '_FIELD_INITVAR', _MISSING))
_DATACLASS_FIELDS_CODE = cast('_PythonFunction', fields).__code__
_DATACLASS_REPLACE_CODE = cast('_PythonFunction', getattr(dataclasses, '_replace', cast(object, dataclasses.replace))).__code__
_DATACLASS_GET_FIELD = cast(object, getattr(dataclasses, '_get_field', None))
_DATACLASS_GET_FIELD_CODE = cast(Optional[CodeType], getattr(_DATACLASS_GET_FIELD, '__code__', None))
_DATACLASS_PROCESS = cast(object, getattr(dataclasses, '_process_class', None))
_DATACLASS_PROCESS_CODE = cast(Optional[CodeType], getattr(_DATACLASS_PROCESS, '__code__', None))
_DATACLASS_FIELD_INIT = cast(object, getattr(dataclasses, '_field_init', None))
_DATACLASS_FIELD_INIT_CODE = cast(Optional[CodeType], getattr(_DATACLASS_FIELD_INIT, '__code__', None))
_DATACLASS_ASTUPLE = cast(object, getattr(dataclasses, '_astuple_inner', None))
_DATACLASS_ASTUPLE_CODE = cast(Optional[CodeType], getattr(_DATACLASS_ASTUPLE, '__code__', None))
_COPYREG_REDUCER_CODE = cast(Optional[CodeType], getattr(cast(object, getattr(copyreg, '_reduce_ex', None)), '__code__', None))
_COPYREG_RECONSTRUCTOR = cast(Callable[[type, type, object], object], getattr(copyreg, '_reconstructor', None))
_UNSCOPED_ARCHIVE: Tuple[()] = ()
_ARCHIVE_SCOPE: 'ContextVar[Sequence[_ArchiveSchema]]' = ContextVar('_ARCHIVE_SCOPE', default=_UNSCOPED_ARCHIVE)
_LIVE_ARCHIVE_SOURCE: 'ContextVar[Optional[ReferenceType[_DocumentedSnapshot]]]' = ContextVar(
    '_LIVE_ARCHIVE_SOURCE', default=None,
)
_LIVE_ARCHIVE_DOCS: 'WeakValueDictionary[int, _DocumentedSnapshot]' = WeakValueDictionary()
_ARCHIVE_DOC_IDS: 'Dict[int, Tuple[ReferenceType[_DocumentedSnapshot], int]]' = {}
_ArchiveDocsKey = Tuple[int, Tuple[Tuple[str, str], ...]]
_LIVE_ARCHIVE_COPIES: 'WeakValueDictionary[Tuple[_ArchiveDocsKey, int], _DocumentedSnapshot]' = WeakValueDictionary()
_ARCHIVE_CACHE_LOCK = RLock()
_PENDING_REPLAYS: 'WeakValueDictionary[int, _DocumentedSnapshot]' = WeakValueDictionary()
_INIT_FIELDS: 'ContextVar[Optional[Tuple[ReferenceType[BenchmarkResult], Tuple[str, ...]]]]' = ContextVar(
    '_INIT_FIELDS', default=None,
)
_CONSUMER_ANNOTATIONS: 'ContextVar[Tuple[Tuple[ReferenceType[type], Callable[[type], None]], ...]]' = ContextVar(
    '_CONSUMER_ANNOTATIONS', default=(),
)
_TYPE = cast(type, type)
_TYPE_ATTRIBUTES = cast(Mapping[str, object], _TYPE.__dict__)
_CLASS_MRO = cast(MemberDescriptorType, _TYPE_ATTRIBUTES['__mro__'])
_CLASS_DICT = cast(GetSetDescriptorType, _TYPE_ATTRIBUTES['__dict__'])
_CLASS_GETATTRIBUTE = cast(Callable[[type, str], object], _TYPE_ATTRIBUTES['__getattribute__'])
_CLASS_SETATTR = cast(Callable[[type, str, object], None], _TYPE.__setattr__)
_CLASS_ANNOTATE = _TYPE_ATTRIBUTES.get('__annotate__')
_PARTIAL_STORAGE = cast(GetSetDescriptorType, cast(Mapping[str, object], _CLASS_DICT.__get__(_PARTIAL))['__dict__'])
_SIMPLE_NAMESPACE = cast(type, SimpleNamespace)
_USER_DICT = cast(type, UserDict)
_USER_LIST = cast(type, UserList)
_USER_DICT_STORAGE = cast(GetSetDescriptorType, cast(Mapping[str, object], _CLASS_DICT.__get__(_USER_DICT))['__dict__'])
_CHAIN_MAP = cast(type, ChainMap)
_CHAIN_MAP_STORAGE = cast(GetSetDescriptorType, cast(Mapping[str, object], _CLASS_DICT.__get__(_CHAIN_MAP))['__dict__'])
_MAPPING_BASES: Tuple[type, ...] = (dict, OrderedDict, defaultdict, _USER_DICT, _CHAIN_MAP)
_MAPPING_STATE_MEMBERS = (
    '__new__', '__reduce__', '__reduce_ex__', '__getstate__', '__setstate__', '__getnewargs__',
    '__getnewargs_ex__', '__getattribute__', '__getattr__', '__iter__', '__getitem__', '__setitem__', '__missing__',
    'items', 'keys', 'data', 'maps',
)
DEFAULT_WARMUP_SECONDS = DATA['default_warmup_seconds']
DEFAULT_MEASUREMENT_SECONDS = DATA['default_measurement_seconds']
DEFAULT_AUTO_MAX_SECONDS = DATA['default_auto_max_seconds']
DEFAULT_MAX_DEVIATION_PERCENT = DATA['default_max_deviation_percent']
DEFAULT_CONFIDENCE_PERCENT = DATA['default_confidence_percent']
MeasurementMode = Union[float, int, Literal['auto']]
if TYPE_CHECKING:  # pragma: no cover
    # Existing clients can store their own label or enumeration in mode.
    _StoredMode = Union[float, str, Enum]
else:
    _StoredMode = MeasurementMode
# A local client class can be serialized by value. Its wrapped hooks run
# in this module's globals, so serializers must resolve their module here.
_HOOK_ATTRIBUTES = tuple(name for name in WRAPPER_ASSIGNMENTS if name != '__module__')
_MEASUREMENT_FIELDS = ('mode', 'max_deviation_percent', 'confidence_percent', 'target_met')
_POLICY_METADATA: Mapping[str, bool] = {'benchset_measurement': True}


def _is_auto(value: object) -> bool:
    return issubclass(type(value), str) and str.__str__(cast(str, value)) == 'auto'


def _is_policy_field(member: 'Field[object]') -> bool:
    return cast(Mapping[str, object], member.metadata).get('benchset_measurement') is True


def _is_result_base(model: type) -> bool:
    return _class_namespace(model).get('_benchset_result_base') is model


def _result_base(model: type) -> Optional[type]:
    """Resolve the original result class even if reload() has rebound its global name."""
    for base in _class_mro(model):
        if _is_result_base(base):
            return base
    return None


def _result_schema(snapshot: 'BenchmarkResult') -> Mapping[str, 'Field[object]']:
    # A reader can project away columns that the constructor must initialize.
    return cast(Mapping[str, 'Field[object]'], _class_member(_class_mro(type(snapshot)), '__dataclass_fields__'))


def _inherited_fields(owner: type) -> Optional[Mapping[str, 'Field[object]']]:
    namespace = _class_namespace(owner)
    if '__dataclass_fields__' in namespace:
        return None
    return cast(Optional[Mapping[str, 'Field[object]']], namespace.get('_benchset_inherited_fields'))


def _measurement_keys(snapshot: 'BenchmarkResult') -> Tuple[str, ...]:
    """Skip fields owned by a consumer, even if they share a policy field's name."""
    if type(snapshot) is BenchmarkResult:
        return _MEASUREMENT_FIELDS
    schema = _result_schema(snapshot)
    return tuple(key for key in _MEASUREMENT_FIELDS if key in schema and _is_policy_field(schema[key]))


def _has_auto_policy(result: 'BenchmarkResult') -> bool:
    # A legacy application can assign its own mode = 'auto' after super().
    # Genuine automatic records always have both requested percentages.
    keys = _measurement_keys(result)
    targets = [k for k in ('confidence_percent', 'max_deviation_percent') if k in keys]
    if 'mode' not in keys:
        # A client can own mode but load the remaining columns from an
        # automatic snapshot. An application verdict alone is insufficient.
        return bool(targets) and all(cast(object, getattr(result, key, None)) is not None for key in targets)
    # A client can also replace 'auto' with its own label after construction.
    # Both targets together identify the original measurement in either case.
    return (len(targets) == 2 or _is_auto(result.mode)) and all(
        cast(object, getattr(result, key)) is not None for key in targets
    )


def _stored_value(snapshot: '_DocumentedSnapshot', stored: Mapping[str, object], name: str) -> object:
    """Read a client assignment without evaluating properties or class defaults."""
    if name in stored:
        return stored[name]
    member = _class_member(_class_mro(type(snapshot)), name)
    if type(member) is MemberDescriptorType:
        with suppress(AttributeError):
            return cast(object, member.__get__(snapshot))
    return _MISSING


def _same_duration(mode: object, seconds: object) -> bool:
    """Allow separate decoded numbers without calling a client equality hook."""
    return (type(mode) in (float, int) and type(seconds) in (float, int) and mode == seconds)


class _ClientArgument(NamedTuple):
    name: str
    type: object
    default: object


def _incompatible_column(member: 'Union[Field[object], _ClientArgument]') -> bool:
    """Identify simple client declarations without evaluating forward references."""
    annotation = cast(object, member.type)
    if member.name == 'mode':
        # A default string can also belong to a union accepting numbers.
        return (annotation is str
                or (isinstance(member.default, Enum) and annotation is type(member.default))
                or (type(annotation) is str and annotation in ('str', 'Optional[str]', 'str | None'))
                or cast(Tuple[object, ...], typing.get_args(annotation)) == (str, type(None)))
    return (annotation is bool or annotation is float or annotation is int
            or (type(annotation) is str and annotation in ('bool', 'float', 'int')))


def _adapt_result_row(schema: Mapping[str, 'Union[Field[object], _ClientArgument]'], kwargs: Dict[str, object]) -> None:
    """Accept a vars()/asdict() export even when the client owns a new column."""
    if 'measurement_seconds' not in kwargs:
        return
    # Recognize a projection of a base export before removing docs. A
    # client's own export places its fields at their declaration positions,
    # even when their values match a duration or an empty column.
    columns = tuple(name for name in kwargs if name in _result_fields)
    mode = kwargs.get('mode')
    seconds = kwargs['measurement_seconds']
    duration = mode is seconds or _same_duration(mode, seconds)
    fixed = 'mode' in kwargs and not _is_auto(mode)
    # replace() supplies the legacy fields too, including elapsed_seconds.
    # A complete policy or docs distinguishes a row from those arguments.
    exported = 'docs' in kwargs or all(name in kwargs for name in _MEASUREMENT_FIELDS)
    ordered = fixed and exported and any(
        columns == tuple(name for name in layout if name in kwargs) for layout in _RESULT_EXPORTS
    )
    ambiguous = fixed and not ordered and duration and (not exported or columns == tuple(sorted(columns)))
    for name in _MEASUREMENT_FIELDS:
        member = schema.get(name)
        if name not in kwargs:
            continue
        if not isinstance(member, _ClientArgument):
            if member is None or not member.init or cast(object, getattr(member, '_field_type', None)) is _DATACLASS_CLASSVAR:
                kwargs.pop(name)
                continue
            if _is_policy_field(member) or (member.default is MISSING and member.default_factory is MISSING):
                continue
        # Sorting keys or filtering empty columns can erase that distinction.
        # Keep valid client values, including explicit nulls on optional fields.
        redundant = duration if name == 'mode' else kwargs[name] is None
        if redundant and (ordered or (ambiguous and _incompatible_column(member))):
            kwargs.pop(name)


def _restore_measurement_fields(
    snapshot: 'BenchmarkResult', kwargs: Dict[str, object], keys: Tuple[str, ...],
) -> Tuple[str, ...]:
    active = _active_archive_schema()
    if active is not None and active.snapshot is snapshot and active.pre_auto:
        # This constructor handles the old row. Do not reapply defaults
        # after the client's post-init hook has computed its own values.
        active.pre_auto = False
    elif type(snapshot) is not BenchmarkResult:
        if keys != _MEASUREMENT_FIELDS:
            _adapt_result_row(_result_schema(snapshot), kwargs)
        stored = _snapshot_dict(snapshot)
        keys = tuple(key for key in keys if key in kwargs or _stored_value(snapshot, stored, key) is _MISSING)
    for key in keys:
        object.__setattr__(snapshot, key, kwargs.pop(key, None))
    return keys


def _archive_policy(snapshot: '_DocumentedSnapshot', *, client_reader: bool) -> Tuple[bool, Tuple[str, ...]]:
    """Tag non-default settings, or omit redundant fields to preserve old positional records."""
    if not isinstance(snapshot, BenchmarkResult):
        return False, ()
    keys = _measurement_keys(snapshot)
    if client_reader and keys == _MEASUREMENT_FIELDS and not _has_auto_policy(snapshot):
        # A reflective writer never included computed labels among the init fields.
        return False, keys
    for key in keys:
        default = cast(object, getattr(snapshot, 'measurement_seconds', None)) if key == 'mode' else None
        if cast(object, getattr(snapshot, key, None)) is not default:
            return True, ()
    return False, keys


def _memory_unit(benchmark: str) -> Optional[str]:
    if issubclass(type(benchmark), str):
        return _MEMORY_UNITS.get(str.__str__(benchmark))
    return None


def _score_metadata(benchmark: str) -> Tuple[str, ReferenceRun]:
    unit = _memory_unit(benchmark)
    return (_CPU_UNIT, PI_REFERENCE_RUN) if unit is None else (unit, PI_MEMORY_REFERENCE_RUN)


def _class_namespace(cls: type) -> Mapping[str, object]:
    return cast(Mapping[str, object], _CLASS_DICT.__get__(cls))


def _class_mro(cls: type) -> Tuple[type, ...]:
    return cast(Tuple[type, ...], _CLASS_MRO.__get__(cls))


def _raw_annotations(namespace: Mapping[str, object]) -> object:
    return namespace.get('__annotations__', namespace.get('__annotations_cache__'))


def _declares_annotation(cls: type, name: str = 'docs') -> bool:
    namespace = _class_namespace(cls)
    annotations = _raw_annotations(namespace)
    if issubclass(type(annotations), dict):
        contains = cast(Callable[[Dict[str, object], str], bool], dict.__contains__)
        return contains(cast(Dict[str, object], annotations), name)
    annotate = namespace.get('__annotate_func__')
    if type(annotate) is _FUNCTION:  # pragma: no cover (<py314)
        return _compiled_annotation(cast(FunctionType, annotate), name)
    return False


def _compiled_annotation(function: FunctionType, name: str) -> bool:  # pragma: no cover (<py314)
    code = function.__code__
    if (code.co_name != '__annotate__' or '__classdict__' not in code.co_freevars
            or name not in cast(Tuple[object, ...], code.co_consts)):
        return False

    # Inspect the compiler's declared keys without executing postponed type expressions.
    from dis import get_instructions  # noqa: PLC0415

    captures = dict(zip(code.co_freevars, function.__closure__ or ()))
    conditional = captures.get('__conditional_annotations__')
    active = cast(Set[int], conditional.cell_contents) if conditional is not None else set()
    instructions = tuple(cast(Iterable['_AnnotationInstruction'], get_instructions(code)))
    skip_until = -1
    for before, key, after, jump in zip(instructions, instructions[1:], instructions[2:], instructions[3:]):
        if key.offset < skip_until:
            continue
        if (key.opname == 'LOAD_DEREF' and key.argval == '__conditional_annotations__'
                and after.opname == 'CONTAINS_OP' and jump.opname == 'POP_JUMP_IF_FALSE'
                and before.argval not in active):
            skip_until = cast(int, jump.argval)
        elif key.opname == 'LOAD_CONST' and key.argval == name and after.opname == 'STORE_SUBSCR':
            return True
    return False


def _declared_schema(cls: type) -> Optional[Mapping[str, 'Field[object]']]:
    schema = _class_namespace(cls).get('__dataclass_fields__')
    if schema is None:
        return None
    if type(schema) is dict:
        return cast(Mapping[str, 'Field[object]'], schema)
    with _archive_schema(None):
        return cast(Mapping[str, 'Field[object]'], _CLASS_GETATTRIBUTE(cls, '__dataclass_fields__'))


def _is_catalog_docs(member: 'Field[object]') -> bool:
    return cast(Mapping[str, object], member.metadata).get('benchset_docs') is True


def _declares_catalog_docs(model: type) -> Optional[bool]:
    """Return None when this class leaves docs to an ancestor."""
    schema = _declared_schema(model)
    member = schema.get('docs') if schema is not None else None
    if member is not None:
        if not _is_catalog_docs(member):
            return False
        origins = cast(Tuple[type, ...], _class_namespace(type(member)).get('origins', ()))
        if any(model is origin for origin in origins):  # pragma: no branch
            return True
    return False if _declares_annotation(model) else None


def _uses_catalog_docs(model: type) -> bool:
    if model is Progress or model is BenchmarkResult:
        return True
    return next((owns for base in _class_mro(model) if (owns := _declares_catalog_docs(base)) is not None), False)  # pragma: no branch


def _snapshot_dict(snapshot: '_DocumentedSnapshot') -> Dict[str, object]:
    hierarchy = _class_mro(type(snapshot))
    storage = next(descriptor for base in hierarchy
                   if type(descriptor := _class_namespace(base).get('__dict__')) is GetSetDescriptorType
                   and descriptor.__name__ == '__dict__'
                   and any(owner is descriptor.__objclass__ for owner in hierarchy))
    return cast(Dict[str, object], storage.__get__(snapshot))


class _InferredDocs(NamedTuple):
    owner: 'ReferenceType[_DocumentedSnapshot]'
    docs_id: int
    benchmark: Optional[str]


_INFERRED_DOCS: Dict[int, _InferredDocs] = {}


def _store_catalog_docs(snapshot: '_DocumentedSnapshot') -> Optional[Dict[str, str]]:
    attributes = _snapshot_dict(snapshot)
    identity = id(snapshot)
    inference = _INFERRED_DOCS.get(identity)
    stored = attributes.get('docs', _MISSING)
    if inference is not None and inference.docs_id != id(stored):
        inference = None
    if inference is None and stored is not _MISSING and stored is not None:
        return cast(Dict[str, str], stored)
    if not _uses_catalog_docs(type(snapshot)):
        if stored is _MISSING:
            raise AttributeError('docs')
        return None
    try:
        benchmark = snapshot.benchmark
    except AttributeError:
        # The benchmark can still be unset in a draft created by a subclass.
        return {}
    name = _catalog_key(benchmark)
    if inference is not None:
        # A consumer may read docs before normalizing benchmark, then edit or keep that map.
        original = BENCHMARKS_DOCS.get(inference.benchmark or '', {})
        if name == inference.benchmark or _catalog_docs_items(stored) != tuple(sorted(original.items())):
            return cast(Dict[str, str], stored)
    docs = _docs_for_name(benchmark)
    # Publish one map even if several threads read an unpopulated field at once.
    with _ARCHIVE_CACHE_LOCK:
        latest = attributes.get('docs', _MISSING)
        if latest is not stored and latest is not _MISSING and latest is not None:
            return cast(Dict[str, str], latest)
        if inference is None:
            def discard_inference(_owner: 'ReferenceType[_DocumentedSnapshot]') -> None:
                _INFERRED_DOCS.pop(identity, None)

            owner = ref(snapshot, discard_inference)
        else:
            owner = inference.owner
        _INFERRED_DOCS[identity] = _InferredDocs(owner, id(docs), name)
        attributes['docs'] = docs
        return docs


def _has_archive_reader(owner: type, *, direct: bool = False) -> bool:
    # Only a prepared reader needs layout tracking. The default descriptor
    # can also delegate to an unrelated mixin or load a plain dictionary.
    setter = _class_member(_class_mro(owner), '__setstate__')
    return (issubclass(type(setter), _ArchiveReader) and setter is not _class_namespace(BenchmarkResult).get('__setstate__')
            and not (direct and cast(_ArchiveReader, setter).public_layout))


def _index_archive_docs(snapshot: '_DocumentedSnapshot', docs: object) -> None:
    """Retain one lookup per live owner, including when a client replaces its map."""
    identity, key = id(snapshot), id(docs)
    with _ARCHIVE_CACHE_LOCK:
        previous = _ARCHIVE_DOC_IDS.get(identity)
        if previous is None:
            def discard(_owner: 'ReferenceType[_DocumentedSnapshot]') -> None:
                _ARCHIVE_DOC_IDS.pop(identity, None)

            owner = ref(snapshot, discard)
        else:
            owner, old = previous
            if old != key and _LIVE_ARCHIVE_DOCS.get(old) is snapshot:
                del _LIVE_ARCHIVE_DOCS[old]
        _ARCHIVE_DOC_IDS[identity] = owner, key
        _LIVE_ARCHIVE_DOCS[key] = snapshot


class _SnapshotDocs:
    """Supply missing docs for manual snapshots and pre-catalog archives."""

    def __get__(
        self, snapshot: Optional['_DocumentedSnapshot'], owner: type,
    ) -> object:
        if snapshot is None:
            # A consumer can redeclare docs without inheriting the archive default.
            if not _uses_catalog_docs(owner):
                raise AttributeError('docs')
            return MISSING
        docs = _store_catalog_docs(snapshot)
        source = _LIVE_ARCHIVE_SOURCE.get()
        if type(docs) is dict:
            active = _active_archive_schema()
            if active is not None and active.snapshot is snapshot:
                active.read_docs = True
            elif active is None and owner is not Progress and owner is not BenchmarkResult:
                if _has_archive_reader(owner, direct=True) and _uses_catalog_docs(owner) and _snapshot_owns_docs(snapshot, docs):
                    _index_archive_docs(snapshot, docs)
                    if _direct_archive_field_read(owner):
                        copy_key = _docs_copy_key(owner, docs)
                        if copy_key is not None:
                            with _ARCHIVE_CACHE_LOCK:
                                _LIVE_ARCHIVE_COPIES[(copy_key, id(snapshot))] = snapshot
        if source is not None and source() is snapshot:
            _index_archive_docs(snapshot, docs)
        return docs

    def __set__(self, snapshot: '_DocumentedSnapshot', value: Optional[Dict[str, str]]) -> None:
        storage = _snapshot_dict(snapshot)
        _INFERRED_DOCS.pop(id(snapshot), None)
        if value is None and _uses_catalog_docs(type(snapshot)):
            storage.pop('docs', None)
        else:
            storage['docs'] = value

    def __delete__(self, snapshot: '_DocumentedSnapshot') -> None:
        _INFERRED_DOCS.pop(id(snapshot), None)
        if _snapshot_dict(snapshot).pop('docs', _MISSING) is _MISSING:
            raise AttributeError('docs')


@dataclass
class _ConsumerDocsAttribute:
    docs: ClassVar[Dict[str, str]]


_CONSUMER_DOCS_MEMBER = cast(Mapping[str, 'Field[object]'], _ConsumerDocsAttribute.__dataclass_fields__)['docs']


if TYPE_CHECKING:  # pragma: no cover
    class _InheritedForwardRef:
        def __init__(self, expression: str, declaring_class: type) -> None: ...
elif sys.version_info < (3, 14):  # pragma: no branch
    class _InheritedForwardRef(ForwardRef, _root=True):  # pragma: no cover (>=py314)
        __slots__ = ('_declaring_class',)

        def __init__(self, expression: str, declaring_class: type) -> None:
            class_scope = {'is_class': True} if hasattr(ForwardRef, '__forward_is_class__') else {}
            super().__init__(expression, is_argument=False, **class_scope)
            self._declaring_class = declaring_class

        def _evaluate(self, globalns: object, _localns: object, *args: object, **kwargs: object) -> object:
            namespace = _class_namespace(self._declaring_class)
            module = sys.modules.get(namespace['__module__'])
            return super()._evaluate(vars(module) if module is not None else globalns, dict(namespace), *args, **kwargs)


def _scoped_docs_reference(owner: type, annotation: str, *, resolve: bool = False) -> object:
    if sys.version_info >= (3, 14):  # pragma: no cover (<py314)
        # The supported runtime accepts owner even though the bundled stubs omit it.
        reference = ForwardRef(annotation, module=owner.__module__, owner=owner, is_argument=False, is_class=True)  # type: ignore[call-arg]
        if resolve:
            functions = cast(Mapping[str, object], vars(typing))
            evaluate = cast('_ForwardReferenceEvaluator', functions['evaluate_forward_ref'])
            module = sys.modules.get(owner.__module__)
            module_globals = {} if module is None else cast(Dict[str, object], vars(module))
            return evaluate(reference, owner=owner, locals=dict(_class_namespace(owner)), globals=module_globals)
        return reference
    return _InheritedForwardRef(annotation, owner)  # pragma: no cover (>=py314)


def _inherited_docs_annotation(owner: type, member: 'Field[object]', *, resolve: bool = False) -> object:
    annotation = cast(object, member.type)
    return _scoped_docs_reference(owner, annotation, resolve=resolve) if type(annotation) is str else annotation


def _preserve_consumer_docs_schema(model: type, schema: Mapping[str, 'Field[object]']) -> None:
    members = {**schema, 'docs': _CONSUMER_DOCS_MEMBER}
    _CLASS_SETATTR(model, '__dataclass_fields__', _ArchiveFields(members) if issubclass(model, BenchmarkResult) else members)


@dataclass(frozen=True)
class _PolicyRecord:
    """Tag new records inside the original archive, whose tuple arity is fixed."""
    data: object


class _CatalogArchiveState(NamedTuple):
    payload: object
    docs: Dict[str, str]


_ArchivePath = Tuple[Tuple[int, int], ...]
_ArchiveKey = Union[int, str]
_ArchiveChild = Tuple[Optional[_ArchiveKey], object]


class _ConsumerArchiveState(NamedTuple):
    payload: object
    docs_position: Optional[int] = None
    named_path: Optional[_ArchivePath] = None


@dataclass
class _ArchiveSchema:
    snapshot: '_DocumentedSnapshot'
    legacy: bool
    stock: bool
    foreign_getter: bool
    source: Optional[type] = None
    docs_position: Optional[int] = None
    astuple: bool = False
    read_docs: bool = False
    has_policy: bool = False
    omit_policy: Tuple[str, ...] = ()
    pre_auto: bool = False
    named: Optional[object] = None
    payload: object = _MISSING


def _active_archive_schema() -> Optional[_ArchiveSchema]:
    return next(iter(_ARCHIVE_SCOPE.get()), None)


def _archive_frame(depth: int) -> Optional[FrameType]:
    try:
        return sys._getframe(depth + 1)
    except Exception:  # noqa: BLE001 - an audit hook can deny optional frame access with any exception
        return None


def _archive_frame_code(frame: Optional[FrameType]) -> Optional[CodeType]:
    if frame is not None:
        with suppress(Exception):
            return frame.f_code
    return None


def _archive_frames(
    frame: Optional[FrameType], *, before: Optional[CodeType] = None,
) -> Iterator[Tuple[FrameType, CodeType]]:
    while frame is not None and (code := _archive_frame_code(frame)) is not None and code is not before:
        yield frame, code
        frame = frame.f_back


def _find_archive_caller(depth: int, expected: Optional[CodeType]) -> Optional[FrameType]:
    for frame, code in _archive_frames(_archive_frame(depth + 1)):
        if code is expected:
            return frame
    return None


def _dataclass_is_processing(model: type) -> bool:  # pragma: no cover (<py314)
    caller = _find_archive_caller(2, _DATACLASS_PROCESS_CODE)
    return caller is not None and cast(Mapping[str, object], caller.f_locals).get('cls') is model


def _fields_target(caller: Optional[FrameType]) -> Tuple[Optional[object], Optional[FrameType]]:
    # dataclasses.fields reads the field type through a generator on CPython.
    for frame, code in islice(_archive_frames(caller), 2):
        if code is _DATACLASS_FIELDS_CODE:
            return cast(Mapping[str, object], frame.f_locals)['class_or_instance'], frame.f_back
        if code is _DATACLASS_PROCESS_CODE:
            return cast(Mapping[str, object], frame.f_locals)['cls'], frame
    return None, None


if TYPE_CHECKING:  # pragma: no cover
    class _FormattedSignature(Protocol):
        def __call__(self, target: object, /, *, annotation_format: object) -> Signature: ...

    class _AnnotationFormats(Protocol):
        FORWARDREF: object
        STRING: object

    class _ForwardReferenceEvaluator(Protocol):
        def __call__(
            self, reference: ForwardRef, /, *, owner: type, locals: Dict[str, object], globals: Dict[str, object],  # noqa: A002
        ) -> object: ...

    class _CatalogDocsField(Field[object]):
        descriptor: ClassVar[object]
        origins: ClassVar[Tuple[type, ...]]

    class _InheritedPseudoField(Field[object]):
        pass

    class _MeasurementField(Field[object]):
        pass
else:
    class _MeasurementField(Field):
        """Accept policy keywords without generating writes to client-owned attributes."""
        __slots__ = ()
        if sys.version_info < (3, 10):  # pragma: no cover (>=py310)
            kw_only = True

        def __getattribute__(self, name: str) -> object:
            # The adapter already stored these values. Skip just the assignment,
            # using the same path as InitVar in the generated constructor body.
            if name == '_field_type' and _archive_frame_code(_archive_frame(1)) is _DATACLASS_FIELD_INIT_CODE:
                return _DATACLASS_INITVAR
            # Without kw_only the decorator would shift positional arguments.
            if (sys.version_info < (3, 10) and name == 'init'  # pragma: no cover (>=py310)
                    and _find_archive_caller(2, _DATACLASS_PROCESS_CODE) is not None):
                return False
            return super().__getattribute__(name)

    class _CatalogDocsField(Field):
        __slots__ = ()
        descriptor: ClassVar[object]
        origins: ClassVar[Tuple[type, ...]]

        def __getattribute__(self, name: str) -> object:
            # Omit generated initialization while allowing keyword input to schema readers.
            if name == 'init':
                return None
            if name == 'kw_only':
                return True
            if name == 'default' and sys.version_info >= (3, 10):  # pragma: no cover (<py310)
                # The archive default describes omitted input. Generated constructors need no assignment.
                code = _archive_frame_code(_archive_frame(1))
                if code is _DATACLASS_FIELD_INIT_CODE and code is not None:
                    return MISSING
            elif name == '_field_type':
                target, caller = _fields_target(_archive_frame(1))
                if target is not None:
                    owner = cast(type, target) if issubclass(type(target), _TYPE) else type(target)
                    code = _archive_frame_code(caller)
                    # Catalog docs use the snapshot dictionary and are absent from historical positional state.
                    if code is not None and code in (_DATACLASS_ADD_SLOTS_CODE, _DATACLASS_SETSTATE_CODE):  # pragma: no cover (<py310)
                        return MISSING
                    if code is _DATACLASS_PROCESS_CODE:
                        # Class registration mixins can intercept the usual subclass hook.
                        if _has_unprepared_reader(owner):
                            _DocumentedSnapshot._prepare_snapshot_type(owner, creating_class=True)
                    elif (not _owns_catalog_docs(owner, _class_namespace(__class__)['descriptor'])
                          or _late_legacy_reader(caller, target, owner)):
                        return MISSING
            return super().__getattribute__(name)

    class _InheritedPseudoField(Field):
        __slots__ = ()

        def __setattr__(self, name: str, value: object) -> None:
            if name == '_field_type' and value is _DATACLASS_FIELD:
                # Retain the already classified kind while the decorator installs the scoped annotation.
                self.__class__ = Field
            else:
                super().__setattr__(name, value)


def _dataclass_fields_caller() -> Optional[FrameType]:
    caller = _find_archive_caller(2, _DATACLASS_FIELDS_CODE)
    return None if caller is None else caller.f_back


class _DeferredInitializer:  # pragma: no cover (<py314)
    """Run the adapter but let the caller choose when and how to resolve annotations."""
    # Let inspect treat this proxy as the original function. getfullargspec
    # reads its code and defaults directly, ignoring __wrapped__.
    __class__ = _FUNCTION
    __wrapped__: '_SnapshotInvocation'

    def __init__(self, init: '_SnapshotInvocation', invoke: '_SnapshotInvocation') -> None:
        def explicit_signature(method: object) -> bool:
            return hasattr(method, '__signature__')

        update_wrapper(self, init)
        self._invoke = invoke
        self._source = cast(object, unwrap(init, stop=explicit_signature))

    def __copy__(self, _memo: object = None) -> '_DeferredInitializer':
        return self

    __deepcopy__ = __copy__

    def __reduce__(self) -> Tuple[type, Tuple['_SnapshotInvocation', '_SnapshotInvocation']]:
        return type(self), (self.__wrapped__, self._invoke)

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(self._source, name))

    def __get__(self, instance: Optional[object], owner: type) -> object:
        return self if instance is None else MethodType(self, instance)

    def __call__(self, /, *args: object, **kwargs: object) -> object:
        return self._invoke(*args, **kwargs)


def _is_python_function(member: object) -> bool:
    return type(member) is _FUNCTION or type(member) is _DeferredInitializer


def _wrapped_functions(member: object) -> Iterator['_PythonFunction']:
    seen: Set[int] = set()
    while _is_python_function(member) and id(member) not in seen:
        seen.add(id(member))
        if type(member) is _FUNCTION:
            yield cast('_PythonFunction', member)
        member = cast(Mapping[str, object], vars(member)).get('__wrapped__')


def _foreign_archive_payload(frame: Optional[FrameType], target: object) -> object:
    by_type = issubclass(type(target), _TYPE)
    model = cast(type, target) if by_type else type(target)
    readers: Dict[int, Tuple[str, str]] = {}
    for owner in _class_mro(model):
        member = _class_namespace(owner).get('__setstate__')
        position = 1
        keywords: Mapping[str, object] = {}
        if type(member) is _PARTIAL_METHOD:
            method = cast('_PartialMethod', member)
            member, position, keywords = method.func, position + len(method.args), method.keywords
        functions: Iterable[object]
        if type(member) is _DISPATCH_METHOD:
            functions = cast('_DispatchMethod', member).dispatcher.registry.values()
        else:
            functions = (member,)
        for function in functions:
            for layer in _wrapped_functions(function):
                code = layer.__code__
                for parameter in code.co_varnames[position:code.co_argcount + code.co_kwonlyargcount]:
                    if parameter not in keywords:
                        readers.setdefault(id(code), (code.co_varnames[0], parameter))
                        break
    if readers:
        boundary = cast('_PythonFunction', _restore_archive).__code__
        for current, code in _archive_frames(frame, before=boundary):
            if (parameters := readers.get(id(code))) is not None:
                receiver, payload = parameters
                values = cast(Mapping[str, object], current.f_locals)
                instance = values.get(receiver)
                if instance is target or (by_type and type(instance) is model):
                    return values.get(payload, _MISSING)
    return _MISSING


def _has_unprepared_reader(owner: type) -> bool:
    reader = _class_member(_class_mro(owner), '__setstate__')
    restore_slots = cast(object, getattr(_DocumentedSnapshot, '_restore_slotted_snapshot', _MISSING))
    return (reader is not _MISSING and reader is not None and reader is not _DATACLASS_SETSTATE
            and reader is not restore_slots and not issubclass(type(reader), _ArchiveReader))


def _late_legacy_reader(frame: Optional[FrameType], target: object, owner: type) -> bool:
    if frame is None or _ARCHIVE_SCOPE.get() is not _UNSCOPED_ARCHIVE or not _has_unprepared_reader(owner):
        return False
    payload = _archive_contents(_foreign_archive_payload(frame, target))
    if payload is _MISSING:
        return False
    state = _named_archive_state(payload, owner)
    record = _record_entries(state)
    if record is not None:
        return _mapping_docs(record) is _MISSING and _live_archive_layout(state, owner)[0]
    positional = _archive_sequence(state)
    if positional is None:
        return False
    position, names = _catalog_field_layout(owner)
    # A short current record can still carry docs explicitly in the catalog column.
    return (position < len(positional) < len(names) and positional[position] is not None
            and _catalog_docs_items(positional[position]) is None)


def _allocator_replay_requested(snapshot_type: type) -> bool:
    allocator = _class_member(_class_mro(snapshot_type), '__new__')
    if type(allocator) is staticmethod:
        allocator = cast(object, allocator.__func__)
    codes = {id(function.__code__) for function in _wrapped_functions(allocator)}
    if codes:
        for frame, code in _archive_frames(_archive_frame(2)):
            if id(code) in codes and code.co_argcount and code.co_flags & CO_VARKEYWORDS:
                values = cast(Mapping[str, object], frame.f_locals)
                if values.get(code.co_varnames[0]) is snapshot_type:
                    position = code.co_argcount + code.co_kwonlyargcount + bool(code.co_flags & CO_VARARGS)
                    keywords = values.get(code.co_varnames[position])
                    if type(keywords) is dict and 'docs' in keywords:
                        return True
    return False


def _called_by_stock_reducer(code: CodeType) -> bool:  # pragma: no cover (<py310)
    caller = _archive_frame(2)
    caller_code = _archive_frame_code(caller)
    if caller is not None and caller_code is not None and caller_code is _COPYREG_REDUCER_CODE:
        caller_code = _archive_frame_code(caller.f_back)
    return caller_code is code


if TYPE_CHECKING:  # pragma: no cover
    _ArchiveFieldStorage = UserDict[str, 'Field[object]']
else:
    _ArchiveFieldStorage = UserDict


class _ArchiveFields(_ArchiveFieldStorage):
    """Expose the underlying dict except while applying an archive layout."""

    def _result_fields(self, snapshot: '_DocumentedSnapshot', owner: type) -> Mapping[str, 'Field[object]']:
        if _class_member(_class_mro(owner), '__setstate__') is _DATACLASS_SETSTATE:  # pragma: no cover (<py310)
            # Protocols 0 and 1 can invoke the stock slotted reader before
            # __new__ has prepared this class. Python 3.10 installs that reader
            # unconditionally after __init_subclass__. Delegate once, then give
            # the stock zip(fields(self), state) no further assignments to make.
            caller = _dataclass_fields_caller()
            if caller is not None and _archive_frame_code(caller) is _DATACLASS_SETSTATE_CODE:
                state = cast(Mapping[str, object], caller.f_locals)['state']
                _DocumentedSnapshot._restore_slotted_snapshot(snapshot, state)
                return {}
        # A legacy constructor derives fixed mode. Explicit changes still
        # pass through replace() as keywords.
        if (_archive_frame_code(_archive_frame(2)) is _DATACLASS_REPLACE_CODE
                and not _has_auto_policy(cast('BenchmarkResult', snapshot))):
            return {name: member for name, member in self.data.items() if not _is_policy_field(member)}
        return self.data

    def _reader_fields(self, active: _ArchiveSchema, payload: object, omit_docs: bool) -> Mapping[str, 'Field[object]']:
        """Match a reflective reader's columns to the record saved before auto existed."""
        members = {k: v for k, v in self.data.items() if not _is_catalog_docs(v)} if omit_docs else self.data
        if active.omit_policy:
            return {k: v for k, v in members.items() if k not in active.omit_policy}
        if active.has_policy or payload is _MISSING:
            return members
        policy = {k for k, v in members.items() if _is_policy_field(v)}
        # Pickle marks projected rows. A consumer may also replay a
        # current record directly, with an optional version envelope.
        if not policy or _has_policy_columns(payload, policy, members):
            return members
        active.pre_auto = True
        return {k: v for k, v in members.items() if k not in policy}

    @staticmethod
    def _append_docs(members: Mapping[str, 'Field[object]'], position: int) -> Mapping[str, 'Field[object]']:
        entries = [(name, value) for name, value in members.items() if name != 'docs']
        positions = [index for index, (_, value) in enumerate(entries)
                     if cast(object, getattr(value, '_field_type', None)) is _DATACLASS_FIELD]
        index = next(iter(positions[position:]), len(entries))
        entries.insert(index, ('docs', members['docs']))
        return dict(entries)

    def __get__(
        self, snapshot: Optional['_DocumentedSnapshot'], owner: type,
    ) -> Mapping[str, 'Field[object]']:
        if snapshot is None and (pending := _CONSUMER_ANNOTATIONS.get()):  # pragma: no cover (<py314)
            # The decorator has installed its annotations by the time it reads parent fields.
            waiting = []
            for reference, annotate in pending:
                consumer = reference()
                if consumer is not None:
                    if '__dataclass_params__' in _class_namespace(consumer):
                        annotate(consumer)
                    else:
                        waiting.append((reference, annotate))
            _CONSUMER_ANNOTATIONS.set(tuple(waiting))
        if snapshot is None:
            # The dataclass decorator merges parents first. Reintroduce consumer
            # fields at their original declaration position in the child.
            frame = _archive_frame(1)
            if frame is not None and _archive_frame_code(frame) is _DATACLASS_PROCESS_CODE:
                child = cast(Mapping[str, type], frame.f_locals)['cls']
                overrides = _policy_overrides(child)
                merged = self.data.copy()
                for key in _MEASUREMENT_FIELDS:
                    if key not in merged or not _is_policy_field(merged[key]):
                        continue
                    if key in overrides:
                        del merged[key]
                    else:
                        # The original client dataclass's keys must not change.
                        # In particular, mode would reintroduce a duration the
                        # client explicitly excluded from ordering and hashing.
                        merged[key] = copy(merged[key])
                        merged[key].compare = False
                        # On 3.8/3.9 copy() sees the decorator's temporary
                        # init=False. The persistent field must allow replace().
                        merged[key].init = True
                return merged
        active = _active_archive_schema()
        if active is None and owner is not BenchmarkResult:
            if 'docs' in self.data and _is_catalog_docs(self['docs']) and _has_archive_reader(owner, direct=True):
                if snapshot is not None:
                    docs = _snapshot_dict(snapshot).get('docs')
                    if docs is None:
                        _LIVE_ARCHIVE_SOURCE.set(ref(snapshot))
                    else:
                        _index_archive_docs(snapshot, docs)
                if _direct_archive_field_read(owner):
                    return self._append_docs(self.data, len(self))
            if snapshot is not None and any(_is_policy_field(member) for member in self.data.values()):
                return self._result_fields(snapshot, owner)
        # Coverage on Python 3.8 includes the unconsumed exit from any().
        if active is not None and (  # pragma: no branch
            snapshot is active.snapshot
            or (snapshot is None and any(base is owner for base in _class_mro(type(active.snapshot))))
        ):
            legacy, position, named = active.legacy, active.docs_position, active.named
            frame = None if legacy else _dataclass_fields_caller()
            caller = _archive_frame_code(frame)
            if caller is not None and named is not None:
                # A shared mixin can receive forwarded state without a benchset descriptor.
                payload = _foreign_archive_payload(frame, active.snapshot)
                if payload is not _MISSING and payload is not active.payload and payload is not named:
                    legacy, position, named = _live_archive_layout(payload, type(active.snapshot))
            omit_docs = (legacy or (named is not None and _mapping_docs(named) is _MISSING)
                         or (active.foreign_getter and (caller is None or caller is _DATACLASS_GETSTATE_CODE)))
            members = self._reader_fields(active, active.payload if named is None else named, omit_docs)
            if omit_docs:
                return members
            if caller is _DATACLASS_ASTUPLE_CODE and caller is not None:
                active.astuple = True
            if active.source is None:
                active.source = owner
            return members if position is None else self._append_docs(members, position)
        # A plain child reads the parent's descriptor before its first allocation.
        return _inherited_fields(owner) or self.data


@contextmanager
def _archive_schema(  # noqa: PLR0913 - preserve the state and the schema independently
    snapshot: Optional['_DocumentedSnapshot'], *, legacy: bool = True, stock: bool = False, foreign_getter: bool = False,
    layout: Tuple[Optional[int], Optional[object]] = (None, None), payload: object = _MISSING,
) -> Iterator[Optional[_ArchiveSchema]]:
    position, named = layout
    scope = None if snapshot is None else _ArchiveSchema(
        snapshot, legacy, stock, foreign_getter, docs_position=position, named=named, payload=payload,
    )
    attached = [] if scope is None else [scope]
    token = _ARCHIVE_SCOPE.set(attached)
    try:
        yield scope
    finally:
        # Deferred tasks copy the context, so expire its reference before resetting ours.
        attached.clear()
        _ARCHIVE_SCOPE.reset(token)


if TYPE_CHECKING:  # pragma: no cover
    class _AnnotationInstruction(Protocol):
        opname: str
        offset: int
        argval: object

    class _DescriptorOperation(Protocol):
        def __call__(self, member: object, snapshot: '_DocumentedSnapshot', /, *values: object) -> object: ...

    class _SnapshotInvocation(Protocol):
        def __call__(self, *args: object, **kwargs: object) -> object: ...

    class _SnapshotMethod(Protocol):
        __func__: _SnapshotInvocation
        __self__: object

    class _PythonFunction(Protocol):
        __code__: CodeType

    class _PartialMethod(Protocol):
        func: object
        args: Tuple[object, ...]
        keywords: Dict[str, object]

    class _Dispatcher(Protocol):
        registry: Mapping[type, object]

    class _DispatchMethod(Protocol):
        dispatcher: _Dispatcher


def _bind_snapshot_attribute(
    member: object, snapshot: Optional['_DocumentedSnapshot'], owner: type,
) -> object:
    getter = cast(
        Optional[Callable[[object, Optional['_DocumentedSnapshot'], type], object]],
        getattr(type(member), '__get__', None),
    )
    return member if getter is None else getter(member, snapshot, owner)


def _is_data_descriptor(member: object) -> bool:
    return hasattr(type(member), '__set__') or hasattr(type(member), '__delete__')


def _update_snapshot_attribute(
    snapshot: '_DocumentedSnapshot', name: str, member: object, method: str, *values: object,
) -> None:
    if _is_data_descriptor(member):
        accessor = cast('_DescriptorOperation', getattr(type(member), method))
        accessor(member, snapshot, *values)
    elif values:
        _snapshot_dict(snapshot)[name] = values[0]
    elif _snapshot_dict(snapshot).pop(name, _MISSING) is _MISSING:
        raise AttributeError(name)


def _set_serialized_docs(snapshot: '_DocumentedSnapshot', docs: Optional[Mapping[str, str]]) -> None:
    if docs is not None:
        stored_docs: Dict[str, str] = dict(docs)
        object.__setattr__(snapshot, 'docs', stored_docs)
    elif type(_class_member(_class_mro(type(snapshot)), 'docs')) is _SnapshotDocs and _uses_catalog_docs(type(snapshot)):
        # Fast dataclass serializers can read instance storage directly.
        storage = _snapshot_dict(snapshot)
        if 'benchmark' in storage and 'docs' not in storage:
            storage['docs'] = _docs_for_name(cast(str, storage['benchmark']))
        elif id(snapshot) in _INFERRED_DOCS:
            _store_catalog_docs(snapshot)


def _parents_after(owner: type, name: str, descriptor: object) -> Iterator[type]:
    parents = dropwhile(lambda base: _class_namespace(base).get(name) is not descriptor, _class_mro(owner))
    next(parents, None)
    return parents


def _class_member(hierarchy: Iterable[type], name: str) -> object:
    return next((attrs[name] for owner in hierarchy if name in (attrs := _class_namespace(owner))), _MISSING)


def _owns_catalog_docs(model: type, catalog: object) -> bool:
    return _class_member(_class_mro(model), 'docs') is catalog and _uses_catalog_docs(model)


def _consumer_field_mutator(
    owner: type, catalog: object, method: str, original: FunctionType,
) -> object:
    invoke = cast('_SnapshotInvocation', original)
    parent = partial(cast(Callable[[type, '_DocumentedSnapshot'], object], super), owner)
    writable = {key for key, member in (_declared_schema(owner) or {}).items() if _is_policy_field(member)}

    def client_field(snapshot: '_DocumentedSnapshot', name: str) -> bool:
        model = type(snapshot)
        if model is owner or not issubclass(type(name), str):
            return False
        key = str.__str__(name)
        if key == 'docs':
            return not _owns_catalog_docs(model, catalog)
        # A plain client subclass may already write its own mode in __init__.
        # Preserve frozen semantics on the result and on decorated subclasses.
        return (key in writable and issubclass(owner, BenchmarkResult)
                and '__dataclass_params__' not in _class_namespace(model))

    def assign(self: '_DocumentedSnapshot', name: str, value: object) -> None:
        if client_field(self, name):
            parent(self).__setattr__(name, value)
        else:
            invoke(self, name, value)

    def remove(self: '_DocumentedSnapshot', name: str) -> None:
        if client_field(self, name):
            parent(self).__delattr__(name)
        else:
            invoke(self, name)

    wrapper = cast(FunctionType, assign if method == '__setattr__' else remove)
    # Keep the defining module and globals together for serializers of local dataclasses.
    rebound = FunctionType(wrapper.__code__, cast(Dict[str, object], original.__globals__), closure=wrapper.__closure__)
    return cast(object, update_wrapper(rebound, original))


def _prepare_frozen_fields(owner: type, attributes: Mapping[str, object], catalog: object) -> None:
    with _ARCHIVE_CACHE_LOCK:
        for method in ('__setattr__', '__delattr__'):
            original = attributes.get(method)
            if type(original) is not _FUNCTION:
                continue
            function = cast(FunctionType, original)
            if function.__code__.co_filename != '<string>':
                continue
            cells = tuple(id(cast(object, cell.cell_contents)) for cell in function.__closure__ or ())
            if cells == (id(dataclasses.FrozenInstanceError), id(owner)):
                # Bypass the generated field check only for a client attribute.
                _CLASS_SETATTR(owner, method, _consumer_field_mutator(owner, catalog, method, function))


def _direct_archive_field_read(owner: type) -> bool:
    getter = _class_member(_class_mro(owner), '__getstate__')
    if type(getter) is not _FUNCTION:
        return False
    return _find_archive_caller(2, cast('_PythonFunction', getter).__code__) is not None


def _catalog_field_layout(model: type) -> Tuple[int, Tuple[str, ...]]:
    with _archive_schema(None):
        members = cast(Tuple['Field[object]', ...], fields(model))
    index = next((position for position, member in enumerate(members) if _is_catalog_docs(member)), len(members) - 1)  # pragma: no branch
    return index, tuple(member.name for member in members)


def _archive_mapping(value: object) -> Optional[Dict[object, object]]:
    if issubclass(type(value), _USER_DICT):
        storage = cast(Dict[str, object], _USER_DICT_STORAGE.__get__(value))
        value = storage.get('data')
    return cast(Dict[object, object], value) if issubclass(type(value), dict) else None


def _uses_builtin_key_equality(kind: type, base: type) -> bool:
    hierarchy = _class_mro(kind)
    attributes = _class_namespace(base)
    return all(_class_member(hierarchy, name) is attributes[name] for name in ('__eq__', '__hash__'))


def _archive_key(value: object) -> Optional[_ArchiveKey]:
    if type(value) is str or type(value) is int:
        return value
    kind = type(value)
    if issubclass(kind, str) and _uses_builtin_key_equality(kind, str):
        return str.__str__(cast(str, value))
    if issubclass(kind, int) and _uses_builtin_key_equality(kind, int):
        return int.__int__(cast(int, value))
    return None


def _mapping_envelope(
    value: object, data: Optional[Dict[object, object]], parents: FrozenSet[int] = frozenset(),
) -> Optional[Dict[object, object]]:
    # Only follow parents that retain their entries through standard pickle.
    kind = type(value)
    if kind is _SIMPLE_NAMESPACE:
        return cast(Dict[object, object], vars(value))
    if data is None and not issubclass(kind, _CHAIN_MAP):
        return None
    hierarchy = _class_mro(kind)
    base = next(base for base in hierarchy if any(base is standard for standard in _MAPPING_BASES))
    if kind is not base:
        members = (*_MAPPING_STATE_MEMBERS, '__init__') if base is OrderedDict or base is defaultdict else _MAPPING_STATE_MEMBERS
        inherited = _class_mro(base)
        if any(_class_member(hierarchy, name) is not _class_member(inherited, name) for name in members):
            return None
    if base is _USER_DICT and type(data) is not dict:
        return None
    if base is _CHAIN_MAP:
        identity = id(value)
        return None if identity in parents else _chainmap_entries(value, parents | {identity})
    return data


def _chainmap_entries(value: object, parents: FrozenSet[int]) -> Optional[Dict[object, object]]:
    maps = cast(Dict[str, object], _CHAIN_MAP_STORAGE.__get__(value)).get('maps')
    if type(maps) is not list:
        return None
    combined: Dict[object, object] = {}
    for layer in cast(List[object], maps):
        data = _mapping_envelope(layer, _archive_mapping(layer), parents)
        if data is None:
            return None
        for key, member in dict.items(data):
            name = _archive_key(key)
            if name is not None:
                combined.setdefault(name, member)
    return combined


def _record_entries(value: object) -> Optional[Dict[object, object]]:
    data = _archive_mapping(value)
    if data is None:
        data = _mapping_envelope(value, None)
    return _named_pairs(_archive_sequence(value)) if data is None else data


def _named_pairs(sequence: Optional[Sequence[object]]) -> Optional[Dict[object, object]]:
    if sequence is None:
        return None
    entries: Dict[object, object] = {}
    for value in sequence:
        pair = _archive_sequence(value)
        if pair is None or len(pair) != 2:
            return None
        name = _archive_key(pair[0])
        if name is not None:
            entries[name] = pair[1]
    return entries or None


def _archive_sequence(value: object) -> Optional[Sequence[object]]:
    if type(value) is _USER_LIST:
        value = cast(Dict[str, object], vars(value)).get('data')
    if type(value) is tuple or type(value) is list:
        return cast(Sequence[object], value)
    if issubclass(type(value), tuple):
        return tuple.__getitem__(cast(Tuple[object, ...], value), slice(None))
    if issubclass(type(value), list):
        return list.__getitem__(cast(List[object], value), slice(None))
    if issubclass(type(value), deque):
        iterate = cast(Callable[[object], Iterator[object]], deque.__iter__)
        return tuple(iterate(value))
    return None


def _has_policy_columns(payload: object, policy: Set[str], members: Mapping[str, 'Field[object]']) -> bool:
    """Recognize named and full positional records without invoking application code."""
    columns = [f for f in members.values() if cast(object, getattr(f, '_field_type', None)) is _DATACLASS_FIELD]
    width = len(columns)
    inputs = [f.name for f in columns if f.init]
    pending = [payload]
    seen: Set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        record = _record_entries(current)
        if record is not None:
            keys = {_archive_key(key) for key in dict.keys(record)}
            if 'benchmark' in keys:
                return not policy.isdisjoint(keys)
        else:
            row = _archive_sequence(current)
            if row is not None and len(row) >= len(inputs) - len(policy):
                # Do not search inside a record's samples for other records.
                if len(row) == width or (len(row) == width + 1 and _archive_scalar(type(row[0]))):
                    return True
                # A projection to init fields can have the same width as a
                # complete legacy row. Check its mode against the request.
                offset = len(row) - len(inputs)
                if offset not in (0, 1) or 'mode' not in policy:
                    return False
                values = dict(zip(inputs, row[offset:]))
                mode = values.get('mode')
                seconds = values.get('measurement_seconds')
                return _is_auto(mode) or _same_duration(mode, seconds)
        pending.extend(value for _, value in _archive_children(current) or () if not _archive_scalar(type(value)))
    return False


def _mapping_docs(record: object) -> object:
    entries = _record_entries(record)
    return _MISSING if entries is None else next(
        (value for name, value in dict.items(entries) if _archive_key(name) == 'docs'), _MISSING,
    )


def _archive_scalar(kind: type) -> bool:
    return any(kind is scalar for scalar in (str, int, float, bool, type(None)))


def _matches_snapshot_fields(snapshot: '_DocumentedSnapshot', record: Mapping[str, object]) -> bool:
    stored = _snapshot_dict(snapshot)
    # Equal translations are common across observations of the same workload.
    # Compare copied scalar fields without calling consumer getters or equality hooks.
    for name, value in record.items():
        kind = type(value)
        if not _archive_scalar(kind):
            continue
        original = _stored_value(snapshot, stored, name)
        if type(original) is kind and original is not value and original != value:
            return False
    return True


def _snapshot_columns(snapshot: '_DocumentedSnapshot') -> Tuple[str, ...]:
    base = next(base for base in _class_mro(type(snapshot)) if base is Progress or base is BenchmarkResult)  # pragma: no branch
    return _catalog_field_layout(base)[1]


def _archive_layout(
    payload: object, names: Tuple[str, ...], position: int,
    doc_sources: Callable[[object], Iterable['_DocumentedSnapshot']],
    *, snapshot: Optional['_DocumentedSnapshot'] = None,
) -> Tuple[bool, Optional[_ArchivePath]]:
    pending: List[Tuple[object, _ArchivePath]] = [(payload, ())]
    seen: Set[int] = set()
    records: Dict[Tuple[bool, bool, bool], List[Optional[_ArchivePath]]] = {}
    columns = names if snapshot is None else _snapshot_columns(snapshot)
    detail_columns = set(names) - {'benchmark', 'docs'}
    while pending:
        current, path = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        values = _record_entries(current)
        declared: Tuple[str, ...] = ()
        if values is not None:
            named = {name: value for key, value in dict.items(values) if type(name := _archive_key(key)) is str}
            doc_value = named.get('docs', _MISSING)
            named_docs = _catalog_docs_items(doc_value) is not None
            complete = all(name in named for name in columns if name != 'docs')
            has_benchmark = 'benchmark' in named
            has_detail = not detail_columns.isdisjoint(named)
            sparse = ((named_docs and (not path or has_detail))
                      or (has_benchmark and (doc_value is not _MISSING or has_detail)))
            sources = tuple(doc_sources(doc_value))
            carries_docs = bool(sources) or ((complete or sparse) and named_docs)
            if not path and complete and carries_docs:
                return True, path
            if complete or sparse or sources:
                declared = names
                snapshots = sources if snapshot is None else (snapshot,)
                matches = any(doc_value is _snapshot_dict(source).get('docs') or _matches_snapshot_fields(source, named)
                              for source in snapshots)
                # Prefer the actual snapshot and then a full record over a sparse header.
                records.setdefault((matches, complete, has_benchmark or has_detail), []).append(path if carries_docs else None)
            if complete:
                # Complete records may contain application fields with other snapshots.
                continue
        children = _archive_children(current)
        if children is None:
            continue
        if values is None:
            if len(children) >= len(names) and any(next(iter(doc_sources(value)), None) is not None
                                                   for _, value in children[position:]):
                return True, None
            if len(children) >= len(names) - 1 and not all(_record_entries(value) is not None for _, value in children):
                continue
        pending.extend((value, (*path, (index, len(children))))
                       for index, (key, value) in enumerate(children) if key not in declared)
    if records:
        candidates = records[max(records)]
        if all(path is not None for path in candidates):
            return True, candidates[0]
    return False, None


def _archive_children(payload: object) -> Optional[Sequence[_ArchiveChild]]:
    mapping = _mapping_envelope(payload, _archive_mapping(payload))
    if mapping is None:
        sequence = _archive_sequence(payload)
        if sequence is None:
            return None
        mapping = _named_pairs(sequence)
        if mapping is None:
            return tuple((None, value) for value in sequence)
    # Keep ordinals independent of insertion order without recording application keys.
    members = [(name, value) for key, value in dict.items(mapping) if (name := _archive_key(key)) is not None]

    def order(member: Tuple[_ArchiveKey, object]) -> Tuple[bool, _ArchiveKey]:
        key, _ = member
        return type(key) is str, key

    members.sort(key=order)
    return members


def _archive_named_record(payload: object, path: _ArchivePath) -> Optional[object]:
    current = payload
    for index, width in path:
        children = _archive_children(current)
        if children is None or len(children) != width:
            return None
        _, current = children[index]
    return current if _mapping_docs(current) is not _MISSING else None


def _snapshot_owns_docs(snapshot: '_DocumentedSnapshot', value: object, *, astuple: bool = False) -> bool:
    if value is _MISSING:
        return False
    docs = _snapshot_dict(snapshot).get('docs', _MISSING)
    if value is docs:
        return True
    if astuple:
        items = _catalog_docs_items(value)
        return items is not None and items == _catalog_docs_items(docs)
    return False


def _catalog_docs_items(value: object) -> Optional[Tuple[Tuple[str, str], ...]]:
    notes = _archive_mapping(value)
    if notes is None:
        return None
    items = []
    for key, note in dict.items(notes):
        language = _archive_key(key)
        if language not in ('EN', 'RU') or not issubclass(type(note), str):
            return None
        items.append((cast(str, language), str.__str__(cast(str, note))))
    return tuple(sorted(items))


def _docs_copy_key(owner: type, value: object) -> Optional[_ArchiveDocsKey]:
    items = _catalog_docs_items(value)
    return None if items is None else (id(owner), items)


def _live_archive_docs(owner: type, value: object, *, copied: bool) -> Iterable['_DocumentedSnapshot']:
    snapshot = _LIVE_ARCHIVE_DOCS.get(id(value))
    if snapshot is not None and owner is type(snapshot):
        source = cast('_DocumentedSnapshot', snapshot)
        if _snapshot_owns_docs(source, value):
            yield source
            return
    key = _docs_copy_key(owner, value) if copied else None
    if key is not None:
        with _ARCHIVE_CACHE_LOCK:
            copies = [source for (candidate, _), source in _LIVE_ARCHIVE_COPIES.items() if candidate == key]
        yield from copies


def _archive_state_parts(payload: object) -> Tuple[object, ...]:
    if issubclass(type(payload), tuple):
        state = cast(Tuple[object, ...], payload)
        if tuple.__len__(state) == 2:
            return tuple.__getitem__(state, slice(None))
    return (payload,)


def _named_archive_state(payload: object, owner: type) -> object:
    parts = _archive_state_parts(payload)
    if len(parts) != 2 or type(parts[0]) is not dict or type(parts[1]) is not dict:
        return payload
    instance, slots = cast(Tuple[Dict[object, object], Dict[object, object]], parts)
    slot_names = {name for base in _class_mro(owner) for name, member in _class_namespace(base).items()
                  if type(member) is MemberDescriptorType}
    if slots and all(type(name) is str and name in slot_names for name in slots):
        # Use both halves of a standard instance state while the consumer reads its original payload.
        return ChainMap(slots, instance)
    return payload


def _live_archive_layout(payload: object, owner: type) -> Tuple[bool, Optional[int], Optional[object]]:
    payload = _named_archive_state(payload, owner)
    public_position, names = _catalog_field_layout(owner)
    tail = len(names) - 1
    for position in (tail, public_position):
        doc_sources = partial(_live_archive_docs, owner, copied=position == tail)
        present, path = _archive_layout(payload, names, position, doc_sources)
        if present:
            if path is None:
                return False, position, None
            named = _archive_named_record(payload, path)
            return named is None, None, named
    return True, None, None


_BUILTIN_SEQUENCE_ITERATORS: Tuple[type, type] = (type(iter([None])), type(iter(())))


def _archive_contents(payload: object) -> object:
    if any(type(payload) is iterator for iterator in _BUILTIN_SEQUENCE_ITERATORS):
        # Built-in iterators expose their remaining sequence without advancing it.
        reduction = cast(Tuple[object, ...], payload.__reduce__())
        arguments = cast(Tuple[Sequence[object]], reduction[1])
        offset = cast(int, reduction[2]) if len(reduction) > 2 else 0
        return arguments[0][offset:]
    return payload


def _can_apply_archive_state(payload: object) -> bool:
    return all(part is None or _record_entries(part) is not None for part in _archive_state_parts(payload))


def _has_docs_parameter(initializer: object) -> bool:
    if type(initializer) is not _FUNCTION:
        return False
    code = cast('_PythonFunction', initializer).__code__
    return 'docs' in code.co_varnames[code.co_posonlyargcount:code.co_argcount + code.co_kwonlyargcount]


def _initializer_functions(initializer: object) -> Iterator['_PythonFunction']:
    # A tracing decorator can refer to the original constructor through a
    # closure or a module global without publishing __wrapped__.
    for function in _wrapped_functions(initializer):
        yield function
        if function.__code__.co_flags & CO_VARKEYWORDS:
            for cell in cast(FunctionType, function).__closure__ or ():
                yield from _wrapped_functions(cast(object, getattr(cell, 'cell_contents', None)))
            if function is cast(object, _init_result):
                continue  # The library's own delegate already implements the adapter.
            namespace = cast(Mapping[str, object], cast(FunctionType, function).__globals__)
            for name in function.__code__.co_names:
                yield from _wrapped_functions(namespace.get(name))


def _generated_initializer(initializer: object) -> Optional['_PythonFunction']:
    for generated in _initializer_functions(initializer):
        code = generated.__code__
        if code.co_filename != '<string>':
            continue
        names = code.co_freevars
        if 'BUILTINS' in names or '__dataclass_builtins_object__' in names:
            return generated
    return None


def _needs_docs_adapter(initializer: object) -> bool:
    function = cast('_PartialMethod', initializer).func if type(initializer) is _PARTIAL_METHOD else initializer
    if not _is_python_function(function):
        return False
    target = cast(object, unwrap(cast('_SnapshotInvocation', function), stop=_has_docs_parameter))
    return (type(target) is _FUNCTION and not _has_docs_parameter(target)
            and (not cast('_PythonFunction', target).__code__.co_flags & CO_VARKEYWORDS
                 or _generated_initializer(target) is not None))


class _ReplayInitializer:
    def __init__(self, initializer: object) -> None:
        self._initializer = initializer

    def for_inspection(self, owner: type, parents: Iterator[type]) -> object:
        """Find the constructor without evaluating its annotations or bypassing client descriptors."""
        if type(owner) is not _TYPE:
            hook = _class_member(_class_mro(type(owner)), '__init__')
            if hook is not _TYPE_ATTRIBUTES['__init__'] and type(hook) is not _FUNCTION:
                return _CLASS_GETATTRIBUTE(owner, '__init__')
        # Each inherited adapter points to the next constructor in the MRO.
        initializer: object = self
        while type(initializer) is _ReplayInitializer:
            target = initializer._initializer
            initializer = _class_member(parents, '__init__') if target is None else target
        return initializer if _is_python_function(initializer) else _CLASS_GETATTRIBUTE(owner, '__init__')

    def __get__(self, snapshot: Optional['_DocumentedSnapshot'], owner: type) -> object:
        initializer = self._initializer
        inherited = initializer is None
        if inherited:
            declaring_type = cast(type, snapshot) if issubclass(type(snapshot), _TYPE) else owner
            initializer = _class_member(_parents_after(declaring_type, '__init__', self), '__init__')
        bound = _bind_snapshot_attribute(initializer, snapshot, owner)
        if snapshot is None and issubclass(owner, BenchmarkResult) and _is_python_function(bound):
            # Parent.__init__(self, ...) must use the same adapter as super().
            bind = self.__get__

            @wraps(cast('_SnapshotInvocation', bound))
            def unbound(self: '_DocumentedSnapshot', *args: object, **kwargs: object) -> object:
                invoke = cast('_SnapshotInvocation', bind(self, type(self)))
                return invoke(*args, **kwargs)

            # getfullargspec does not follow __wrapped__, even for a
            # generated initializer that accepted positional client fields.
            if type(bound) is _DeferredInitializer:  # pragma: no cover (<py314)
                return _DeferredInitializer(bound.__wrapped__, cast('_SnapshotInvocation', unbound))
            unbound.__signature__ = signature(cast('_SnapshotInvocation', bound))  # type: ignore[attr-defined]
            return unbound
        if snapshot is None or _PENDING_REPLAYS.get(id(snapshot)) is not snapshot:
            # A user-defined __setstate__ may delegate to the generated
            # constructor after pickle has consumed the pending allocation.
            active = _active_archive_schema()
            if (active is None or active.snapshot is not snapshot or active.payload is _MISSING
                    or not isinstance(snapshot, BenchmarkResult)):
                return bound
        init = cast('_SnapshotInvocation', bound)

        def initialize(*args: object, **kwargs: object) -> object:
            _PENDING_REPLAYS.pop(id(snapshot), None)
            catalog = _uses_catalog_docs(owner)
            if catalog and inherited and not _needs_docs_adapter(initializer):
                return init(*args, **kwargs)
            # Field metadata also survives a reload that replaces the base type.
            record = cast('BenchmarkResult', snapshot)
            keys = _measurement_keys(record)
            policy = _restore_measurement_fields(record, kwargs, keys) if keys or 'measurement_seconds' in kwargs else ()
            docs = cast(Optional[Mapping[str, str]], kwargs.pop('docs', None)) if catalog else None
            # A generated constructor can call post-init before returning.
            # Limit its normalization to fields not already supplied by the client.
            if policy != keys:
                token = _INIT_FIELDS.set((ref(record), policy))
                try:
                    result = init(*args, **kwargs)
                finally:
                    _INIT_FIELDS.reset(token)
            else:
                result = init(*args, **kwargs)
            if result is None and policy and not _has_normalized_post_init(owner, initializer):
                _finish_measurement_fields(record, policy)
            if (result is None and catalog
                    and (docs is not None or _class_member(_class_mro(type(snapshot)), '__init__') is self)):
                _set_serialized_docs(snapshot, docs)
            return result

        return initialize


class _ArchiveMethodCache(Dict[Optional[Tuple[int, int]], '_ArchiveMethod']):
    def __init__(self, owner: Optional['_SnapshotInvocation'] = None) -> None:
        super().__init__()
        self.owner = None if owner is None else ref(owner)

    def __reduce__(self) -> Tuple[type, Tuple[()]]:
        return _ArchiveMethodCache, ()


class _ArchiveMethod:
    """Keep the reader's inspectable shape and annotations on the bound method."""

    def __init__(
        self, original: '_SnapshotInvocation', delegate: Optional[Tuple[object, '_DocumentedSnapshot']] = None,
    ) -> None:
        self.__wrapped__ = original
        self._delegate = None if delegate is None else (id(delegate[0]), ref(delegate[1]))
        self._delegate_receiver: Optional[ReferenceType[object]] = None
        update_wrapper(self, original, assigned=('__doc__', '__module__'), updated=())

    @staticmethod
    def for_receiver(original: '_SnapshotInvocation', receiver: object, snapshot: '_DocumentedSnapshot') -> '_ArchiveMethod':
        delegate = None if receiver is snapshot else (receiver, snapshot)
        if type(original) is _FUNCTION:
            attributes = cast(Dict[str, object], vars(original))
        elif issubclass(type(original), _PARTIAL):
            attributes = cast(Dict[str, object], _PARTIAL_STORAGE.__get__(original))
        else:
            return _ArchiveMethod(original, delegate)
        # Keep WeakMethod working while the original callable and receiver are alive.
        slot = '_benchset_archive_methods'
        key = None if delegate is None else (id(receiver), id(snapshot))
        with _ARCHIVE_CACHE_LOCK:
            cache = attributes.get(slot)
            if type(cache) is not _ArchiveMethodCache or cache.owner is None or cache.owner() is not original:
                cache = _ArchiveMethodCache(original)
                attributes[slot] = cache
            existing = cache.get(key)
            if existing is not None:
                return existing
            adapter = _ArchiveMethod(original, delegate)
            if key is not None:
                def discard(_reference: object) -> None:
                    with _ARCHIVE_CACHE_LOCK:
                        if cache.get(key) is adapter:
                            cache.pop(key)

                try:
                    adapter._delegate_receiver = ref(receiver, discard)
                except TypeError:
                    return adapter
                adapter._delegate = id(receiver), ref(snapshot, discard)
            cache[key] = adapter
            return adapter

    def __getattr__(self, name: str) -> object:
        original = cast('_SnapshotInvocation', object.__getattribute__(self, '__wrapped__'))
        return cast(object, getattr(original, name))

    def __call__(self, receiver: object, /, *args: object, **kwargs: object) -> object:
        hook = cast('_SnapshotInvocation', MethodType(self.__wrapped__, receiver))
        if self._delegate is None:
            snapshot: Optional['_DocumentedSnapshot'] = cast('_DocumentedSnapshot', receiver)
        else:
            identity, snapshot_ref = self._delegate
            actual = self._delegate_receiver
            snapshot = snapshot_ref() if id(receiver) == identity and (actual is None or actual() is receiver) else None
        if snapshot is None:
            return hook(*args, **kwargs)
        storage = _snapshot_dict(snapshot)
        cached = storage.get('__setstate__')
        result = _restore_archive(snapshot, hook, *args, **kwargs)
        # Pickle restores bound methods by name. A loader updating its instance
        # dictionary can therefore replace this cache with the original method.
        replacement = storage.get('__setstate__')
        if _is_bound_to(cached, self, receiver) and type(replacement) is _METHOD:
            method = cast('_SnapshotMethod', replacement)
            if method.__func__ is self.__wrapped__:
                if method.__self__ is receiver:
                    storage['__setstate__'] = cached
                elif self._delegate is not None:
                    storage['__setstate__'] = _adapt_archive_method(method, snapshot)
        return result


def _is_bound_to(value: object, function: object, receiver: object) -> bool:
    if type(value) is not _METHOD:
        return False
    method = cast('_SnapshotMethod', value)
    return method.__func__ is function and method.__self__ is receiver


def _adapt_archive_method(method: '_SnapshotMethod', snapshot: '_DocumentedSnapshot') -> MethodType:
    original, receiver = method.__func__, method.__self__
    return MethodType(_ArchiveMethod.for_receiver(original, receiver, snapshot), receiver)


def _deferred_signature(target: object, *, as_strings: bool = False) -> Signature:  # pragma: no cover (<py314)
    """Allow unresolved types or request only names without evaluating annotations."""
    from annotationlib import (  # type: ignore[import-not-found]  # noqa: PLC0415
        Format,
    )

    formats = cast('_AnnotationFormats', Format)
    inspect_signature = cast('_FormattedSignature', signature)
    return inspect_signature(target, annotation_format=formats.STRING if as_strings else formats.FORWARDREF)


def _archive_state_key(hook: '_SnapshotInvocation') -> str:
    if type(hook) is _METHOD:
        function = cast(object, unwrap(cast('_SnapshotMethod', hook).__func__))
        if type(function) is _FUNCTION:
            code = cast('_PythonFunction', function).__code__
            if code.co_posonlyargcount < 2 and code.co_argcount + code.co_kwonlyargcount > 1:
                return code.co_varnames[1]
            return ''
    with suppress(TypeError, ValueError):
        if sys.version_info >= (3, 14):  # pragma: no cover (<py314)
            return next(iter(_deferred_signature(hook, as_strings=True).parameters), '')
        return next(iter(signature(hook).parameters), '')  # pragma: no cover (>=py314)
    return ''


def _restore_archive(
    snapshot: '_DocumentedSnapshot', hook: '_SnapshotInvocation', /, *args: object, **kwargs: object,
) -> object:
    _PENDING_REPLAYS.pop(id(snapshot), None)
    state_key = _archive_state_key(hook) if kwargs and not args else ''
    state = args[0] if args else kwargs.get(state_key)
    active = _active_archive_schema()
    wrapped = type(state) is _ConsumerArchiveState or type(state) is _CatalogArchiveState
    payload = cast(Union[_ConsumerArchiveState, _CatalogArchiveState], state).payload if wrapped else state
    tagged = type(payload) is _PolicyRecord
    if tagged:
        payload = cast(_PolicyRecord, payload).data
    if type(state) is _ConsumerArchiveState:
        legacy, position, named = state.docs_position is None, state.docs_position, None
        if state.named_path is not None:
            named = _archive_named_record(payload, state.named_path)
            if named is None:
                _, _, named = _live_archive_layout(payload, type(snapshot))
            legacy = named is None
    elif type(state) is _CatalogArchiveState:
        legacy, position, named = True, None, None
    elif (active is not None and active.snapshot is snapshot and not active.legacy
          and (active.named is None or active.payload is state or active.named is state)):
        legacy, position, named = False, active.docs_position, active.named
    elif not _has_archive_reader(type(snapshot), direct=True):
        # Late hooks on custom allocators exchange the public fields directly.
        # Tagged pickle records above still carry their own column layout.
        legacy, position, named = False, None, None
    else:
        legacy, position, named = _live_archive_layout(state, type(snapshot))
    with _archive_schema(snapshot, legacy=legacy, layout=(position, named), payload=payload) as scope:
        assert scope is not None  # The reader always supplies a snapshot.
        scope.has_policy = tagged or (active is not None and active.snapshot is snapshot and active.has_policy)
        if wrapped:
            if args:
                restored = hook(payload, *args[1:], **kwargs)
            else:
                restored = hook(**{**kwargs, state_key: payload})
            if type(state) is _CatalogArchiveState:
                _snapshot_dict(snapshot).setdefault('docs', state.docs)
        else:
            restored = hook(*args, **kwargs)
    _restore_legacy_measurement(snapshot, scope)
    return restored


def _restore_legacy_measurement(snapshot: '_DocumentedSnapshot', scope: _ArchiveSchema) -> None:
    if scope.pre_auto and isinstance(snapshot, BenchmarkResult):
        keys = _measurement_keys(snapshot)
        _restore_measurement_fields(snapshot, {name: None for name in keys}, keys)
        _finish_measurement_fields(snapshot)


def _restore_result_dict(snapshot: 'BenchmarkResult', state: object) -> None:
    """Apply default pickle state, restoring omitted fixed fields for vars()."""
    parts = _archive_state_parts(state)
    stored = _snapshot_dict(snapshot)
    if parts[0] is not None:
        stored.update(cast(Dict[str, object], parts[0]))
    if len(parts) == 2 and parts[1] is not None:
        for name, value in cast(Dict[str, object], parts[1]).items():
            setattr(snapshot, name, value)
    if 'measurement_seconds' in stored:
        for key in _measurement_keys(snapshot):
            stored.setdefault(key, stored['measurement_seconds'] if key == 'mode' else None)


class _ArchiveReader:
    def __init__(self, setter: object, prepare: Optional[Callable[[type], None]] = None, *, public_layout: bool = False) -> None:
        self._setter = setter
        self._prepare = prepare
        self.public_layout = public_layout
        if setter is not None:
            self.__wrapped__ = setter

    def __set_name__(self, owner: type, name: str) -> None:
        attributes = _class_namespace(owner)
        if (self._setter is None and self._prepare is not None and _DATACLASS_SETSTATE is not _MISSING
                and '__slots__' in attributes and '__dataclass_fields__' in attributes):  # pragma: no cover (<py310)
            # A slotted dataclass normally installs a stock reader over an inherited hook.
            _CLASS_SETATTR(owner, name, _DATACLASS_SETSTATE)

    def resolve(self, owner: type) -> object:
        setter = self._setter
        if setter is None:
            setter = _class_member(_parents_after(owner, '__setstate__', self), '__setstate__')
        return cast(_ArchiveReader, setter).resolve(owner) if issubclass(type(setter), _ArchiveReader) else setter

    def __get__(self, snapshot: Optional['_DocumentedSnapshot'], owner: type) -> object:
        if snapshot is not None:
            _PENDING_REPLAYS.pop(id(snapshot), None)
            if self._prepare is not None:
                self._prepare(owner)
        return self._read(self.resolve(owner), snapshot, owner)

    def _read(self, setter: object, snapshot: Optional['_DocumentedSnapshot'], owner: type) -> object:
        if setter is _MISSING:
            if isinstance(snapshot, BenchmarkResult) and not _snapshot_dict(snapshot):
                return partial(_restore_result_dict, snapshot)
            raise AttributeError('__setstate__')
        bound = _bind_snapshot_attribute(setter, snapshot, owner)
        if (snapshot is None or not callable(bound) or not _has_archive_reader(owner)
                or not (_uses_catalog_docs(owner) or issubclass(owner, BenchmarkResult))):
            return bound
        if type(bound) is _METHOD:
            reader: object = _adapt_archive_method(cast('_SnapshotMethod', bound), snapshot)
        else:
            hook = cast('_SnapshotInvocation', bound)
            dispatch: '_SnapshotInvocation' = partial(_restore_archive, snapshot, hook)
            if issubclass(type(setter), _DISPATCH_METHOD):
                attributes = cast(Dict[str, object], dispatch.__dict__)
                attributes['register'] = cast(object, getattr(setter, 'register', _MISSING))
            reader = wraps(hook)(dispatch) if type(bound) is _FUNCTION else dispatch
        storage = _snapshot_dict(snapshot)
        if storage.get('__setstate__') is bound:
            # Descriptors such as cached_property must return the same adapted reader on later lookups.
            storage['__setstate__'] = reader
        return reader


class _ArchiveDataReader(_ArchiveReader):
    def _read(self, setter: object, snapshot: Optional['_DocumentedSnapshot'], owner: type) -> object:
        # An inherited reader can change, including to a non-data descriptor.
        if snapshot is not None and not (_is_data_descriptor(setter) and hasattr(type(setter), '__get__')):
            value = _snapshot_dict(snapshot).get('__setstate__', _MISSING)
            if value is not _MISSING:
                return value
        return super()._read(setter, snapshot, owner)

    def __set__(self, snapshot: '_DocumentedSnapshot', value: object) -> None:
        _update_snapshot_attribute(snapshot, '__setstate__', self.resolve(type(snapshot)), '__set__', value)

    def __delete__(self, snapshot: '_DocumentedSnapshot') -> None:
        _update_snapshot_attribute(snapshot, '__setstate__', self.resolve(type(snapshot)), '__delete__')


class _InheritedConsumerDocs:
    def __init__(
        self, catalog: object, inherited: Optional[Tuple[type, 'Field[object]']] = None, local: object = _MISSING,
    ) -> None:
        self._catalog = catalog
        self.inherited = inherited
        self._local = local

    def _member(self, owner: type) -> object:
        if self._local is not _MISSING:
            return self._local
        hierarchy = dropwhile(lambda base: _class_namespace(base).get('docs') is not self, _class_mro(owner))
        next(hierarchy, None)
        for base in hierarchy:
            value = _class_namespace(base).get('docs', _MISSING)
            if type(value) is type(self):
                value = cast(_InheritedConsumerDocs, value)._local
            if value is not _MISSING and value is not self._catalog:
                return value
        return _MISSING

    def __get__(self, snapshot: Optional['_DocumentedSnapshot'], owner: type) -> object:
        if snapshot is None and self.inherited is not None:
            # A dataclass decorator must see the existing field's initialization options.
            code = _archive_frame_code(_archive_frame(1))
            if code is _DATACLASS_GET_FIELD_CODE and code is not None:
                inherited = copy(self.inherited[1])
                kind = cast(object, getattr(inherited, '_field_type', None))
                if kind is _DATACLASS_CLASSVAR or kind is _DATACLASS_INITVAR:
                    inherited.__class__ = _InheritedPseudoField
                return inherited
        member = self._member(owner)
        if snapshot is not None and not _is_data_descriptor(member):
            attributes = _snapshot_dict(snapshot)
            if 'docs' in attributes:
                return attributes['docs']
        if member is _MISSING:
            raise AttributeError('docs')
        return _bind_snapshot_attribute(member, snapshot, owner)

    def __set__(self, snapshot: '_DocumentedSnapshot', value: object) -> None:
        _update_snapshot_attribute(snapshot, 'docs', self._member(type(snapshot)), '__set__', value)

    def __delete__(self, snapshot: '_DocumentedSnapshot') -> None:
        _update_snapshot_attribute(snapshot, 'docs', self._member(type(snapshot)), '__delete__')


def _policy_overrides(cls: type) -> Dict[str, object]:
    """Find client fields on either side of the result base, including hand-written slots."""
    overrides: Dict[str, object] = {}
    result_base = _result_base(cls)
    for base in _class_mro(cls):
        if base is result_base:
            continue
        namespace = _class_namespace(base)
        schema = _declared_schema(base) or {}
        for key in _MEASUREMENT_FIELDS:
            if base is not cls and key in schema and _is_policy_field(schema[key]):
                continue  # A generated slot may simply carry the inherited policy.
            if key in namespace or (base is not cls and key in schema) or _declares_annotation(base, key):
                overrides.setdefault(key, namespace.get(key, _MISSING))
    return overrides


def _has_normalized_post_init(owner: type, initializer: object) -> bool:
    # A generated initializer calls post-init after setting all fields. Never
    # overwrite client changes made after the hook observed normalized data.
    generated = _generated_initializer(initializer)
    return (generated is not None and '__post_init__' in generated.__code__.co_names
            and cast(object, getattr(_class_member(_class_mro(owner), '__post_init__'), '_benchset_normalized', False)) is True)


def _client_schema(original: Signature) -> Dict[str, 'Union[Field[object], _ClientArgument]']:
    parameters = original.parameters
    schema: Dict[str, Union[Field[object], _ClientArgument]] = {}
    for name in _MEASUREMENT_FIELDS:
        parameter = parameters.get(name)
        if parameter is None:
            schema[name] = _result_fields[name]
        else:
            default = cast(object, parameter.default)
            annotation = cast(object, parameter.annotation)
            schema[name] = _ClientArgument(name, type(default) if annotation is parameter.empty else annotation, default)
    return schema


def _preserve_client_arguments(cls: type) -> None:
    """Filter a fixed export before a handwritten constructor binds client keywords."""
    initializer = _class_namespace(cls).get('__init__')
    if type(initializer) is not _FUNCTION:
        return
    code = cast('_PythonFunction', initializer).__code__
    names = code.co_varnames[max(1, code.co_posonlyargcount):code.co_argcount + code.co_kwonlyargcount]
    if not any(key in names for key in _MEASUREMENT_FIELDS):
        return
    init = cast('_SnapshotInvocation', initializer)
    # During __init_subclass__ the name used in a self-reference is not bound yet.
    deferred = sys.version_info >= (3, 14) and cast(object, getattr(init, '__annotate__', None)) is not None
    original = None if deferred else signature(init)
    schema = None if original is None else _client_schema(original)

    @wraps(init, assigned=_HOOK_ATTRIBUTES)
    def initialize(*args: object, **kwargs: object) -> object:
        nonlocal schema
        if 'measurement_seconds' in kwargs:
            if schema is None:  # pragma: no cover (<py314)
                schema = _client_schema(_deferred_signature(init))
            _adapt_result_row(schema, kwargs)
        return init(*args, **kwargs)

    if original is None:  # pragma: no cover (<py314)
        _CLASS_SETATTR(cls, '__init__', _DeferredInitializer(init, initialize))
    else:
        initialize.__signature__ = original  # type: ignore[attr-defined]
        _CLASS_SETATTR(cls, '__init__', initialize)


def _preserve_client_fields(cls: type) -> None:
    """Keep client-owned attributes out of generated and inherited initializers."""
    inherited = _class_member(_class_mro(cls), '__dataclass_fields__')
    result_base = _result_base(cls)
    if inherited is _MISSING or result_base is None:
        return
    _preserve_client_arguments(cls)
    post_init = _class_member(_class_mro(cls), '__post_init__')
    if type(post_init) is _FUNCTION and not cast(object, getattr(post_init, '_benchset_normalized', False)):
        validate = cast('_SnapshotInvocation', post_init)

        @wraps(validate, assigned=_HOOK_ATTRIBUTES)
        def normalized(self: 'BenchmarkResult', *args: object, **kwargs: object) -> object:
            active = _INIT_FIELDS.get()
            keys = active[1] if active is not None and active[0]() is self else _measurement_keys(self)
            # Only the outermost hook owns normalization. A call to
            # super().__post_init__ must retain values already computed.
            if 'mode' not in keys or _class_member(_class_mro(type(self)), '__post_init__') is not normalized:
                return validate(self, *args, **kwargs)
            _finish_measurement_fields(self, keys)
            previous = self.mode
            outcome = validate(self, *args, **kwargs)
            # Only a newly computed duration needs syncing. Other fields
            # assigned by the client hook belong to that client.
            if self.mode is previous and not _is_auto(previous):
                object.__setattr__(self, 'mode', cast(object, getattr(self, 'measurement_seconds', None)))
            return outcome

        normalized._benchset_normalized = True  # type: ignore[attr-defined]
        _CLASS_SETATTR(cls, '__post_init__', normalized)
    overrides = _policy_overrides(cls)
    if not overrides:
        return
    for key, member in overrides.items():
        # Re-expose a mixin descriptor shadowed by a new base class default.
        if member is not _MISSING and _class_member(_class_mro(cls), key) is _class_namespace(result_base)[key]:
            _CLASS_SETATTR(cls, key, member)
    for base in _class_mro(cls)[1:]:
        schema = _class_namespace(base).get('__dataclass_fields__')
        if type(schema) is dict and issubclass(base, result_base):
            _CLASS_SETATTR(base, '__dataclass_fields__', _ArchiveFields(schema))
    schema = cast(Mapping[str, 'Field[object]'], inherited)
    # Decorators such as Pydantic check the class namespace to distinguish
    # declared dataclasses from plain descendants. Defer installing the
    # filtered map until we know that no decorator supplied its own.
    _CLASS_SETATTR(cls, '_benchset_inherited_fields', {
        name: member for name, member in schema.items() if name not in overrides or not _is_policy_field(member)
    })


def _prepare_result_repr(owner: type, schema: Mapping[str, 'Field[object]']) -> None:
    """Keep inherited repr from reading a client property or an uninitialized slot."""
    if '__repr__' in _class_namespace(owner):
        return
    hidden = {name for name in _MEASUREMENT_FIELDS if name not in schema or not _is_policy_field(schema[name])}
    if not hidden:
        return
    parent = next(base for base in _class_mro(owner)[1:] if '__repr__' in _class_namespace(base))
    method = _class_namespace(parent)['__repr__']
    for function in _wrapped_functions(method):
        code = function.__code__
        if code.co_filename == '<string>' and not hidden.isdisjoint(code.co_names):
            # Reuse the standard recursion guard and the parent's repr flags.
            members = cast(Tuple['Field[object]', ...], fields(parent))
            columns = [(f.name, object) for f in members if f.repr and not _is_policy_field(f)]
            adapter = dataclasses.make_dataclass('_Display', columns, init=False, eq=False)
            _CLASS_SETATTR(owner, '__repr__', _class_namespace(adapter)['__repr__'])
            break


class _DocumentedSnapshot:
    __slots__ = ()
    benchmark: str

    if TYPE_CHECKING:  # pragma: no cover
        @staticmethod
        def _restore_slotted_snapshot(snapshot: '_DocumentedSnapshot', state: object) -> None: ...
    else:
        docs = _SnapshotDocs()

        def __init_subclass__(cls, **kwargs: object) -> None:
            super().__init_subclass__(**kwargs)
            if '__dataclass_fields__' not in _class_namespace(cls):
                __class__._preserve_consumer_docs(cls)
                _preserve_client_fields(cls)
                allocator = _class_member(_class_mro(cls), '__new__')
                if (type(allocator) is staticmethod and type(allocator.__func__) is _FUNCTION
                        and issubclass(cls, BenchmarkResult)
                        and not getattr(allocator.__func__, '_benchset_allocator', False)):
                    # Custom allocators may go straight to object.__new__.
                    original = allocator.__func__

                    @wraps(original, assigned=_HOOK_ATTRIBUTES)
                    def allocate(model, *args, **kwargs):
                        snapshot = original(model, *args, **kwargs)
                        if id(snapshot) not in _PENDING_REPLAYS and issubclass(type(snapshot), model):
                            __class__._prepare_snapshot_type(model, public_layout=True)
                            __class__._prepare_instance(model, snapshot, args, kwargs)
                        return snapshot

                    allocate._benchset_allocator = True
                    type.__setattr__(cls, '__new__', staticmethod(allocate))
            __class__._prepare_snapshot_type(cls, creating_class=True)

        @classmethod
        def __get_pydantic_core_schema__(cls, source: object, handler: Callable[[object], object]) -> object:
            # TypeAdapter can read the schema before any snapshot has been allocated.
            __class__._prepare_snapshot_type(cls)
            inherited = getattr(super(), '__get_pydantic_core_schema__', None)
            schema = handler(source) if inherited is None else inherited(source, handler)
            if not issubclass(cls, BenchmarkResult):
                return schema
            # Keep client validators outside the decoder, including their refs.
            wrappers = []
            while type(schema) is dict and schema.get('type') in ('function-after', 'function-wrap'):
                wrappers.append(schema)
                schema = schema['schema']
            if type(schema) is dict and schema.get('type') == 'dataclass':
                if cls is not BenchmarkResult:
                    # Export measurement inputs even when a client replaced
                    # the field's value in its own constructor or post-init.
                    arguments = schema['schema']
                    while arguments.get('type') == 'function-before':
                        arguments = arguments['schema']
                    for member in arguments.get('fields', ()):
                        if _is_policy_field(cls.__dataclass_fields__[member['name']]):
                            field_schema = member['schema']
                            if member['name'] == 'mode' and schema.get('post_init'):
                                # Pydantic validates replace() before the hook
                                # can recompute the previous instance's label.
                                field_schema['schema'] = {'type': 'union', 'choices': [
                                    {'type': 'is-instance', 'cls': Enum}, {'type': 'str'}, field_schema['schema'],
                                ]}
                            field_schema.setdefault('serialization', {
                                'type': 'function-plain', 'is_field_serializer': True, 'info_arg': True,
                                'function': __class__._serialize_measurement,
                            })
                    if any(name not in cls.__dataclass_fields__ or not _is_policy_field(cls.__dataclass_fields__[name])
                           for name in _MEASUREMENT_FIELDS):
                        schema['schema'] = {
                            'type': 'function-before', 'schema': schema['schema'],
                            'function': {'type': 'no-info', 'function': cls._prepare_validation_row},
                        }
                if not schema.get('post_init'):
                    # Pydantic skips __init__. Shared references must also
                    # point to the validator when a model has several results.
                    inner = dict(schema)
                    schema = {'type': 'function-wrap', 'schema': inner, 'ref': inner.pop('ref', None),
                              'function': {'type': 'no-info', 'function': _normalize_measurement}}
            for wrapper in reversed(wrappers):
                schema = {**wrapper, 'schema': schema}
            return schema

        @classmethod
        def _prepare_validation_row(cls, value):
            # TypeAdapter supplies dictionaries. A validated constructor
            # wraps its arguments in pydantic_core.ArgsKwargs.
            if isinstance(value, dict):
                row = dict(value)
                _adapt_result_row(cls.__dataclass_fields__, row)
                return row
            if type(value).__name__ == 'ArgsKwargs' and type(value).__module__.startswith('pydantic_core') and value.kwargs:
                row = value.kwargs.copy()
                _adapt_result_row(cls.__dataclass_fields__, row)
                return type(value)(value.args, row)
            return value

        @staticmethod
        def _serialize_measurement(snapshot, value, info):
            if info.field_name == 'mode':
                return 'auto' if _has_auto_policy(snapshot) else snapshot.measurement_seconds
            if info.field_name == 'target_met':
                return value if type(value) is bool else None
            return value if type(value) in (float, int) else None

        @staticmethod
        def _allocate_snapshot(snapshot_type, /, *args: object, **kwargs: object) -> '_DocumentedSnapshot':
            # Normal construction and pickle NEWOBJ still reach a cooperative allocator.
            __class__._prepare_snapshot_type(snapshot_type)
            allocate = super().__new__
            snapshot = allocate(snapshot_type) if allocate is object.__new__ else allocate(snapshot_type, *args, **kwargs)
            __class__._prepare_instance(snapshot_type, snapshot, args, kwargs)
            return snapshot

        @staticmethod
        def _prepare_instance(snapshot_type, snapshot, args, kwargs):
            model = type(snapshot)
            # Both stock constructors handle docs directly, unless a caller replaced them.
            stock = snapshot_type is Progress or snapshot_type is BenchmarkResult
            if stock and model is snapshot_type and _has_docs_parameter(_class_namespace(model).get('__init__')):
                return
            # A consumer allocator can pass only the class to super().__new__.
            needs_replay = 'docs' in kwargs or (not stock and _allocator_replay_requested(snapshot_type))
            # A custom __init__ can forward to a generated parent via super().
            # Adapt that initializer directly so the wrapper retains its own arguments.
            generated = __class__._has_generated_initializer(
                model, no_arguments=not (args or kwargs or issubclass(model, BenchmarkResult)),
            )
            adapter = model
            if not generated and issubclass(model, BenchmarkResult) and model is not BenchmarkResult:
                for base in _class_mro(model)[1:]:
                    if issubclass(base, BenchmarkResult) and __class__._has_generated_initializer(base, no_arguments=False):
                        adapter = base
                        generated = True
                        break
            if (needs_replay or generated) and any(  # pragma: no branch
                base is snapshot_type for base in _class_mro(model)
            ):
                if __class__._prepare_replay_initializer(adapter):
                    # Pickle can allocate with the same keyword and apply state instead of initializing.
                    with _ARCHIVE_CACHE_LOCK:
                        if _class_member(_class_mro(model), '__setstate__') is _MISSING:
                            type.__setattr__(model, '__setstate__', _ArchiveReader(None))
                        _PENDING_REPLAYS[id(snapshot)] = snapshot

        # Inspect should describe the initializer rather than our internal allocation hook.
        __new__ = staticmethod(_allocate_snapshot.__func__.__call__)

        @staticmethod
        def _prepare_replay_initializer(snapshot_type: type) -> bool:
            catalog = _uses_catalog_docs(snapshot_type)
            if not catalog and not (issubclass(snapshot_type, BenchmarkResult)
                                    and __class__._has_generated_initializer(snapshot_type, no_arguments=False)):
                return False
            hierarchy = _class_mro(snapshot_type)
            local = _class_namespace(snapshot_type).get('__init__', _MISSING)
            initializer = _class_member(hierarchy[1:], '__init__') if local is _MISSING else local
            candidates = [(snapshot_type, local, initializer)]
            for owner in hierarchy[1:]:
                if issubclass(owner, __class__):
                    ancestor = _class_namespace(owner).get('__init__', _MISSING)
                    candidates.append((owner, ancestor, ancestor))
            for owner, local, initializer in candidates:
                if type(initializer) is _ReplayInitializer:
                    return True
                if not catalog or _needs_docs_adapter(initializer):
                    with _ARCHIVE_CACHE_LOCK:
                        current = _class_member(_class_mro(owner), '__init__')
                        if current is not initializer:
                            return type(current) is _ReplayInitializer
                        type.__setattr__(owner, '__init__', _ReplayInitializer(None if local is _MISSING else local))
                        return True
            return False

        @staticmethod
        def _has_generated_initializer(model: type, *, no_arguments: bool) -> bool:
            hierarchy = iter(_class_mro(model))
            initializer = _class_member(hierarchy, '__init__')
            if type(initializer) is _ReplayInitializer:
                initializer = initializer.for_inspection(model, hierarchy)
            generated = _generated_initializer(initializer)
            if generated is None:
                return False
            code = generated.__code__
            return not no_arguments or (code.co_argcount <= 1 + len(generated.__defaults__ or ())
                                        and code.co_kwonlyargcount <= len(generated.__kwdefaults__ or {}))

        @staticmethod
        def _allocate_archived_snapshot(snapshot_type: type, base: type, state: object) -> object:
            __class__._prepare_snapshot_type(snapshot_type)
            return _COPYREG_RECONSTRUCTOR(snapshot_type, base, state)

        @staticmethod
        def _compact_state(snapshot, reduction, omit):
            if omit and len(reduction) > 2 and type(reduction[2]) is dict:
                # An old reader can forward vars(self) to its constructor.
                # Recognize a shallow projection of the record by identity.
                # Do not discard renamed or transformed client values.
                state = reduction[2]
                stored = _snapshot_dict(snapshot)
                if state is stored or ('benchmark' in state and 'measurement_seconds' in state and all(
                    type(k) is str and stored.get(k, _MISSING) is v for k, v in state.items()
                )):
                    # A vars() writer already included post-init labels before auto.
                    saved = {k: v for k, v in state.items()
                             if k not in omit or v is not (state.get('measurement_seconds', _MISSING) if k == 'mode' else None)}
                    return (*reduction[:2], saved, *reduction[3:])
            return reduction

        def __reduce_ex__(self, protocol: int, /) -> object:  # noqa: PLR0911 - keep the stock reduction for each unsupported state
            if id(self) in _INFERRED_DOCS:
                _store_catalog_docs(self)
            reduce = super().__reduce_ex__
            if type(reduce) is not BuiltinMethodType:
                return reduce(protocol)
            model = type(self)
            __class__._prepare_snapshot_type(model)
            hierarchy = _class_mro(model)
            if not __class__._stock_reduction(hierarchy):
                return reduce(protocol)
            setter = _class_member(hierarchy, '__setstate__')
            reader = cast(_ArchiveReader, setter).resolve(model) if issubclass(type(setter), _ArchiveReader) else _MISSING
            policy, omit = _archive_policy(self, client_reader=type(reader) is _FUNCTION)
            managed = (setter is __class__._restore_slotted_snapshot or reader is not _MISSING
                       or (setter is not _MISSING and setter is _DATACLASS_SETSTATE))
            if not managed:
                return __class__._compact_state(self, reduce(protocol), omit)
            if not _uses_catalog_docs(model):
                if omit:
                    with _archive_schema(self, legacy=False) as schema:
                        schema.omit_policy = omit
                        return __class__._compact_state(self, reduce(protocol), omit)
                reduction = reduce(protocol)
                if policy and type(reader) is _FUNCTION and len(reduction) > 2 and reduction[2] is not None:
                    return (*reduction[:2], _ConsumerArchiveState(_PolicyRecord(reduction[2])), *reduction[3:])
                return reduction
            getters = tuple(attrs['__getstate__'] for attrs in map(_class_namespace, hierarchy) if '__getstate__' in attrs)
            if (getter := next(iter(getters), None)) is _OBJECT_GETSTATE:
                # Pickle can apply default state itself when a descriptor needs attributes from that state.
                return __class__._compact_state(self, reduce(protocol), omit)
            stock = getter is __class__._save_slotted_snapshot
            foreign = any(parent is _DATACLASS_GETSTATE for parent in getters[1:])
            _, names = _catalog_field_layout(model)
            if omit:
                names = tuple(name for name in names if name not in omit)
            with _archive_schema(self, legacy=stock, stock=stock, foreign_getter=foreign,
                                 layout=(len(names) - 1, None)) as schema:
                schema.omit_policy = omit
                reduction = __class__._compact_state(self, reduce(protocol), omit)
            if type(reduction) is not tuple or len(reduction) < 3 or reduction[2] is None:
                return reduction
            if protocol < 2 and reduction[0] is _COPYREG_RECONSTRUCTOR:
                reduction = (__class__._allocate_archived_snapshot, *reduction[1:])
            payload = reduction[2]
            if type(payload) is _CatalogArchiveState:  # pragma: no cover (<py310)
                return reduction
            if reader is not _MISSING and _can_apply_archive_state(payload):
                lookup = _class_member(hierarchy, '__getattribute__')
                if type(reader) is not _FUNCTION or lookup is not object.__getattribute__:
                    # A reader that needs saved attributes can be absent during pickle or copy.
                    return reduction
            contents = _archive_contents(payload)
            source = model if schema.source is None else schema.source
            source_names = names if source is model else _catalog_field_layout(source)[1]
            position = len(source_names) - 1
            if (schema.source is not None and schema.read_docs and (type(payload) is tuple or type(payload) is list)
                    and 0 < len(payload) < len(source_names)
                    and _snapshot_owns_docs(self, payload[-1], astuple=schema.astuple)):
                # Keep the projected data columns for the consumer's reader and restore docs separately.
                data = _PolicyRecord(payload[:-1]) if policy else payload[:-1]
                return (*reduction[:2], _CatalogArchiveState(data, payload[-1]), *reduction[3:])

            def doc_sources(value: object) -> Iterable['_DocumentedSnapshot']:
                if _snapshot_owns_docs(self, value, astuple=schema.astuple or schema.read_docs):
                    yield self

            recorded, named_path = _archive_layout(contents, names, position, doc_sources, snapshot=self)
            if not recorded and not (policy and type(reader) is _FUNCTION):
                return reduction
            data = _PolicyRecord(payload) if policy else payload
            state = _ConsumerArchiveState(data, position if recorded and named_path is None else None, named_path)
            return (*reduction[:2], state, *reduction[3:])

        @staticmethod
        def _stock_reduction(hierarchy: Tuple[type, ...]) -> bool:
            return (_class_member(hierarchy, '__reduce__') is object.__reduce__
                    and _class_member(hierarchy, '__reduce_ex__') is __class__.__reduce_ex__)

        @staticmethod
        def _preserve_consumer_docs(snapshot_type: type) -> None:
            hierarchy = _class_mro(snapshot_type)
            schemas = tuple((base, schema) for base in hierarchy[1:] if (schema := _declared_schema(base)) is not None)
            catalog = next(((base, schema) for base, schema in schemas if 'docs' in schema), None)
            if catalog is None:
                return
            catalog_member = catalog[1]['docs']
            if catalog_member is not _CONSUMER_DOCS_MEMBER and not _is_catalog_docs(catalog_member):
                return
            catalog_docs = _class_namespace(__class__)['docs']
            local = _class_namespace(snapshot_type).get('docs', _MISSING)
            inherited: Optional[Tuple[type, 'Field[object]']] = None
            for origin, schema in schemas:
                member = schema.get('docs')
                if member is None or member is _CONSUMER_DOCS_MEMBER or _is_catalog_docs(member):
                    continue
                if inherited is None or inherited[1] is member:
                    inherited = (origin, member)
            if (inherited is not None and not _declares_annotation(snapshot_type)
                    and not issubclass(type(local), Field)):
                projection = _InheritedConsumerDocs(catalog_docs, inherited, local)
                type.__setattr__(snapshot_type, 'docs', projection)
                __class__._prepare_consumer_annotations(snapshot_type, catalog, projection)
                _preserve_consumer_docs_schema(snapshot_type, schemas[0][1])
                return

            if catalog_member is _CONSUMER_DOCS_MEMBER:
                return
            catalog_precedes = False
            for owner in hierarchy:
                override = _class_namespace(owner).get('docs', _MISSING)
                if override is catalog_docs:
                    catalog_precedes = True
                    continue
                if override is _MISSING:
                    if _declares_catalog_docs(owner) is not False:
                        continue
                elif issubclass(type(override), Field):
                    break
                else:
                    __class__._prepare_consumer_annotations(snapshot_type, catalog)
                if catalog_precedes or (owner is snapshot_type and override is _MISSING):
                    type.__setattr__(snapshot_type, 'docs', _InheritedConsumerDocs(catalog_docs))
                _preserve_consumer_docs_schema(snapshot_type, schemas[0][1])
                break

        @staticmethod
        def _prepare_consumer_annotations(
            snapshot_type: type, catalog: Tuple[type, Mapping[str, 'Field[object]']],
            projection: Optional[_InheritedConsumerDocs] = None,
        ) -> None:
            refresh = _CLASS_ANNOTATE is not None and _CLASS_ANNOTATE.__get__(snapshot_type) is None
            __class__._mark_consumer_docs(snapshot_type, projection)
            if refresh:  # pragma: no cover (<py314)
                # make_dataclass can assign a new annotation provider after __init_subclass__.
                base, original = catalog
                if type(_class_namespace(base).get('__dataclass_fields__')) is not _ArchiveFields:
                    type.__setattr__(base, '__dataclass_fields__', _ArchiveFields(original))
                pending = _CONSUMER_ANNOTATIONS.get()
                prepared = _CLASS_ANNOTATE.__get__(snapshot_type)
                provider = None if prepared is None else ref(prepared)
                consumer = None if projection is None else ref(projection)

                def update(model: type) -> None:
                    if provider is None or provider() is not _CLASS_ANNOTATE.__get__(model):
                        __class__._mark_consumer_docs(model, None if consumer is None else consumer())

                _CONSUMER_ANNOTATIONS.set((*pending, (ref(snapshot_type), update)))

        @staticmethod
        def _mark_consumer_docs(snapshot_type: type, projection: Optional[_InheritedConsumerDocs]) -> None:
            # An inherited field keeps its type. A standalone attribute stays out of dataclass records.
            inherited = None if projection is None else projection.inherited
            docs_type = ClassVar[Dict[str, str]] if inherited is None else _inherited_docs_annotation(*inherited)
            original = _raw_annotations(_class_namespace(snapshot_type))
            annotate = _CLASS_ANNOTATE.__get__(snapshot_type) if (
                original is None and _CLASS_ANNOTATE is not None
            ) else None
            if annotate is None and (inherited is None or _CLASS_ANNOTATE is None):
                annotations = dict(original or {})
                annotations.setdefault('docs', docs_type)
                type.__setattr__(snapshot_type, '__annotations__', annotations)
            else:  # pragma: no cover (<py314)
                from annotationlib import (  # noqa: PLC0415
                    Format,
                    call_annotate_function,
                    type_repr,
                )

                def annotate_with_docs(annotation_format: int) -> Dict[str, object]:
                    if inherited is not None and annotation_format == Format.VALUE and _dataclass_is_processing(snapshot_type):
                        raise NotImplementedError(annotation_format)
                    current = (dict(original or {}) if annotate is None
                               else call_annotate_function(annotate, annotation_format, owner=snapshot_type))
                    if projection is not None and 'docs' in current and annotation_format != Format.STRING:
                        projection.inherited = None
                    docs = docs_type
                    if inherited is not None and annotation_format == Format.VALUE and 'docs' not in current:
                        docs = _inherited_docs_annotation(*inherited, resolve=True)
                    elif annotation_format == Format.STRING:
                        docs = 'ClassVar[Dict[str, str]]' if inherited is None else type_repr(inherited[1].type)
                    return {'docs': docs, **current}

                type.__setattr__(snapshot_type, '__annotate__', annotate_with_docs)

        @staticmethod
        def _save_slotted_snapshot(snapshot: '_DocumentedSnapshot') -> object:  # pragma: no cover (<py310)
            active = _active_archive_schema()
            with _archive_schema(snapshot):
                values = {f.name: getattr(snapshot, f.name) for f in fields(snapshot) if not _is_catalog_docs(f)}
            if active is not None and active.snapshot is snapshot and active.stock and __class__._owns_docs(snapshot):
                # A consumer can return the same list from a wrapping getter and still exclude docs.
                hierarchy = _class_mro(type(snapshot))
                if _class_member(hierarchy, '__getstate__') is __class__._save_slotted_snapshot:
                    access = _class_member(hierarchy, '__getattribute__')
                    if (access is object.__getattribute__
                            or _called_by_stock_reducer(__class__.__reduce_ex__.__code__)):
                        for key in active.omit_policy:
                            del values[key]
                        return _CatalogArchiveState(list(values.values()), snapshot.docs)
            return list(values.values())

        @staticmethod
        def _restore_slotted_snapshot(  # pragma: no cover (<py310)
            snapshot: '_DocumentedSnapshot', state: object,
        ) -> None:
            _PENDING_REPLAYS.pop(id(snapshot), None)
            stock = type(state) is _CatalogArchiveState
            custom = type(state) is _ConsumerArchiveState
            active = _active_archive_schema()
            legacy = not custom and (active is None or active.snapshot is not snapshot or active.legacy)
            payload = state.payload if stock or custom else state
            position = state.docs_position if custom else (
                active.docs_position if active is not None and active.snapshot is snapshot else None
            )
            # Let the same reader as for client hooks remove omitted columns
            # before positioning docs. Its index refers to the saved row.
            with _archive_schema(snapshot, legacy=legacy, layout=(position, None), payload=payload) as scope:
                scope.has_policy = type(payload) is _PolicyRecord
                if scope.has_policy:
                    payload = payload.data
                for member, value in zip(fields(snapshot), payload):
                    object.__setattr__(snapshot, member.name, value)
            _restore_legacy_measurement(snapshot, scope)
            if stock and __class__._owns_docs(snapshot):
                object.__setattr__(snapshot, 'docs', state.docs)

        @staticmethod
        def _owns_docs(snapshot: '_DocumentedSnapshot') -> bool:  # pragma: no cover (<py310)
            return _owns_catalog_docs(type(snapshot), _class_namespace(__class__)['docs'])

        @staticmethod
        def _prepare_fields(hierarchy, namespaces, schemas, creating_class, catalog_docs):
            catalog_classes = []
            for owner, attributes, schema in zip(hierarchy, namespaces, schemas):
                if schema is None:
                    continue
                member = schema.get('docs')
                catalog = member is not None and _is_catalog_docs(member)
                is_result = issubclass(owner, BenchmarkResult)
                if not catalog and not is_result:
                    continue
                # Preserve client slot order. Adapt only the legacy field layout.
                if (is_result and type(attributes.get('__dataclass_fields__')) is dict
                        and (not creating_class or (not catalog and '__slots__' in attributes))):
                    type.__setattr__(owner, '__dataclass_fields__', _ArchiveFields(schema))
                if not catalog:
                    _prepare_frozen_fields(owner, attributes, catalog_docs)
                    # A client can own docs and still use fields() to replay a
                    # pre-auto record. Its field order stays entirely its own.
                    setter = attributes.get('__setstate__')
                    if type(setter) is _FUNCTION and setter is not _DATACLASS_SETSTATE:
                        type.__setattr__(owner, '__setstate__', _ArchiveReader(setter, __class__._prepare_snapshot_type))
                    continue
                if attributes.get('__setstate__') is _DATACLASS_SETSTATE:  # pragma: no cover (<py310)
                    type.__setattr__(owner, '__setstate__', __class__._restore_slotted_snapshot)
                if attributes.get('__getstate__') is _DATACLASS_GETSTATE:  # pragma: no cover (<py310)
                    type.__setattr__(owner, '__getstate__', __class__._save_slotted_snapshot)
                catalog_classes.append((owner, attributes, schema))
                _prepare_frozen_fields(owner, attributes, catalog_docs)
                docs = attributes.get('docs')
                # Python 3.10+ rebuilds the class when dataclass(slots=True) is set.
                if (creating_class and owner is hierarchy[0] and '__slots__' in attributes  # pragma: no cover (<py310)
                        and next(reversed(schema)) != 'docs'):
                    ordered = dict(schema)
                    ordered['docs'] = ordered.pop('docs')
                    type.__setattr__(owner, '__dataclass_fields__', ordered)
                if type(docs) is MemberDescriptorType:  # pragma: no cover (<py310)
                    type.__setattr__(owner, 'docs', catalog_docs)

            return catalog_classes

        @staticmethod
        def _prepare_snapshot_type(snapshot_type: type, *, creating_class: bool = False, public_layout: bool = False) -> None:
            if not creating_class and (snapshot_type is Progress or snapshot_type is BenchmarkResult):
                return
            if not creating_class and (inherited := _inherited_fields(snapshot_type)) is not None:
                type.__setattr__(snapshot_type, '__dataclass_fields__', inherited)
            hierarchy = _class_mro(snapshot_type)
            namespaces = tuple(map(_class_namespace, hierarchy))
            schemas = tuple(map(_declared_schema, hierarchy))
            catalog_docs = _class_namespace(__class__)['docs']
            catalog_classes = __class__._prepare_fields(hierarchy, namespaces, schemas, creating_class, catalog_docs)
            effective_schema = next((schema for schema in schemas if schema is not None), {})
            if not creating_class and issubclass(snapshot_type, BenchmarkResult):
                _prepare_result_repr(snapshot_type, effective_schema)
            if creating_class:
                # The decorator will merge inherited fields into the new class's own schema.
                if not catalog_classes:
                    return
            elif (catalog_member := effective_schema.get('docs')) is None or not _is_catalog_docs(catalog_member):
                return
            if not _owns_catalog_docs(snapshot_type, catalog_docs):
                if not creating_class:
                    _preserve_consumer_docs_schema(snapshot_type, effective_schema)
                return
            getter = next((attrs['__getstate__'] for attrs in namespaces if '__getstate__' in attrs), None)
            setters = tuple((owner, attrs['__setstate__']) for owner, attrs in zip(hierarchy, namespaces)
                            if '__setstate__' in attrs)
            provider, setter = next(iter(setters), (snapshot_type, None))
            # A mixin behind the default result descriptor still provides the
            # actual reader. Install its adapter only for managed reductions.
            if provider is BenchmarkResult and len(setters) > 1:
                provider = setters[1][0]
            stock_getter = getter is __class__._save_slotted_snapshot or getter is _DATACLASS_GETSTATE
            if setter is None or not (stock_getter or __class__._stock_reduction(hierarchy)  # pragma: no branch
                                      or setter is __class__._restore_slotted_snapshot
                                      or any(parent is _DATACLASS_SETSTATE for _, parent in setters)):
                return
            with _ARCHIVE_CACHE_LOCK:
                if _class_member(_class_mro(snapshot_type), '__setstate__') is setter:
                    for owner, attributes in zip(hierarchy, namespaces):
                        member = attributes.get('__setstate__')
                        if member is None or member is __class__._restore_slotted_snapshot or issubclass(type(member), _ArchiveReader):
                            continue
                        # Snapshot classes keep cooperative super() dispatch. Foreign mixins can serve other classes.
                        owned = issubclass(owner, __class__)
                        if owned or owner is provider:
                            target, local = (owner, member) if owned else (snapshot_type, None)
                            wrapper = _ArchiveDataReader if _is_data_descriptor(member) else _ArchiveReader
                            prepare = __class__._prepare_snapshot_type if creating_class else None
                            type.__setattr__(target, '__setstate__', wrapper(local, prepare, public_layout=public_layout))
                if not creating_class:
                    for owner, attributes, schema in catalog_classes:
                        if type(attributes.get('__dataclass_fields__')) is not _ArchiveFields:
                            type.__setattr__(owner, '__dataclass_fields__', _ArchiveFields(schema))


_Snapshot = TypeVar('_Snapshot', bound=_DocumentedSnapshot)


def _with_docs(snapshot: _Snapshot, *, known_workload: bool = True) -> _Snapshot:
    if known_workload:
        _store_catalog_docs(snapshot)
    else:
        empty_docs: Dict[str, str] = {}
        object.__setattr__(snapshot, 'docs', empty_docs)
    return snapshot


@dataclass(frozen=True)
class Progress(_DocumentedSnapshot):
    benchmark: str
    phase: str
    workers: int
    fraction: float
    phase_elapsed_seconds: float
    phase_duration_seconds: float
    iterations: int
    docs: _CatalogDocsValue = field(init=False, repr=False, compare=False, metadata=_DOCS_FIELD_METADATA,
                                    default=_DEFAULT_CATALOG_DOCS)

    if TYPE_CHECKING:  # pragma: no cover
        def __init__(  # noqa: PLR0913
            self, benchmark: str, phase: str, workers: int, fraction: float,
            phase_elapsed_seconds: float, phase_duration_seconds: float, iterations: int,
            *, docs: Optional[Mapping[str, str]] = None,
        ) -> None: ...


@dataclass(frozen=True)
class Sample:
    elapsed_seconds: float
    duration_seconds: float
    iterations: int
    iterations_per_second: float


@dataclass(frozen=True)
class BenchmarkResult(_DocumentedSnapshot):
    """Measurement with an optional double-precision Pi multiplier.

    pi_equivalent divides throughput by reference throughput, or reference
    latency by measured latency. Completed results retain it even when unstable.
    The base initializer supplies omitted units and calibration for registered
    memory benchmarks.
    Dataclass subclasses with their own generated initializer use their
    declared field defaults. Pass unit and reference_run explicitly when
    constructing a memory result with such an initializer.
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
    # The adapter accepts these fields as keywords. Python 3.10 introduced
    # kw_only for describing them on generated subclass constructors.
    if TYPE_CHECKING and sys.version_info >= (3, 10):  # pragma: no cover
        mode: _StoredMode = field(default=DEFAULT_MEASUREMENT_SECONDS, kw_only=True)
        max_deviation_percent: Optional[float] = field(default=None, kw_only=True)
        confidence_percent: Optional[float] = field(default=None, kw_only=True)
        target_met: Optional[bool] = field(default=None, kw_only=True)
    else:
        mode: _StoredMode = field(default=DEFAULT_MEASUREMENT_SECONDS, init=False, metadata=_POLICY_METADATA)
        max_deviation_percent: Optional[float] = field(default=None, init=False, metadata=_POLICY_METADATA)
        confidence_percent: Optional[float] = field(default=None, init=False, metadata=_POLICY_METADATA)
        target_met: Optional[bool] = field(default=None, init=False, metadata=_POLICY_METADATA)
    docs: _CatalogDocsValue = field(init=False, repr=False, compare=False, metadata=_DOCS_FIELD_METADATA,
                                    default=_DEFAULT_CATALOG_DOCS)

    if TYPE_CHECKING:  # pragma: no cover
        def __init__(  # noqa: PLR0913
            self, benchmark: str, version: str = __version__, status: str = 'failed', reason: Optional[str] = None,
            score: Optional[float] = None, unit: str = _CPU_UNIT, workers: int = 0,
            warmup_seconds: float = DEFAULT_WARMUP_SECONDS, measurement_seconds: float = DEFAULT_MEASUREMENT_SECONDS,
            elapsed_seconds: float = 0.0, iterations: int = 0, checksum: int = 0, samples: Tuple[Sample, ...] = (),
            variation_percent: Optional[float] = None, unstable: bool = False, pi_equivalent: Optional[float] = None,
            reference_machine: ReferenceMachine = PI_REFERENCE_MACHINE, reference_run: ReferenceRun = PI_REFERENCE_RUN,
            *, mode: Optional[MeasurementMode] = None, max_deviation_percent: Optional[float] = None,
            confidence_percent: Optional[float] = None, target_met: Optional[bool] = None,
            docs: Optional[Mapping[str, str]] = None,
        ) -> None: ...

    def __eq__(self, other: object) -> bool:
        if type(self) is not type(other):
            return NotImplemented
        return _result_key(self) == _result_key(other)

    def __hash__(self) -> int:
        return hash(_result_key(self))

    @property
    def success(self) -> bool:
        return self.status == 'completed'


def _result_key(result: object) -> Tuple[object, ...]:
    # Legacy subclasses may use any policy name for mutable client data.
    # This also applies when a handwritten method calls super().__hash__().
    names = _RESULT_KEY if _is_result_base(type(result)) else _LEGACY_KEY
    return tuple(cast(object, getattr(result, name)) for name in names)


if TYPE_CHECKING:  # pragma: no cover
    class _ResultInitializer(Protocol):
        def __call__(
            self, result: BenchmarkResult, benchmark: str, /, *args: object, **kwargs: object,
        ) -> None: ...

    class _SnapshotInitializer(Protocol):
        def __call__(self, snapshot: _DocumentedSnapshot, /, *args: object, **kwargs: object) -> None: ...


_Initializer = TypeVar('_Initializer')


def _accept_serialized_docs(initializer: _Initializer) -> _Initializer:
    # Accept the serialized key without making replace() carry docs to a different benchmark.
    init = cast('_SnapshotInitializer', initializer)
    original = signature(init)
    @wraps(init, updated=())
    def initialize(
        self: _DocumentedSnapshot, *args: object, docs: Optional[Mapping[str, str]] = None, **kwargs: object,
    ) -> None:
        init(self, *args, **kwargs)
        if docs is not None or _class_member(_class_mro(type(self)), '__init__') is initialize:
            _set_serialized_docs(self, docs)

    docs_parameter = signature(initialize, follow_wrapped=False).parameters['docs']
    docs_type = Optional[Mapping[str, str]]
    annotations = cast(Dict[str, object], initialize.__annotations__).copy()
    parameters = list(original.parameters.values())
    if initializer is _init_result:
        # Advertise the keyword-only parameters handled by _init_result.
        for name in _MEASUREMENT_FIELDS:
            member = _result_fields[name]
            annotations[name] = cast(object, member.type)
            parameters.append(docs_parameter.replace(name=name, default=member.default, annotation=annotations[name]))
        # _init_result is the innermost constructor that
        # accepts the full public record. Stop inspect.unwrap at this layer.
        _init_result.__signature__ = original.replace(parameters=parameters)  # type: ignore[attr-defined]
        delattr(_init_result, '__wrapped__')
    annotations['docs'] = docs_type
    initialize.__annotations__ = annotations
    parameters.append(docs_parameter.replace(annotation=docs_type))
    initialize.__signature__ = original.replace(parameters=parameters)  # type: ignore[attr-defined]
    return cast(_Initializer, initialize)


_result_fields = cast(Mapping[str, 'Field[object]'], BenchmarkResult.__dataclass_fields__)
_initialize_result = cast('_ResultInitializer', BenchmarkResult.__init__)


@wraps(_initialize_result)
def _init_result(self: BenchmarkResult, benchmark: str, *args: object, **kwargs: object) -> None:
    unit, reference_run = _score_metadata(benchmark)
    if reference_run is PI_MEMORY_REFERENCE_RUN:
        if len(args) <= _unit_position:
            kwargs.setdefault('unit', unit)
        if len(args) <= _reference_run_position:
            kwargs.setdefault('reference_run', reference_run)
    keys = _restore_measurement_fields(self, kwargs, _measurement_keys(self))
    _initialize_result(self, benchmark, *args, **kwargs)
    _finish_measurement_fields(self, keys)


def _normalize_measurement(value: object, validate: Callable[[object], BenchmarkResult]) -> BenchmarkResult:
    result = validate(value)
    # Pydantic can return an existing frozen result, including a subclass
    # inside a suite. Only newly decoded records need defaults.
    if result is not value:
        _finish_measurement_fields(result)
    return result


def _finish_measurement_fields(result: BenchmarkResult, keys: Optional[Tuple[str, ...]] = None) -> None:
    if keys is None:
        keys = _measurement_keys(result)
    if 'mode' not in keys:
        return
    # A copy may carry a computed label together with the original targets.
    # An explicit numeric duration always switches back to fixed mode.
    label = type(result) is not BenchmarkResult and isinstance(result.mode, (str, Enum))
    if not _is_auto(result.mode) and not (label and _has_auto_policy(result)):
        object.__setattr__(result, 'mode', cast(object, getattr(result, 'measurement_seconds', None)))
        # replace() can switch an automatic snapshot to a numeric duration.
        for key in keys[1:]:
            if cast(object, getattr(result, key)) is not None:
                object.__setattr__(result, key, None)
    else:
        object.__setattr__(result, 'mode', 'auto')
        if 'max_deviation_percent' in keys and result.max_deviation_percent is None:
            object.__setattr__(result, 'max_deviation_percent', DEFAULT_MAX_DEVIATION_PERCENT)
        if 'confidence_percent' in keys and result.confidence_percent is None:
            object.__setattr__(result, 'confidence_percent', DEFAULT_CONFIDENCE_PERCENT)


class _MeasurementDefault:
    """Supply missing legacy values without giving a client declaration an inherited default."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __get__(self, snapshot: Optional[BenchmarkResult], owner: type) -> Optional[float]:
        if owner is not BenchmarkResult and _declares_annotation(owner, self.name):
            raise AttributeError(self.name)
        if self.name == 'mode':
            return DEFAULT_MEASUREMENT_SECONDS if snapshot is None else snapshot.measurement_seconds
        return None


BenchmarkResult.__init__ = _accept_serialized_docs(_init_result)  # type: ignore[method-assign]
Progress.__init__ = _accept_serialized_docs(Progress.__init__)  # type: ignore[method-assign]
_result_arguments = tuple(signature(_init_result).parameters)[2:]
_unit_position = _result_arguments.index('unit')
_reference_run_position = _result_arguments.index('reference_run')
# Leave the inherited lookup in place, with the default recorded in the dataclass schema.
_CLASS_SETATTR(cast(type, _CatalogDocsField), 'descriptor', _class_namespace(_DocumentedSnapshot)['docs'])
_CLASS_SETATTR(cast(type, _CatalogDocsField), 'origins', (Progress, BenchmarkResult))
_CLASS_SETATTR(BenchmarkResult, '_benchset_result_base', BenchmarkResult)
_RESULT_KEY = tuple(name for name, f in _result_fields.items() if f.compare)
_LEGACY_KEY = tuple(name for name in _RESULT_KEY if name not in _MEASUREMENT_FIELDS)
_RESULT_EXPORTS = (
    (*_MEASUREMENT_FIELDS, *_LEGACY_KEY, 'docs'),  # vars
    (*_LEGACY_KEY, 'docs', *_MEASUREMENT_FIELDS),  # vars after pickle or copy
    tuple(_result_fields),  # asdict
)
for _model in (BenchmarkResult, Progress):
    cast(Mapping[str, 'Field[object]'], _model.__dataclass_fields__)['docs'].__class__ = _CatalogDocsField
    delattr(_model, 'docs')


# Public keyword arguments are handled by the adapter so a generated
# parent initializer cannot write over a descendant's property.
for _key in _MEASUREMENT_FIELDS:
    _CLASS_SETATTR(BenchmarkResult, _key, _MeasurementDefault(_key))
    _member = _result_fields[_key]
    _member.__class__ = _MeasurementField
    if sys.version_info >= (3, 10):  # pragma: no branch — version-specific dataclass support
        _member.kw_only = True
    _member.init = True
_CLASS_SETATTR(BenchmarkResult, '__dataclass_fields__', _ArchiveFields(_result_fields))
if not TYPE_CHECKING:
    # Pickle protocols 0 and 1 can bypass __new__. Prepare the schema on first read.
    _CLASS_SETATTR(BenchmarkResult, '__setstate__', _ArchiveReader(None, _DocumentedSnapshot._prepare_snapshot_type))


if not TYPE_CHECKING and sys.version_info < (3, 10):  # pragma: no cover (>=py310)
    class _ResultSignature:
        # Advertise adapter keywords on the generated initializer itself,
        # so getfullargspec keeps self while signature(cls) omits it.
        def __get__(self, instance, owner):
            if _DocumentedSnapshot._has_generated_initializer(owner, no_arguments=False):
                init = owner.__init__
                if not hasattr(init, '__signature__'):
                    original = signature(init)
                    schema = owner.__dataclass_fields__
                    extra = [p for name, p in signature(BenchmarkResult.__init__).parameters.items()
                             if name in _MEASUREMENT_FIELDS and name in schema and _is_policy_field(schema[name])]
                    init.__signature__ = original.replace(parameters=[*original.parameters.values(), *extra])

    _CLASS_SETATTR(BenchmarkResult, '__signature__', _ResultSignature())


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
