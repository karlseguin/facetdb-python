"""Python binding for facetdb, a faceted search index.

It loads libfacetdb with ctypes: scripts/build-lib builds it into
facetdb/lib/<system>-<machine>/. FACETDB_LIBRARY names another one to load.

Changes (insert, patch, delete) are queued and become visible to queries once
update applies them.

A DB can be used from multiple threads (calls release the GIL), but nothing
may be using it when it's closed.
"""

from __future__ import annotations

import ctypes
import math
import operator
import os
import platform
import weakref
from collections.abc import Iterable, Mapping
from ctypes import POINTER, Structure, byref, c_char, c_char_p, c_int, c_uint8, c_uint32, c_uint64, c_void_p
from dataclasses import dataclass
from typing import NamedTuple, Union

__all__ = [
    "MAX_KEY_LEN",
    "MAX_PAYLOAD_LEN",
    "Changes",
    "Child",
    "DB",
    "Error",
    "FacetRequest",
    "Panel",
    "Result",
    "Value",
    "open",
]

# The longest key of a "mapped" database, in bytes.
MAX_KEY_LEN = 512
# The longest payload, in bytes.
MAX_PAYLOAD_LEN = 16 * 1024 * 1024

_ID_MODES = {"raw": 0, "mapped": 1}
_SYNCS = {"normal": 0, "full": 1}
_PAYLOAD_MODES = {"bytes": 0, "json": 1, "json_checked": 2}

_U32_MAX = 0xFFFFFFFF


class Error(Exception):
    """An error from facetdb, identified by its code: the error's name
    ("UnknownSortField", "InvalidJson", ...). "Closed" is the binding's own.
    Wrong argument types are TypeErrors and ValueErrors instead."""

    def __init__(self, code: str):
        super().__init__("facetdb: " + code)
        self.code = code


# facetdb_string has two declarations with the same layout. In what's passed
# to facetdb, ptr is a c_char_p: assigning bytes to it doesn't copy them, and
# keeps them alive as long as the structure. In what facetdb returns it's a
# plain pointer, since reading a c_char_p stops at the first 0.
class _In(Structure):
    _fields_ = [("len", c_uint32), ("ptr", c_char_p)]


class _Out(Structure):
    _fields_ = [("len", c_uint32), ("ptr", POINTER(c_char))]


class _Facet(Structure):
    _fields_ = [("name", _In), ("value", _In)]


class _Config(Structure):
    _fields_ = [
        ("db_path", _In),
        ("hierarchy_sep", c_uint8),
        ("sort_fields", POINTER(_In)),
        ("sort_fields_len", c_uint32),
        ("isolated", POINTER(_In)),
        ("isolated_len", c_uint32),
        ("text_fields", POINTER(_In)),
        ("text_fields_len", c_uint32),
        ("text_categories", POINTER(_In)),
        ("text_categories_len", c_uint32),
        ("text_attributes", POINTER(_In)),
        ("text_attributes_len", c_uint32),
        ("id_mode", c_uint8),
        ("sync", c_uint8),
        ("payload_mode", c_uint8),
    ]


class _Clause(Structure):
    _fields_ = [("name", _In), ("values", POINTER(_In)), ("values_len", c_uint32)]


class _FacetRequest(Structure):
    _fields_ = [
        ("name", _In),
        ("parent", _In),
        ("limit", c_uint32),
        ("min_count", c_uint32),
        ("order", c_uint8),
        ("disjunctive", c_uint8),
    ]


class _Query(Structure):
    _fields_ = [
        ("limit", c_uint32),
        ("offset", c_uint32),
        ("sort_field", _In),
        ("sort_desc", c_uint8),
        ("clauses", POINTER(_Clause)),
        ("clauses_len", c_uint32),
        ("facets", POINTER(_FacetRequest)),
        ("facets_len", c_uint32),
        ("text", _In),
        ("results", c_uint8),
        ("format", c_uint8),
    ]


class _Value(Structure):
    _fields_ = [("value", _Out), ("count", c_uint32), ("has_children", c_uint8)]


class _Panel(Structure):
    _fields_ = [("name", _Out), ("parent", _Out), ("values", POINTER(_Value)), ("values_len", c_uint32)]


class _Result(Structure):
    _fields_ = [
        ("total", c_uint32),
        ("generation", c_uint64),
        ("docs", POINTER(c_uint32)),
        ("docs_len", c_uint32),
        ("keys", POINTER(_Out)),
        ("keys_len", c_uint32),
        ("panels", POINTER(_Panel)),
        ("panels_len", c_uint32),
        ("partial", c_uint8),
        ("text_ignored", c_uint8),
        ("payloads", POINTER(_Out)),
        ("payloads_len", c_uint32),
        ("json", _Out),
        ("handle", c_void_p),
    ]


class _Child(Structure):
    _fields_ = [("name", _Out), ("value", _Out), ("count", c_uint64)]


class _Children(Structure):
    _fields_ = [("children", POINTER(_Child)), ("len", c_uint32), ("handle", c_void_p)]


def _load() -> ctypes.CDLL:
    path = os.environ.get("FACETDB_LIBRARY")
    if not path:
        system = platform.system().lower()
        machine = platform.machine().lower()
        machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
        name = "libfacetdb.dylib" if system == "darwin" else "libfacetdb.so"
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", system + "-" + machine, name)
    try:
        lib = ctypes.CDLL(path)
    except OSError as err:
        raise ImportError(
            f"facetdb: can't load {path} (linux and macOS, x86_64 and arm64, are supported; "
            "see scripts/build-lib, or set FACETDB_LIBRARY)"
        ) from err

    facets = (POINTER(_Facet), c_uint32)
    payload = POINTER(_In)
    prototypes = {
        "facetdb_error_name": (c_char_p, c_int),
        "facetdb_open": (c_int, POINTER(_Config), POINTER(c_void_p)),
        "facetdb_close": (None, c_void_p),
        "facetdb_insert": (c_int, c_void_p, c_uint32, *facets, payload),
        "facetdb_patch": (c_int, c_void_p, c_uint32, *facets, *facets, payload),
        "facetdb_delete": (c_int, c_void_p, c_uint32),
        "facetdb_insert_key": (c_int, c_void_p, _In, *facets, payload),
        "facetdb_patch_key": (c_int, c_void_p, _In, *facets, *facets, payload),
        "facetdb_delete_key": (c_int, c_void_p, _In),
        "facetdb_changes_new": (c_int, c_void_p, POINTER(c_void_p)),
        "facetdb_changes_free": (None, c_void_p),
        "facetdb_changes_insert": (c_int, c_void_p, c_uint32, *facets, payload),
        "facetdb_changes_patch": (c_int, c_void_p, c_uint32, *facets, *facets, payload),
        "facetdb_changes_delete": (c_int, c_void_p, c_uint32),
        "facetdb_changes_insert_key": (c_int, c_void_p, _In, *facets, payload),
        "facetdb_changes_patch_key": (c_int, c_void_p, _In, *facets, *facets, payload),
        "facetdb_changes_delete_key": (c_int, c_void_p, _In),
        "facetdb_changes_commit": (c_int, c_void_p),
        "facetdb_update": (c_int, c_void_p),
        "facetdb_query_run": (c_int, c_void_p, POINTER(_Query), POINTER(_Result)),
        "facetdb_result_free": (None, POINTER(_Result)),
        "facetdb_children": (c_int, c_void_p, _In, _In, POINTER(_Children)),
        "facetdb_children_free": (None, POINTER(_Children)),
    }
    for name, (restype, *argtypes) in prototypes.items():
        fn = getattr(lib, name)
        fn.restype = restype
        fn.argtypes = argtypes
    return lib


_lib = _load()


def _check(rc: int) -> None:
    if rc != 0:
        raise Error(_lib.facetdb_error_name(rc).decode())


Scalar = Union[str, int, float]
# {name: value or values}, or (name, value or values) pairs
Facets = Union[Mapping[str, Union[Scalar, Iterable[Scalar]]], Iterable[tuple[str, Union[Scalar, Iterable[Scalar]]]]]
Payload = Union[bytes, bytearray, memoryview, str]


class FacetRequest(NamedTuple):
    """Asks for the counts of a facet's values: the children of parent, or
    the facet's top level when parent is empty."""

    name: str
    parent: str = ""
    # 0 for every value
    limit: int = 0
    # Values with fewer documents are left out. 0 includes empty values.
    min_count: int = 0
    # Highest count first (then by name), instead of by name.
    by_count: bool = False
    # Count with the query's clause for this facet applied. By default counts
    # are disjunctive: as if the query had no clause for this facet.
    conjunctive: bool = False


class Value(NamedTuple):
    value: str
    count: int
    has_children: bool


class Panel(NamedTuple):
    name: str
    parent: str
    values: list[Value]


class Child(NamedTuple):
    name: str
    value: str
    count: int


@dataclass
class Result:
    # number of matching documents
    total: int
    # identifies the snapshot the query ran on
    generation: int
    # with id_mode "raw", None otherwise
    docs: list[int] | None
    # with id_mode "mapped", None otherwise
    keys: list[str] | None
    # one per requested facet, in the same order
    panels: list[Panel]
    # No document matched every word of the text, these match some of them
    partial: bool
    # The text had no words to search for ("the", "a"): it was ignored, as if
    # there was no text
    text_ignored: bool
    # With payloads=True: one per doc or key, None for a document without one.
    # Payloads are read after the query: an update since generation can make
    # one newer, or missing.
    payloads: list[bytes | None] | None
    # With json=True
    json: bytes | None


def _in(s: str, what: str = "a name") -> _In:
    if not isinstance(s, str):
        raise TypeError(f"facetdb: {what} must be a str, not {type(s).__name__}")
    b = s.encode()
    return _In(len(b), b)


def _out(s: _Out) -> str:
    if s.len == 0:
        return ""
    return ctypes.string_at(s.ptr, s.len).decode(errors="replace")


def _u32(n: int, what: str) -> int:
    # bool is an int, which a document id of True shouldn't be
    if isinstance(n, bool):
        raise TypeError(f"facetdb: {what} must be an int, not bool")
    try:
        n = operator.index(n)
    except TypeError:
        raise TypeError(f"facetdb: {what} must be an int, not {type(n).__name__}") from None
    if n < 0 or n > _U32_MAX:
        raise ValueError(f"facetdb: {what} must be from 0 to {_U32_MAX}")
    return n


def _choice(choices: dict[str, int], value: str, what: str) -> int:
    try:
        return choices[value]
    except (KeyError, TypeError):
        raise ValueError(f"facetdb: {what} must be one of {', '.join(choices)}") from None


# A facet's value, or a sort field's number.
def _scalar(value: Scalar) -> _In:
    if isinstance(value, str):
        b = value.encode()
    elif isinstance(value, bool):
        raise TypeError("facetdb: a value must be a str, an int or a float, not bool")
    elif isinstance(value, int):
        b = str(int(value)).encode()
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("facetdb: a value can't be nan or infinite")
        # float(): a subclass (numpy's) can have another repr
        b = repr(float(value)).encode()
    else:
        raise TypeError(f"facetdb: a value must be a str, an int or a float, not {type(value).__name__}")
    return _In(len(b), b)


# (name, [value, ...]) for each entry of a mapping or of an iterable of pairs,
# whose values are one value or several.
def _entries(facets: Facets | None) -> list[tuple[_In, list[_In]]]:
    if facets is None:
        return []
    if isinstance(facets, (str, bytes)):
        raise TypeError("facetdb: facets must be a mapping or (name, value) pairs")
    out = []
    for pair in facets.items() if isinstance(facets, Mapping) else facets:
        try:
            name, values = pair
        except (TypeError, ValueError):
            raise TypeError("facetdb: facets must be a mapping or (name, value) pairs") from None
        if isinstance(values, (list, tuple, set, frozenset)):
            out.append((_in(name), [_scalar(v) for v in values]))
        else:
            out.append((_in(name), [_scalar(values)]))
    return out


def _strings(names: Iterable[str], what: str):
    if isinstance(names, (str, bytes)):
        raise TypeError(f"facetdb: {what} must be a list of str")
    strings = [_in(name, what) for name in names]
    return (_In * len(strings))(*strings), len(strings)


def _facets(facets: Facets | None):
    flat = [_Facet(name, value) for name, values in _entries(facets) for value in values]
    return (_Facet * len(flat))(*flat), len(flat)


# None is NULL: no payload or, for a patch, the document's is kept.
def _payload(payload: Payload | None):
    if payload is None:
        return None
    if isinstance(payload, str):
        payload = payload.encode()
    elif isinstance(payload, (bytearray, memoryview)):
        payload = bytes(payload)
    elif not isinstance(payload, bytes):
        raise TypeError(f"facetdb: a payload must be bytes or a str, not {type(payload).__name__}")
    if len(payload) > MAX_PAYLOAD_LEN:
        raise Error("PayloadTooLong")
    return byref(_In(len(payload), payload))


class _Writer:
    """Queued changes: what DB and Changes share. An int is a document's id,
    a str is its key."""

    _ptr: c_void_p | None
    # (by id, by key) for each
    _insert_fns: tuple
    _patch_fns: tuple
    _delete_fns: tuple

    def _target(self, id: int | str):
        if self._ptr is None:
            raise Error("Closed")
        if isinstance(id, str):
            return 1, _in(id)
        return 0, _u32(id, "a document id")

    def insert(self, id: int | str, facets: Facets, payload: Payload | None = None) -> None:
        """Queues the document, replacing what it had. A document without
        facets is deleted. Without a payload (None or empty), it has none."""
        i, target = self._target(id)
        f, n = _facets(facets)
        _check(self._insert_fns[i](self._ptr, target, f, n, _payload(payload)))

    def patch(
        self,
        id: int | str,
        add: Facets | None = None,
        remove: Facets | None = None,
        payload: Payload | None = None,
    ) -> None:
        """Queues changes to the document's facets. Removes are applied first,
        and a remove with an empty value removes every value of that facet. A
        sort field or a text field has one value, so adding one replaces the
        old one. If the document doesn't exist it's created; if it has no
        facets left it's deleted, payload included. A payload of None keeps
        the document's, an empty one (b"") removes it."""
        i, target = self._target(id)
        af, an = _facets(add)
        rf, rn = _facets(remove)
        _check(self._patch_fns[i](self._ptr, target, af, an, rf, rn, _payload(payload)))

    def delete(self, id: int | str) -> None:
        i, target = self._target(id)
        _check(self._delete_fns[i](self._ptr, target))


class DB(_Writer):
    _insert_fns = (_lib.facetdb_insert, _lib.facetdb_insert_key)
    _patch_fns = (_lib.facetdb_patch, _lib.facetdb_patch_key)
    _delete_fns = (_lib.facetdb_delete, _lib.facetdb_delete_key)

    def __init__(self, ptr: c_void_p, raw: bool):
        self._ptr = ptr
        self._raw = raw
        # The open ones. They must be freed before the database, so closing
        # it closes them.
        self._changes: weakref.WeakSet[Changes] = weakref.WeakSet()

    def update(self) -> None:
        """Applies everything queued and publishes a new snapshot for
        queries."""
        if self._ptr is None:
            raise Error("Closed")
        _check(_lib.facetdb_update(self._ptr))

    def query(
        self,
        *,
        limit: int = 0,
        offset: int = 0,
        sort: str = "",
        desc: bool = False,
        clauses: Facets | None = None,
        facets: Iterable[str | FacetRequest | Mapping] = (),
        text: str = "",
        payloads: bool = False,
        json: bool = False,
    ) -> Result:
        if self._ptr is None:
            raise Error("Closed")

        entries = _entries(clauses)
        c_clauses = (_Clause * len(entries))()
        for clause, (name, values) in zip(c_clauses, entries):
            clause.name = name
            clause.values = (_In * len(values))(*values)
            clause.values_len = len(values)

        requests = []
        for request in facets:
            if isinstance(request, str):
                request = FacetRequest(request)
            elif isinstance(request, Mapping):
                request = FacetRequest(**request)
            elif not isinstance(request, FacetRequest):
                raise TypeError("facetdb: a facet request is a name, a FacetRequest or a dict")
            requests.append(
                _FacetRequest(
                    _in(request.name),
                    _in(request.parent, "a parent"),
                    _u32(request.limit, "limit"),
                    _u32(request.min_count, "min_count"),
                    1 if request.by_count else 0,
                    0 if request.conjunctive else 1,
                )
            )
        c_requests = (_FacetRequest * len(requests))(*requests)

        q = _Query(
            limit=_u32(limit, "limit"),
            offset=_u32(offset, "offset"),
            sort_field=_in(sort, "sort"),
            sort_desc=1 if desc else 0,
            clauses=c_clauses,
            clauses_len=len(entries),
            facets=c_requests,
            facets_len=len(requests),
            text=_in(text, "text"),
            results=1 if payloads else 0,
            format=1 if json else 0,
        )
        r = _Result()
        _check(_lib.facetdb_query_run(self._ptr, byref(q), byref(r)))
        try:
            # Copied, so the result can be freed (and its snapshot released)
            # now.
            string_at = ctypes.string_at
            result_payloads = None
            if payloads:
                result_payloads = [string_at(p.ptr, p.len) if p.len else None for p in r.payloads[: r.payloads_len]]
            return Result(
                total=r.total,
                generation=r.generation,
                docs=r.docs[: r.docs_len] if self._raw else None,
                keys=None if self._raw else [_out(k) for k in r.keys[: r.keys_len]],
                panels=[
                    Panel(
                        _out(p.name),
                        _out(p.parent),
                        [Value(_out(v.value), v.count, v.has_children != 0) for v in p.values[: p.values_len]],
                    )
                    for p in r.panels[: r.panels_len]
                ],
                partial=r.partial != 0,
                text_ignored=r.text_ignored != 0,
                payloads=result_payloads,
                json=string_at(r.json.ptr, r.json.len) if json else None,
            )
        finally:
            _lib.facetdb_result_free(byref(r))

    def children(self, name: str, value: str = "") -> list[Child]:
        """The direct children of a facet value, sorted by name, with how many
        documents have each. An empty value is the facet's top level."""
        if self._ptr is None:
            raise Error("Closed")
        r = _Children()
        _check(_lib.facetdb_children(self._ptr, _in(name), _in(value, "a value"), byref(r)))
        try:
            return [Child(_out(c.name), _out(c.value), c.count) for c in r.children[: r.len]]
        finally:
            _lib.facetdb_children_free(byref(r))

    def changes(self) -> Changes:
        if self._ptr is None:
            raise Error("Closed")
        ptr = c_void_p()
        _check(_lib.facetdb_changes_new(self._ptr, byref(ptr)))
        changes = Changes(ptr, self)
        self._changes.add(changes)
        return changes

    def close(self) -> None:
        """Nothing may be using the database. Also closes its Changes. Using
        it afterwards raises Error("Closed")."""
        if self._ptr is None:
            return
        for changes in list(self._changes):
            changes.close()
        ptr, self._ptr = self._ptr, None
        _lib.facetdb_close(ptr)

    def __enter__(self) -> DB:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            # the interpreter is shutting down
            pass


class Changes(_Writer):
    """A group of changes committed atomically, with one write (and with
    sync="full", one fsync) for all of them. Each change is validated as it's
    added, like DB.insert and friends do: one that fails isn't added, the
    others still are. Committed changes are visible once DB.update applies
    them.

    As a context manager, it commits when the block ends without an
    exception, and closes either way.

    A Changes isn't safe for concurrent use."""

    _insert_fns = (_lib.facetdb_changes_insert, _lib.facetdb_changes_insert_key)
    _patch_fns = (_lib.facetdb_changes_patch, _lib.facetdb_changes_patch_key)
    _delete_fns = (_lib.facetdb_changes_delete, _lib.facetdb_changes_delete_key)

    def __init__(self, ptr: c_void_p, db: DB):
        self._ptr = ptr
        # The changes are the database's: it isn't collected (and so closed)
        # before them.
        self._db = db

    def commit(self) -> None:
        """Queues them all in one commit. On success the Changes is empty and
        can be reused; on error nothing was committed."""
        if self._ptr is None:
            raise Error("Closed")
        _check(_lib.facetdb_changes_commit(self._ptr))

    def close(self) -> None:
        """Discards whatever wasn't committed."""
        if self._ptr is None:
            return
        ptr, self._ptr = self._ptr, None
        _lib.facetdb_changes_free(ptr)

    def __enter__(self) -> Changes:
        return self

    def __exit__(self, exc_type, *exc) -> None:
        try:
            if exc_type is None:
                self.commit()
        finally:
            self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def open(
    path: str | os.PathLike,
    *,
    hierarchy_sep: str = "",
    sort_fields: Iterable[str] = (),
    isolated: Iterable[str] = (),
    text_fields: Iterable[str] = (),
    text_categories: Iterable[str] = (),
    text_attributes: Iterable[str] = (),
    id_mode: str = "raw",
    sync: str = "normal",
    payload_mode: str = "bytes",
) -> DB:
    """Opens the database at path (an SQLite file), creating it if missing.

    hierarchy_sep: "" for none. "/" makes "tea/green" a child of "tea".
    sort_fields: facets with these names aren't indexed as sets: their value
        is numeric and queries can sort by them.
    isolated: facets whose name matches one of these can be filtered on, but
        not counted. A pattern is a name, or a prefix ending with "*".
    text_fields: facets with these names are text to search (query's text),
        not sets. The first is the title, which ranks higher.
    text_categories: facets whose values name what a document is.
    text_attributes: facets whose values describe a document.
    id_mode: "raw" (documents are identified by an int from 0 to 2**32-1) or
        "mapped" (by a str of 1 to MAX_KEY_LEN bytes). Fixed when the database
        is created.
    sync: "normal" (commits survive the process crashing) or "full" (every
        commit is fsync'd).
    payload_mode: "bytes", "json" (not checked) or "json_checked".
    """
    if not isinstance(hierarchy_sep, str) or len(hierarchy_sep) > 1 or (hierarchy_sep and ord(hierarchy_sep) > 255):
        raise ValueError("facetdb: hierarchy_sep must be a single byte character")

    sort_fields, sort_fields_len = _strings(sort_fields, "sort_fields")
    isolated, isolated_len = _strings(isolated, "isolated")
    text_fields, text_fields_len = _strings(text_fields, "text_fields")
    text_categories, text_categories_len = _strings(text_categories, "text_categories")
    text_attributes, text_attributes_len = _strings(text_attributes, "text_attributes")
    db_path = os.fsencode(path)
    config = _Config(
        db_path=_In(len(db_path), db_path),
        hierarchy_sep=ord(hierarchy_sep) if hierarchy_sep else 0,
        sort_fields=sort_fields,
        sort_fields_len=sort_fields_len,
        isolated=isolated,
        isolated_len=isolated_len,
        text_fields=text_fields,
        text_fields_len=text_fields_len,
        text_categories=text_categories,
        text_categories_len=text_categories_len,
        text_attributes=text_attributes,
        text_attributes_len=text_attributes_len,
        id_mode=_choice(_ID_MODES, id_mode, "id_mode"),
        sync=_choice(_SYNCS, sync, "sync"),
        payload_mode=_choice(_PAYLOAD_MODES, payload_mode, "payload_mode"),
    )
    ptr = c_void_p()
    _check(_lib.facetdb_open(byref(config), byref(ptr)))
    return DB(ptr, id_mode == "raw")
