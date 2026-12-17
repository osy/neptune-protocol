#!/usr/bin/env python3

# Copyright 2026 Turing Software LLC
# SPDX-License-Identifier: Apache-2.0

"""
Neptune protocol type registry.

Loads npt_protocol.json + overlay(s), merges them, and builds a typed
registry of all enums, structs, unions, interfaces, and functions used
by the code generator.
"""

import json
import re
import sys
from dataclasses import dataclass, field as dataclass_field
from enum import IntEnum
from pathlib import Path
from typing import Any, Optional


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

class Category(IntEnum):
    PRIMITIVE = 0
    ALIAS = 1
    ENUM = 2
    STRUCT = 3
    UNION = 4
    INTERFACE = 5
    FUNCTION = 6
    CONST = 7

PRIMITIVE_NAMES = {
    'uint8_t', 'int8_t',
    'uint16_t', 'int16_t',
    'uint32_t', 'int32_t',
    'uint64_t', 'int64_t',
    'float', 'double',
}

# Wire sizes (padded to 32-bit minimum)
PRIMITIVE_WIRE_SIZES = {
    'uint8_t': 4, 'int8_t': 4,
    'uint16_t': 4, 'int16_t': 4,
    'uint32_t': 4, 'int32_t': 4,
    'float': 4,
    'uint64_t': 8, 'int64_t': 8,
    'double': 8,
}

# Native sizes (actual C sizeof)
PRIMITIVE_NATIVE_SIZES = {
    'uint8_t': 1, 'int8_t': 1,
    'uint16_t': 2, 'int16_t': 2,
    'uint32_t': 4, 'int32_t': 4,
    'float': 4,
    'uint64_t': 8, 'int64_t': 8,
    'double': 8,
}

# Types that are string bases for implicit-length encoding.
# Only type *names* that explicitly represent strings, not the underlying
# primitive (uint16_t could be a non-string buffer).
STRING_TYPES = {'CHAR', 'char'}
WSTRING_TYPES = {'WCHAR', 'wchar_t'}

# Types that cannot be serialized (no meaningful wire representation).
# void/VOID are only non-serializable when used as bare pointers without
# a byte count; void* WITH a count is a blob.  The others are opaque
# OS types that must be handled out-of-band.
NON_SERIALIZABLE_TYPES = {'void', 'VOID', 'PFN_DESTRUCTION_CALLBACK',
                          'SECURITY_ATTRIBUTES', 'HDC'}


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class NptField:
    """A struct/union field or function/method parameter."""
    name: Optional[str]
    type_name: str           # raw type name string (or None for inline)
    type_ref: Optional['NptType'] = None  # resolved after registry build
    inline_type: Optional[dict] = None    # raw dict for anonymous inline types
    indirection: int = 0
    const: bool = False
    count: Any = None        # element count: str (field name), int, list, or None
    count_output: Optional[str] = None  # output count field name (for _Out_writes_to_)
    bitwidth: Optional[int] = None
    condition: Any = None    # str, bool, or None
    # For an anonymous union the overlay lays over a member the vendor
    # headers declare (D3D12_STATE_SUBOBJECT's `const void *pDesc`): the
    # name of that member.  The union's arms exist only in Neptune's own
    # headers, so generated code reaches them through this member's
    # storage instead of naming them directly.
    storage_member: Optional[str] = None
    # A pointer-sized value that is an address in the host process (a
    # D3D12 CPU descriptor handle).  The guest codec passes it through
    # npt_guest_host_address_{to,from}_wire, which a 32-bit guest needs to
    # hold it at all.
    host_address: bool = False
    # An output-only counted parameter the callee fills when the call
    # fails, and only then (D3D12SerializeRootSignature's error blob).  A
    # failed call's reply otherwise carries none of a counted output's
    # elements, since the callee may have left them unwritten; this one
    # it carries as it does on success.
    failure_output: bool = False
    # A count parameter that, with an optional start parameter, selects a
    # run of slots in a table the API fixes in size (D3D11's 14 constant
    # buffer slots, D3D12's 32 vertex buffer slots):
    # {'limit': <C constant>, 'start': <sibling param>, 'keep': <C constant>,
    #  'after': <sibling param>, 'after_keep': <C constant>}.
    # The host decoder rejects a run that leaves the table, unless the
    # count equals 'keep' (a sentinel meaning "leave the bindings alone"),
    # and a non-empty run starting below 'after' unless 'after' equals
    # 'after_keep'.  With no 'start', a param that is an index rather than
    # a count is bounded the same way: it must not exceed 'limit'.
    slot_range: Optional[dict] = None
    # The range the IDL declares for a by-value parameter
    # (_In_range_(min, max)): {'min': <C expr>, 'max': <C expr>}, each an
    # expression over constants and sibling parameters, as the IDL writes
    # it.  It is the API's contract, and binds nothing by being there: a
    # host decoder enforces it only on an interface that sets
    # range_checks, and then only where enforced_ranges says so.
    range: Optional[dict] = None
    # Computed: the sibling parameters this one's range is written in
    # terms of, when a host decoder enforces the range (enforced_ranges);
    # None when it does not.
    range_refs: Optional[list] = None
    # The API requires an object where this field names one: an object
    # pointer inside a structure (a method's own parameters are required
    # unless optional already), or every element of an input array of
    # objects.  True, or a C expression ('self.' is the enclosing
    # structure) saying when.  The host decoder counts one that resolves to
    # NULL, id 0 included, as a miss.  The wire is unchanged.
    required_objects: Any = None
    # A D3D12 CPU descriptor handle the host passes to the back end: a
    # host address (see host_address) the back end writes or reads
    # descriptors through.  {'heap': <C expr of the heap type>,
    # 'count': <C expr, descriptors from the handle; default 1>,
    # 'present_if': <C expr under which an absent pointer or array is
    # refused>, 'total_equals': <sibling array parameter whose summed
    # counts this one's must equal>}.  'self.' names the enclosing
    # structure or the call's parameters; '_i' is an array element's
    # index.  The host refuses the call unless every handle lies inside a
    # live descriptor heap of that type, at a descriptor boundary, with
    # its whole range.  The wire is unchanged.
    cpu_descriptor: Optional[dict] = None
    value: Optional[int] = None  # for enum fields
    handle: Optional[str] = None  # 'com', 'win32', or None
    input: bool = True
    output: bool = False
    optional: bool = False
    # Computed: number of pointer dereferences needed to read the count value.
    # -1 means "not a sibling field — don't prefix" (global constant).
    _size_deref: int = -1
    _size_output_deref: int = -1
    # Computed: True iff a pointer-deref count term references a field marked
    # optional (i.e., the count pointer itself can be NULL).  In that case,
    # the codegen must guard every `*pCount` with `(pCount ? *pCount : 0)`.
    _size_optional: bool = False
    _size_output_optional: bool = False
    # Computed: for a count that is a C expression rather than a bare field
    # reference (e.g. D3D12 OMSetRenderTargets' conditional descriptor
    # count), the expression with every sibling reference replaced by the
    # literal '{prefix}' so the codegen can bind it to the accessor in
    # scope.  None when the count is a bare reference.
    _size_expr: Optional[str] = None

    @property
    def is_handle(self):
        return self.handle in ('com', 'win32', 'event')

    @property
    def is_com_handle(self):
        return self.handle == 'com'

    @property
    def is_win32_handle(self):
        return self.handle == 'win32'

    @property
    def is_event_handle(self):
        # Event HANDLEs are wire-identical to win32 handles; they differ only
        # in the host-side replace hook (npt_event_handle_replace maps an
        # unregistered id to NULL instead of the identity fallback).
        return self.handle == 'event'

    @property
    def is_blob(self):
        """True if void/VOID pointer with a size annotation."""
        return (self.type_name in ('void', 'VOID') and self.indirection == 1
                and self.count is not None)

    @property
    def is_fixed_array(self):
        """True if the field is a fixed-size embedded array (never NULL)."""
        if isinstance(self.count, (int, list)):
            return True
        return isinstance(self.count, str) and self.count.strip().isdigit()

    @property
    def is_enum(self):
        return self.type_ref is not None and self.type_ref.category == Category.ENUM

    @property
    def is_struct(self):
        return self.type_ref is not None and self.type_ref.category == Category.STRUCT

    @property
    def is_union(self):
        return self.type_ref is not None and self.type_ref.category == Category.UNION

    @property
    def is_anonymous_type(self):
        """True if the referenced type is a synthetic anonymous struct/union."""
        return self.type_ref is not None and self.type_ref.is_anonymous

    @property
    def is_non_serializable(self):
        """True if the type cannot be serialized (excludes blobs and handles)."""
        return (self.type_name in NON_SERIALIZABLE_TYPES and
                not self.is_handle and
                not (self.indirection >= 1 and self.count is not None))


@dataclass
class NptMethod:
    """An interface method."""
    name: str
    return_type: Optional[str] = None
    params: list[NptField] = dataclass_field(default_factory=list)
    wire_index: int = 0       # 0-based within this interface's own methods
    vtable_index: int = 0     # absolute vtable slot (including inherited)
    id: Optional[int] = None  # explicit vtable id from JSON

    # Pointer depth and constness of the return type (GetShaderIdentifier's
    # void *, GetProgramName's LPCWSTR).  A returned pointer has no wire
    # form, so such a method is never on the wire; see `on_wire`.
    return_indirection: int = 0
    return_const: bool = False

    # Guest-proxy-only annotation: when true, the generated default thunk
    # aborts at runtime and the consumer (mesa) must install a hand-written
    # one.  Use this for methods whose parameters cannot be auto-marshalled
    # (e.g. CreateBuffer takes a D3D11_SUBRESOURCE_DATA whose pSysMem is an
    # unsized const void *).  Without this flag the generator would emit a
    # default thunk that calls the encoder which silently drops the
    # un-serializable data.
    skip_default: bool = False

    # The method has no transport: no command is generated for it on
    # either side and the default thunk fails the call cleanly (a failure
    # HRESULT, a NULL pointer, zeroed outputs) without touching the wire.
    # For methods whose results the protocol cannot carry back, such as a
    # pointer into host memory.  A hand-written override may still
    # implement the method locally.
    unsupported: bool = False

    # Guest-proxy-only annotation: when true, the generator emits a sync
    # (npt_call_) thunk regardless of multi_ring_enabled.  Use for methods
    # whose HRESULT carries control-flow meaning rather than fatal-error
    # semantics -- enumeration terminators like IDXGIAdapter::EnumOutputs
    # signal end-of-iteration with DXGI_ERROR_NOT_FOUND, and the
    # async/deferred-fatal optimization would mask that into a fake S_OK
    # and make the caller loop forever.
    force_sync: bool = False

    # Guest-proxy-only annotation: the command's effects become
    # observable to other threads only through a later ordering point
    # (a list's Close, ExecuteCommandLists, or a tracked descriptor
    # read), so the guest may hold it in the calling thread's staging
    # buffer and publish it to the ring in a burst.  None inherits the
    # interface's staged_methods; sync methods and output-handle Creates
    # are never staged whatever this says.
    staged: Optional[bool] = None

    # How the guest learns the id of each object a method returns through
    # an output COM handle (T **).  Resolved by
    # TypeRegistry._validate_canonical from the overlay's exception, else
    # canonical_default:
    #   False  -- the guest mints the id and keeps it; the call carries
    #             no reply for it (the object is new).
    #   True   -- the call replies with the id the host registered each
    #             object under, which is an existing id when the host
    #             already knows the object.
    #   'memo' -- as True, and the guest memoizes the answer on the
    #             wrapper: the getter's answer is fixed for the object's
    #             lifetime, it has one output handle and no other output,
    #             and its inputs are at most a REFIID.
    # None on a method that returns no COM object.
    canonical: Optional[Any] = None

    @property
    def on_wire(self) -> bool:
        """Whether the method has a command on the wire."""
        return not self.unsupported and not self.return_indirection


@dataclass
class NptType:
    """A type in the registry."""
    name: Optional[str]
    primitive: str
    category: Category
    source: Optional[str] = None

    # For aliases: the target primitive name
    alias_target: Optional[str] = None
    # For aliases: the C type is pointer-sized (SIZE_T, HANDLE, ...), so
    # it is 4 bytes on a 32-bit guest while its wire form is the 64-bit
    # alias_target.  Its codec converts by value instead of reading the
    # value through an alias_target pointer.
    pointer_sized: bool = False

    # For enums
    fields: list[NptField] = dataclass_field(default_factory=list)

    # For structs/unions
    # (fields is reused)
    # Codec is hand-written (codecs/); the generator only forward-declares
    # it and assumes it is handle-bearing and of dynamic wire size.
    manual_codec: bool = False

    # For interfaces
    methods: list[NptMethod] = dataclass_field(default_factory=list)
    parent_name: Optional[str] = None
    # Interface-wide default for NptMethod.staged (D3D12 command lists:
    # every recording method).
    staged_methods: bool = False
    # The host decoder enforces the ranges the IDL declares on the
    # parameters of this interface's own methods (NptField.range): the
    # D3D11 device context's binding runs, whose slot tables the IDL
    # already sizes.
    range_checks: bool = False
    parent: Optional['NptType'] = None  # resolved
    uuid: Optional[str] = None
    # Pinned interface id from npt_interface_ids.json.  Unique across the
    # registry.  Used as the wire-format routing key and as the
    # object_type tag in the host runtime.
    interface_id: int = -1

    # For functions
    return_type: Optional[str] = None
    group: Optional[int] = None
    id: Optional[int] = None
    params: list[NptField] = dataclass_field(default_factory=list)
    # NptMethod.canonical for a top-level function: always False (it
    # creates a root object) when it returns a COM object, else None.
    canonical: Optional[Any] = None

    # For consts
    value: Optional[int] = None

    # Computed
    vtable_base: int = 0       # first vtable slot for this interface's own methods
    total_vtable_count: int = 0  # total vtable slots including inherited
    is_anonymous: bool = False   # True for synthetic types from inline definitions
    family: Optional[str] = None  # interface family (root ancestor name, lowercased)

    def parent_chain(self):
        """
        Return the list of ancestor interfaces from the topmost (just below
        IUnknown) down to but NOT including self.  Used by the guest proxy
        generator to enumerate vtable slots in COM ABI order.

        Excludes IUnknown -- it has special handling (slots 0-2 are
        QueryInterface/AddRef/Release, supplied by the runtime layer).
        """
        chain = []
        cur = self.parent
        while cur is not None and cur.name != 'IUnknown':
            chain.append(cur)
            cur = cur.parent
        chain.reverse()
        return chain

    def iter_vtable_methods(self):
        """
        Yield (owning_iface, method) tuples in COM vtable order, walking the
        parent chain.  Skips IUnknown methods (slots 0-2 are runtime-provided).
        Slot 3 onward maps to: parent[0].methods, parent[1].methods, ...,
        self.methods.
        """
        for ancestor in self.parent_chain():
            for m in ancestor.methods:
                yield ancestor, m
        for m in self.methods:
            yield self, m

    def parent_iid_chain_names(self):
        """
        Return the list of interface names in the parent IID chain that
        QueryInterface can fast-path-claim against.  Always starts with
        IUnknown (every COM object answers to it), then any ancestors (in
        topmost-first order), then self.

        Used to generate the parent_iid_chain table for the proxy.
        """
        names = ['IUnknown']
        names.extend(a.name for a in self.parent_chain())
        names.append(self.name)
        return names


# ---------------------------------------------------------------------------
# Overlay merge
# ---------------------------------------------------------------------------

_TYPED_ARRAY_KEYS = {'types', 'fields', 'methods', 'params'}


def _is_typed_object_array(key, val):
    return key in _TYPED_ARRAY_KEYS and isinstance(val, list)


def _find_match(base_arr, ov_elem):
    if 'index' in ov_elem:
        idx = ov_elem['index']
        if 0 <= idx < len(base_arr):
            return idx
        print(f"WARNING: overlay index {idx} out of range for array of "
              f"length {len(base_arr)} (element: {ov_elem.get('name', '?')})",
              file=sys.stderr)
        return None
    if 'name' in ov_elem and ov_elem['name'] is not None:
        for i, base_elem in enumerate(base_arr):
            if isinstance(base_elem, dict) and base_elem.get('name') == ov_elem['name']:
                return i
    return None


# NOTE: _find_match / _merge_objects / _merge_typed_array / merge_overlay
# are duplicated in tools/npt_testgen.py — keep them in sync.
def _merge_objects(base_obj, ov_obj):
    for key, ov_val in ov_obj.items():
        if key == 'index':
            continue
        base_val = base_obj.get(key)
        # Deep-merge nested type definitions (e.g. anonymous inline union/
        # struct on a struct field): the overlay names just the changed
        # members, the base keeps `primitive`, untouched fields, etc.
        if (key == 'type'
                and isinstance(ov_val, dict)
                and isinstance(base_val, dict)):
            _merge_objects(base_val, ov_val)
            continue
        if key in base_obj and _is_typed_object_array(key, ov_val):
            _merge_typed_array(base_obj[key], ov_val)
        else:
            base_obj[key] = ov_val


def _merge_typed_array(base_arr, ov_arr):
    for ov_elem in ov_arr:
        if not isinstance(ov_elem, dict):
            continue
        match_idx = _find_match(base_arr, ov_elem)
        if match_idx is not None:
            _merge_objects(base_arr[match_idx], ov_elem)
        else:
            base_arr.append(ov_elem)


def merge_overlay(base, overlay):
    """Merge an overlay JSON dict into the base JSON dict (in-place)."""
    if base.get('version') != overlay.get('version'):
        raise ValueError(
            f"Version mismatch: base={base.get('version')} "
            f"overlay={overlay.get('version')}")
    # An entry with a `primitive` declares a new type.  An entry without
    # one modifies an existing type, so that type must already be declared
    # by the base or by an overlay merged earlier.  Otherwise the name is
    # misspelled, or an overlay is missing or merged in the wrong order.
    declared = {t.get('name') for t in base.get('types', [])}
    for t in overlay.get('types', []):
        if 'primitive' not in t and t.get('name') not in declared:
            raise ValueError(
                f"overlay modifies '{t.get('name')}', which is not "
                f"declared by the registry or by an earlier overlay")
    _merge_typed_array(base.setdefault('types', []), overlay.get('types', []))


# ---------------------------------------------------------------------------
# UUID helpers
# ---------------------------------------------------------------------------

def uuid_to_guid_init(uuid_str):
    """Convert UUID string to C GUID initializer components."""
    parts = uuid_str.split('-')
    data1 = int(parts[0], 16)
    data2 = int(parts[1], 16)
    data3 = int(parts[2], 16)
    data4_hex = parts[3] + parts[4]
    data4 = [int(data4_hex[i:i+2], 16) for i in range(0, 16, 2)]
    return data1, data2, data3, data4


# ---------------------------------------------------------------------------
# Count expression helper
# ---------------------------------------------------------------------------

_INEXPRESSIBLE_RE = re.compile(r'^_Inexpressible_\((.+)\)$')

# An identifier NOT reached through '->' or '.' (those name a member of
# something already resolved, not a sibling).
_COUNT_IDENT_RE = re.compile(r'(?<![\w.])(?<!->)([A-Za-z_]\w*)')


def parse_count_expr(count_str):
    """Parse a count/size string, unwrapping ``_Inexpressible_(...)``.

    Returns the inner expression string (suitable for emission as C), or
    ``None`` if the field is unsized (quoted ``_Inexpressible_`` form or a
    bare ``_SAL_``-style annotation we cannot interpret).
    """
    m = _INEXPRESSIBLE_RE.match(count_str)
    if m:
        inner = m.group(1)
        if inner.startswith('"'):
            return None
        return inner
    if count_str.startswith('_'):
        return None
    return count_str


# ---------------------------------------------------------------------------
# Field parsing
# ---------------------------------------------------------------------------

def _strip_type_prefix(name):
    """Strip C 'struct ', 'union ', 'enum ' prefix from a type name."""
    for prefix in ('struct ', 'union ', 'enum '):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def _parse_field(raw, parent_name=None, index=0):
    """Parse a raw JSON field/param dict into an NptField."""
    type_val = raw.get('type', 'void')
    inline_type = None
    type_name = None

    if isinstance(type_val, dict):
        # Anonymous inline type
        inline_type = type_val
        type_name = None  # will be resolved to synthetic type
    else:
        type_name = _strip_type_prefix(type_val)

    return NptField(
        name=raw.get('name'),
        type_name=type_name or '',
        inline_type=inline_type,
        indirection=raw.get('indirection', 0),
        const=raw.get('const', False),
        count=raw.get('count'),
        count_output=raw.get('count_output'),
        bitwidth=raw.get('bitwidth'),
        condition=raw.get('condition'),
        storage_member=raw.get('storage_member'),
        host_address=bool(raw.get('host_address', False)),
        failure_output=bool(raw.get('failure_output', False)),
        slot_range=raw.get('slot_range'),
        range=raw.get('range'),
        required_objects=raw.get('required_objects'),
        cpu_descriptor=raw.get('cpu_descriptor'),
        value=raw.get('value'),
        handle=raw.get('handle'),
        input=raw.get('input', True),
        output=raw.get('output', False),
        optional=raw.get('optional', False),
    )


def _parse_method(raw, index):
    """Parse a raw JSON method dict into an NptMethod."""
    params = []
    for i, p in enumerate(raw.get('params', [])):
        params.append(_parse_field(p, parent_name=raw.get('name'), index=i))

    return NptMethod(
        name=raw['name'],
        return_type=raw.get('return'),
        params=params,
        wire_index=raw.get('index', index),
        id=raw.get('id'),
        return_indirection=int(raw.get('return_indirection', 0)),
        return_const=bool(raw.get('return_const', False)),
        skip_default=bool(raw.get('skip_default', False)),
        unsupported=bool(raw.get('unsupported', False)),
        force_sync=bool(raw.get('force_sync', False)),
        staged=(bool(raw['staged']) if 'staged' in raw else None),
        canonical=raw.get('canonical'),
    )


def presence_params(params):
    """The outputs a call's presence word covers, in parameter order (bit
    i names the i-th), or [] when the call carries no presence word.

    The word covers the outputs only the reply carries: output-only
    parameters other than output COM handles (a T ** handle already says
    whether it is wanted, by the id 0 or the count 0 it carries in the
    command).  A call has one when such an output can be left out of the
    window the guest sizes: one the API lets the caller leave NULL, or a
    counted array, whose room the guest reserves only for a non-NULL
    pointer.  On such a call it covers every output of that kind,
    optional or not, so the reply holds exactly the outputs the caller
    asked for.  An in/out parameter is not covered: its input says
    whether it is present.  tools/npt_testgen.py imports this rule."""
    covered = [p for p in params
               if p.output and not p.input
               and not (p.is_com_handle and p.indirection == 2)]
    if not any(p.optional or (p.count is not None and not p.is_fixed_array)
               for p in covered):
        return []
    return covered


def enforced_ranges(params):
    """The parameters of a call whose IDL range (`range`) a host decoder
    enforces, for a method of an interface that sets range_checks:
    {parameter name: [the siblings its bounds are written in terms of]}.

    A parameter the overlay gives a slot_range is checked by that
    instead, which is how the overlay corrects a range the IDL has wrong
    or adds what a range cannot say (a 'keep' sentinel).  A parameter
    another one's check reads -- one a range's bounds name, or a
    slot_range's 'start' or 'after' -- is bounded through that check and
    gets none of its own: PSSetConstantBuffers' StartSlot has the range
    0..SLOT_COUNT - 1, but NumBuffers' 0..SLOT_COUNT - StartSlot already
    keeps the run inside the table, and an empty run may start at its
    end.  tools/npt_testgen.py imports this rule."""
    names = {p.name for p in params}
    ranged = {}
    covered = set()
    for p in params:
        if p.slot_range:
            covered.update(p.slot_range[k] for k in ('start', 'after')
                           if k in p.slot_range)
        elif p.range:
            idents = []
            for bound in p.range.values():
                idents += _COUNT_IDENT_RE.findall(str(bound))
            refs = [n for n in dict.fromkeys(idents)
                    if n in names and n != p.name]
            ranged[p.name] = refs
            covered.update(refs)
    return {name: refs for name, refs in ranged.items()
            if name not in covered}


def bind_range_bound(bound, refs, bind):
    """A range's bound as C, each sibling parameter in `refs` replaced by
    bind(name)."""
    return _COUNT_IDENT_RE.sub(
        lambda m: bind(m.group(1)) if m.group(1) in refs else m.group(1),
        str(bound))


def canonical_default(method_name):
    """NptMethod.canonical for a method that returns a COM object and has
    no annotation: false for Create*/Open* (new objects by the COM naming
    convention), true otherwise (correct for new and existing objects).
    tools/npt_testgen.py repeats this rule; keep the two in step."""
    return not method_name.startswith(('Create', 'Open'))


# ---------------------------------------------------------------------------
# Type registry
# ---------------------------------------------------------------------------

class TypeRegistry:
    """
    Central registry of all Neptune protocol types.

    Call load() to parse JSON and overlays, then resolve() to link
    type references and compute vtable indices.
    """

    def __init__(self):
        self.source_files: list[str] = []  # original IDL source file names
        self.types: dict[str, NptType] = {}
        self.anonymous_types: list[NptType] = []  # inline anonymous types
        self.interfaces: list[NptType] = []
        self.functions: list[NptType] = []
        self.structs: list[NptType] = []
        self.enums: list[NptType] = []
        self.unions: list[NptType] = []
        self.consts: list[NptType] = []
        self.aliases: list[NptType] = []
        self._warnings: list[str] = []
        # Memoizes `is_dynamic_wire_size`: ~800 calls/codegen vs. ~471
        # distinct structs, so re-walks dominate without this.
        self._dynamic_wire_size_cache: dict[str, bool] = {}

    def warn(self, msg):
        self._warnings.append(msg)
        print(f"WARNING: {msg}", file=sys.stderr)

    def load(self, json_path, overlay_paths=None, interface_ids_path=None):
        """Load base JSON and apply overlays, then pin interface ids."""
        with open(json_path, 'r', encoding='utf-8') as f:
            base = json.load(f)

        self.source_files = base.get('source_files', [])
        self.version = base.get('version', 0)

        for overlay_path in (overlay_paths or []):
            with open(overlay_path, 'r', encoding='utf-8') as f:
                overlay = json.load(f)
            merge_overlay(base, overlay)

        self._build_from_json(base)

        if interface_ids_path is not None:
            self._load_interface_ids(interface_ids_path)

    def _load_interface_ids(self, path):
        """
        Load npt_interface_ids.json and pin each interface's wire-format
        id.  Enforces:
          - no duplicate ids (JSON keys are unique by parse, but we
            also reject non-integer keys);
          - no duplicate GUIDs in the file;
          - every registry interface has an entry whose name matches;
          - every non-retired entry in the file exists in the registry
            under the recorded name.  Retired entries keep their slot
            forever (protobuf field-number policy) and do not need a
            registry match.

        Any mismatch is an error (stderr + non-zero exit) so a missing
        pin cannot silently regress.  The error message tells the dev
        to run tools/npt_allocate_interface_id.py.
        """
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        # Canonicalise: int keys, lower-case GUIDs, validate shape.
        entries = {}        # id -> (guid_lower, name, retired_bool)
        guid_to_id = {}     # guid_lower -> id
        name_to_id = {}     # name -> id (non-retired only)
        for k, v in data.items():
            try:
                iid = int(k)
            except ValueError:
                sys.exit(f"error: {path}: key {k!r} is not an integer")
            if iid < 0:
                sys.exit(f"error: {path}: id {iid} is negative")
            if iid in entries:
                sys.exit(f"error: {path}: duplicate id {iid}")
            guid = v.get('guid', '').lower()
            name = v.get('name', '')
            retired = bool(v.get('retired', False))
            if not guid or not name:
                sys.exit(f"error: {path}: entry {iid} missing guid/name")
            if guid in guid_to_id and not retired:
                sys.exit(
                    f"error: {path}: guid {guid} appears on id {iid} and "
                    f"id {guid_to_id[guid]}")
            entries[iid] = (guid, name, retired)
            guid_to_id[guid] = iid
            if not retired:
                if name in name_to_id:
                    sys.exit(
                        f"error: {path}: non-retired name {name!r} appears "
                        f"on id {iid} and id {name_to_id[name]}")
                name_to_id[name] = iid

        # Pin each registry interface.
        missing = []
        for iface in self.types.values():
            if iface.category != Category.INTERFACE or not iface.uuid:
                continue
            guid = iface.uuid.lower()
            iid = guid_to_id.get(guid)
            if iid is None:
                missing.append(iface)
                continue
            _, pinned_name, retired = entries[iid]
            if retired:
                sys.exit(
                    f"error: {path}: interface {iface.name} (guid {guid}) "
                    f"maps to id {iid} which is marked retired; allocate a "
                    f"new id via tools/npt_allocate_interface_id.py")
            if pinned_name != iface.name:
                sys.exit(
                    f"error: {path}: id {iid} pins name {pinned_name!r} but "
                    f"the registry has {iface.name!r} for guid {guid}; "
                    f"rename drift -- update the pin or the registry")
            iface.interface_id = iid

        if missing:
            names = ', '.join(f"{t.name} ({t.uuid})" for t in missing)
            sys.exit(
                f"error: {path}: no pin for interfaces: {names}\n"
                f"       run: for each above,\n"
                f"         python3 tools/npt_allocate_interface_id.py "
                f"<name> <guid>")

        # Reverse check: every non-retired pin must correspond to a live
        # interface in the registry (catches a registry regen that dropped
        # an interface without marking it retired).
        live_guids = {
            iface.uuid.lower()
            for iface in self.types.values()
            if iface.category == Category.INTERFACE and iface.uuid
        }
        for iid, (guid, name, retired) in entries.items():
            if retired:
                continue
            if guid not in live_guids:
                sys.exit(
                    f"error: {path}: id {iid} ({name}, guid {guid}) is not "
                    f"present in the registry; mark the entry "
                    f"\"retired\": true if the interface has been dropped")

    def _categorize_primitive(self, prim, name=None):
        """Determine category from a primitive string."""
        if prim in PRIMITIVE_NAMES:
            # Only the primitive type itself (e.g. name='uint32_t') is PRIMITIVE.
            # An alias like name='UINT', primitive='uint32_t' is ALIAS.
            if name is None or name == prim:
                return Category.PRIMITIVE
            return Category.ALIAS
        if prim == 'enum':
            return Category.ENUM
        if prim == 'struct':
            return Category.STRUCT
        if prim == 'union':
            return Category.UNION
        if prim == 'interface':
            return Category.INTERFACE
        if prim == 'function':
            return Category.FUNCTION
        if prim == 'const':
            return Category.CONST
        # Anything else is an alias (e.g. UINT -> uint32_t, GUID -> struct)
        return Category.ALIAS

    def _build_from_json(self, data):
        """Parse all types from merged JSON data."""
        # First pass: create NptType objects
        for raw in data.get('types', []):
            name = raw.get('name')
            prim = raw.get('primitive', '')
            cat = self._categorize_primitive(prim, name)

            ntype = NptType(
                name=name,
                primitive=prim,
                category=cat,
                source=raw.get('source'),
            )

            if cat == Category.ALIAS:
                ntype.alias_target = prim
                ntype.pointer_sized = bool(raw.get('pointer_sized', False))

            elif cat == Category.ENUM:
                for i, f in enumerate(raw.get('fields', [])):
                    ntype.fields.append(_parse_field(f, parent_name=name, index=i))

            elif cat in (Category.STRUCT, Category.UNION):
                ntype.manual_codec = bool(raw.get('manual_codec', False))
                for i, f in enumerate(raw.get('fields', [])):
                    ntype.fields.append(_parse_field(f, parent_name=name, index=i))

            elif cat == Category.INTERFACE:
                ntype.parent_name = raw.get('parent')
                ntype.staged_methods = bool(raw.get('staged_methods', False))
                ntype.range_checks = bool(raw.get('range_checks', False))
                ntype.uuid = raw.get('uuid')
                for i, m in enumerate(raw.get('methods', [])):
                    ntype.methods.append(_parse_method(m, i))

            elif cat == Category.FUNCTION:
                ntype.return_type = raw.get('return')
                ntype.group = raw.get('group')
                ntype.id = raw.get('id')
                ntype.canonical = raw.get('canonical')
                for i, p in enumerate(raw.get('params', [])):
                    ntype.params.append(_parse_field(p, parent_name=name, index=i))

            elif cat == Category.CONST:
                ntype.value = raw.get('value')

            if name:
                self.types[name] = ntype

        # Add built-in IUnknown (not in JSON)
        if 'IUnknown' not in self.types:
            iunknown = NptType(
                name='IUnknown',
                primitive='interface',
                category=Category.INTERFACE,
                uuid='00000000-0000-0000-c000-000000000046',
                parent_name=None,
            )
            # IUnknown has 3 methods but we don't serialize them
            # (QueryInterface/AddRef/Release are handled by the runtime)
            iunknown.total_vtable_count = 3
            self.types['IUnknown'] = iunknown

        # Add built-in GUID if not present
        if 'GUID' not in self.types:
            guid_type = NptType(
                name='GUID',
                primitive='struct',
                category=Category.STRUCT,
            )
            self.types['GUID'] = guid_type

        # Add built-in POINT { LONG x; LONG y; } if not present
        if 'POINT' not in self.types:
            point_type = NptType(
                name='POINT',
                primitive='struct',
                category=Category.STRUCT,
            )
            point_type.fields = [
                NptField(name='x', type_name='LONG'),
                NptField(name='y', type_name='LONG'),
            ]
            self.types['POINT'] = point_type

        # Add built-in RECT { LONG left, top, right, bottom; } if not present
        if 'RECT' not in self.types:
            rect_type = NptType(
                name='RECT',
                primitive='struct',
                category=Category.STRUCT,
            )
            rect_type.fields = [
                NptField(name='left', type_name='LONG'),
                NptField(name='top', type_name='LONG'),
                NptField(name='right', type_name='LONG'),
                NptField(name='bottom', type_name='LONG'),
            ]
            self.types['RECT'] = rect_type

    def resolve(self):
        """Resolve type references, compute vtable indices, build category lists."""
        # Resolve anonymous inline types first
        self._resolve_anonymous_types()

        # Resolve field type references
        for ntype in self.types.values():
            for field in ntype.fields:
                self._resolve_field_type(field)
            for param in ntype.params:
                self._resolve_field_type(param)
            for method in ntype.methods:
                for param in method.params:
                    self._resolve_field_type(param)

        # Resolve interface parent references and compute vtable indices
        for ntype in self.types.values():
            if ntype.category == Category.INTERFACE:
                self._resolve_interface_chain(ntype)

        # Build category lists
        for ntype in self.types.values():
            if ntype.category == Category.INTERFACE:
                self.interfaces.append(ntype)
            elif ntype.category == Category.FUNCTION:
                if ntype.group is not None and ntype.id is not None:
                    self.functions.append(ntype)
            elif ntype.category == Category.STRUCT:
                self.structs.append(ntype)
            elif ntype.category == Category.ENUM:
                self.enums.append(ntype)
            elif ntype.category == Category.UNION:
                self.unions.append(ntype)
            elif ntype.category == Category.CONST:
                self.consts.append(ntype)
            elif ntype.category == Category.ALIAS:
                self.aliases.append(ntype)

        # Validate field constraints before code generation
        self._validate_fields()
        self._validate_cpu_descriptors()
        self._validate_canonical()
        self._validate_wire_methods()

        # Resolve size field dereference counts
        self._resolve_size_derefs()

        # Sort functions by group then id
        self.functions.sort(key=lambda f: (f.group, f.id))

    def _validate_fields(self):
        """Check for invalid field configurations that would produce broken code."""
        def check_field(field, context):
            if field.failure_output and not (
                    field.output and not field.input
                    and field.indirection == 1 and field.count is not None):
                raise ValueError(
                    f"failure_output on '{field.name}' in {context}: only "
                    f"an output-only counted buffer has elements a failed "
                    f"call's reply would leave out")
            # COM handle at indirection 1 with output flag is unsupported:
            # there's no caller slot to write back to.
            if (field.is_com_handle and field.indirection == 1
                    and field.output):
                raise ValueError(
                    f"degenerate output COM handle: '{field.name}' has "
                    f"indirection=1 with output=True in {context}; "
                    f"output COM handles must have indirection=2 (Foo**)")
            # Interface reference array without handle annotation would be
            # serialized as struct data instead of handle IDs.
            if (field.indirection >= 2 and field.count
                    and not field.is_handle and field.type_ref
                    and field.type_ref.category == Category.INTERFACE):
                raise ValueError(
                    f"interface reference array '{field.name}' "
                    f"(type={field.type_name}, "
                    f"indirection={field.indirection}) has count but no "
                    f"handle annotation in {context}; "
                    f"add handle='com' in the overlay")
            # storage_member names the vendor-declared member an overlay
            # union lays itself over.  That member is modelled as one of
            # the union's own arms, so codegen can reach every other arm
            # by reinterpreting its storage.
            if field.storage_member:
                if not (field.type_ref
                        and field.type_ref.category == Category.UNION):
                    raise ValueError(
                        f"storage_member='{field.storage_member}' on "
                        f"non-union field '{field.name}' in {context}; "
                        f"only an anonymous union can overlay a member")
                if not any(f.name == field.storage_member
                           for f in field.type_ref.fields):
                    raise ValueError(
                        f"storage_member='{field.storage_member}' in "
                        f"{context} names no arm of the union; the "
                        f"vendor-declared member must appear as an arm "
                        f"so its type and storage stay described")

        for ntype in self.types.values():
            ctx = ntype.name or '<anon>'
            if ntype.manual_codec and (
                    not ntype.name or ntype.is_anonymous
                    or ntype.category not in (Category.STRUCT, Category.UNION)):
                raise ValueError(
                    f"manual_codec on {ctx}: only a named struct or union "
                    f"can have a hand-written codec")
            for field in ntype.fields:
                check_field(field, ctx)
            for param in ntype.params:
                check_field(param, ctx)
            for field in ntype.fields:
                if field.slot_range:
                    raise ValueError(
                        f"slot_range on struct field '{field.name}' in "
                        f"{ctx}; only a method or function parameter "
                        f"can carry one")
            for method in ntype.methods:
                mctx = f'{ctx}.{method.name}'
                for param in method.params:
                    check_field(param, mctx)
                self._validate_slot_ranges(method.params, mctx)
                if ntype.range_checks:
                    self._resolve_range_checks(method.params, mctx)
            self._validate_slot_ranges(ntype.params, ctx)

    @staticmethod
    def is_host_address_type(ntype) -> bool:
        """A structure holding a host address (D3D12_CPU_DESCRIPTOR_HANDLE):
        a value the guest got from the host and hands back for the back
        end to dereference."""
        return (ntype is not None and ntype.category == Category.STRUCT
                and any(f.host_address for f in ntype.fields))

    def _validate_cpu_descriptors(self):
        """Every input that carries a host-address structure -- a call's
        parameter or a structure's member -- says, with cpu_descriptor,
        which heap type it must name and how many descriptors; the host
        decoder checks it before the back end dereferences it.  A use
        without one would reach the back end unchecked, so it is an
        error, as is the annotation anywhere else."""
        keys = {'heap', 'count', 'present_if', 'total_equals'}

        def check(field, context, params=None):
            where = f"'{field.name}' in {context}"
            ann = field.cpu_descriptor
            carries = self.is_host_address_type(field.type_ref)
            if not carries:
                # A pointer to structures that hold handles may say when
                # it must be present, and nothing else.
                holds = (field.indirection == 1 and field.type_ref
                         and field.type_ref.category == Category.STRUCT
                         and any(self.is_host_address_type(f.type_ref)
                                 for f in field.type_ref.fields))
                if ann and not (holds and isinstance(ann, dict)
                                and set(ann) == {'present_if'}):
                    raise ValueError(
                        f"cpu_descriptor on {where}, which is not a CPU "
                        f"descriptor handle; a pointer to structures "
                        f"holding one takes only present_if")
                return
            if params is not None and not field.input:
                if ann:
                    raise ValueError(
                        f"cpu_descriptor on output-only {where}")
                return
            if not isinstance(ann, dict) or 'heap' not in ann:
                raise ValueError(
                    f"{where} is a CPU descriptor handle the host passes "
                    f"to the back end: add cpu_descriptor with its 'heap' "
                    f"in the overlay")
            unknown = set(ann) - keys
            if unknown:
                raise ValueError(f"cpu_descriptor on {where}: unknown keys "
                                 f"{sorted(unknown)}")
            is_array = field.indirection == 1 and field.count is not None
            if field.indirection > 1 or (field.indirection == 0
                                          and field.count is not None):
                raise ValueError(f"cpu_descriptor on {where}: only a value, "
                                 f"a pointer to one, or a counted array")
            if 'present_if' in ann and field.indirection == 0:
                raise ValueError(f"cpu_descriptor on {where}: present_if "
                                 f"needs a pointer")
            if '_i' in ann.get('count', '') and not is_array:
                raise ValueError(f"cpu_descriptor on {where}: '_i' in a "
                                 f"count needs an array")
            if 'total_equals' in ann:
                other = next((p for p in (params or [])
                              if p.name == ann['total_equals']), None)
                if params is None or not is_array or other is None or \
                        not (other.cpu_descriptor and other.indirection == 1
                             and other.count is not None):
                    raise ValueError(
                        f"cpu_descriptor on {where}: total_equals names "
                        f"another CPU descriptor array parameter")

        for ntype in self.types.values():
            ctx = ntype.name or '<anon>'
            for field in ntype.fields:
                check(field, ctx)
            for param in ntype.params:
                check(param, ctx, ntype.params)
            for method in ntype.methods:
                for param in method.params:
                    check(param, f'{ctx}.{method.name}', method.params)

    def _validate_slot_ranges(self, params, context):
        """A slot_range sits on a by-value input scalar, names a 'limit',
        and its 'start', when given, is another by-value input scalar of
        the same call."""
        by_name = {p.name: p for p in params}
        for param in params:
            sr = param.slot_range
            if not sr:
                continue
            where = f"slot_range on '{param.name}' in {context}"
            unknown = set(sr) - {'limit', 'start', 'keep', 'after',
                                 'after_keep'}
            if unknown:
                raise ValueError(f"{where}: unknown keys {sorted(unknown)}")
            if 'limit' not in sr:
                raise ValueError(f"{where}: needs a 'limit'")
            if 'after' in sr and 'start' not in sr:
                raise ValueError(f"{where}: 'after' needs a 'start'")
            if 'after_keep' in sr and 'after' not in sr:
                raise ValueError(f"{where}: 'after_keep' needs an 'after'")
            for name in [param.name] + [sr[k] for k in ('start', 'after')
                                        if k in sr]:
                p = by_name.get(name)
                if p is None:
                    raise ValueError(f"{where}: no parameter '{name}'")
                if p.indirection or p.output or not p.input:
                    raise ValueError(
                        f"{where}: '{name}' must be a by-value input")
                # An overlay param whose name matches nothing is appended,
                # not merged, and arrives with no type: catch the typo
                # here instead of shipping a phantom wire field.
                if p.type_name not in ('UINT', 'UINT32'):
                    raise ValueError(
                        f"{where}: '{name}' has type '{p.type_name}', not "
                        f"UINT; a misspelt overlay name adds a phantom param")

    def _resolve_range_checks(self, params, context):
        """Mark the parameters whose IDL range the host decoder enforces
        (enforced_ranges).  Such a range has a bound, and it and every
        sibling its bounds name are by-value UINT inputs: the check
        compares them widened to 64 bits, so nothing in it can wrap."""
        by_name = {p.name: p for p in params}
        for name, refs in enforced_ranges(params).items():
            param = by_name[name]
            where = f"range on '{name}' in {context}"
            unknown = set(param.range) - {'min', 'max'}
            if unknown:
                raise ValueError(f"{where}: unknown keys {sorted(unknown)}")
            for n in [name] + refs:
                p = by_name[n]
                if (p.indirection or p.output or not p.input
                        or p.type_name not in ('UINT', 'UINT32')):
                    raise ValueError(
                        f"{where}: '{n}' must be a by-value UINT input "
                        f"for the host to check the range; give '{name}' "
                        f"a slot_range in the overlay instead")
            param.range_refs = refs

    def _validate_wire_methods(self):
        """Check what the cmd_type layout and the transport can express:
        an interface id fits 16 bits and a method's wire index 8 (see
        NPT_CMD_TYPE); a method returning a pointer is marked unsupported
        or skip_default, since the pointer cannot cross; and a method
        taking an event HANDLE is skip_default, since only an override
        can turn the app's handle into one the host can signal."""
        for iface in self.interfaces:
            if iface.interface_id > 0xFFFF:
                raise ValueError(
                    f"{iface.name}: interface id {iface.interface_id} does "
                    f"not fit the 16-bit cmd_type field")
            for m in iface.methods:
                if not 0 <= m.wire_index <= 0xFF:
                    raise ValueError(
                        f"{iface.name}::{m.name}: wire index {m.wire_index} "
                        f"does not fit the 8-bit cmd_type field")
                if (any(p.is_event_handle for p in m.params)
                        and not m.skip_default and not m.unsupported):
                    raise ValueError(
                        f"{iface.name}::{m.name} takes an event HANDLE: "
                        f"the app's handle means nothing to the host, so "
                        f"the guest must arm a host event in a hand-written "
                        f"override; mark it skip_default in the overlay")
                if (m.return_indirection and not m.unsupported
                        and not m.skip_default):
                    raise ValueError(
                        f"{iface.name}::{m.name} returns a pointer, which "
                        f"has no wire form: mark it unsupported or "
                        f"skip_default in the overlay")
                self._validate_presence(f'{iface.name}::{m.name}', m.params)
        for func in self.functions:
            self._validate_presence(func.name, func.params)

    @staticmethod
    def _validate_presence(context, params):
        """A call's presence word (presence_params) is one uint32_t, and a
        covered output the caller left out reaches the back end as NULL
        when optional: no other parameter may take its count from it, or
        the host would read the count through that NULL."""
        covered = presence_params(params)
        if len(covered) > 32:
            raise ValueError(
                f"{context}: {len(covered)} outputs need a presence bit; "
                f"the presence word holds 32")
        names = {p.name for p in covered if p.optional}
        for p in params:
            for count in (p.count, p.count_output):
                if not isinstance(count, str):
                    continue
                refs = set(_COUNT_IDENT_RE.findall(count)) & names
                if refs:
                    raise ValueError(
                        f"{context}: {p.name} takes its count from the "
                        f"optional output {sorted(refs)[0]}, which the "
                        f"host passes on as NULL when the caller leaves "
                        f"it out")

    def _validate_canonical(self):
        """Resolve NptMethod.canonical for every method that returns a COM
        object (an output COM handle, T **) and check the annotations.

        The overlay names only exceptions; everything else takes the
        default (canonical_default):
          - a method whose name starts with Create or Open returns a new
            object (the COM naming convention) and defaults to false;
          - any other method defaults to true, which is correct for a new
            object and for one the guest already holds, so a method added
            later without thought costs at most a round trip, never a
            duplicate wrapper.
        An annotation may also state the default explicitly.  Top-level
        functions create the root objects (factory, device) and are always
        false; they take no annotation.  After this pass canonical is
        False, True or 'memo' on every method with an output COM handle
        and None elsewhere."""
        def is_output_com_handle(p):
            return (p.is_com_handle and p.indirection == 2
                    and p.output and not p.input)

        for func in self.functions:
            if func.canonical is not None:
                raise ValueError(
                    f"canonical on top-level function {func.name}: a "
                    f"top-level function creates a root object and is "
                    f"never canonical; drop the annotation")
            if any(is_output_com_handle(p) for p in func.params):
                func.canonical = False

        for iface in self.types.values():
            if iface.category != Category.INTERFACE:
                continue
            for method in iface.methods:
                context = f'{iface.name}::{method.name}'
                params = method.params
                outs = [p for p in params if is_output_com_handle(p)]
                explicit = method.canonical
                if not outs:
                    if explicit is not None:
                        raise ValueError(
                            f"canonical on {context}, which returns no COM "
                            f"object; the annotation applies only to "
                            f"methods with an output COM handle")
                    continue
                default = canonical_default(method.name)
                if explicit is None:
                    method.canonical = default
                elif explicit not in (True, False, 'memo'):
                    raise ValueError(
                        f"canonical={explicit!r} on {context}: expected "
                        f"false, true or \"memo\"")
                canonical = method.canonical
                if canonical is False:
                    continue
                # A canonical reply carries one ref per output slot; a
                # void ** output takes its interface from the REFIID input
                # paired with it by position.
                voids = [p for p in outs if p.type_name in ('void', 'VOID')]
                riids = [p for p in params
                         if p.input and p.type_name == 'IID']
                if len(riids) < len(voids):
                    raise ValueError(
                        f"canonical {context}: a void ** output has no "
                        f"REFIID input to name its interface")
                if canonical != 'memo':
                    continue
                if method.return_type not in (None, 'void', 'HRESULT'):
                    raise ValueError(
                        f"canonical=\"memo\" on {context}: a memoized "
                        f"getter returns void or an HRESULT, since a memo "
                        f"hit answers S_OK")
                if len(outs) != 1 or outs[0].count is not None:
                    raise ValueError(
                        f"canonical=\"memo\" on {context}: a memoized "
                        f"getter returns exactly one object, not an array")
                if any(p.output and not is_output_com_handle(p)
                       for p in params):
                    raise ValueError(
                        f"canonical=\"memo\" on {context}: a memoized "
                        f"getter has no output besides the object")
                if any(p.input and p.type_name != 'IID' for p in params):
                    raise ValueError(
                        f"canonical=\"memo\" on {context}: a memoized "
                        f"getter takes no input but a REFIID, since the "
                        f"memo is keyed by (method, IID) alone")

    def _resolve_size_derefs(self):
        """For fields with string size references, compute how many
        dereferences are needed to get the count value.
        A size field at indirection 0 needs 0 derefs (val->Count).
        A size field at indirection 1 needs 1 deref (*val->pCount).
        Stores the result as field._size_deref and field._size_output_deref.
        Also computes field._size_optional / _size_output_optional, set when
        the count field is itself a nullable pointer (e.g. PSGetShader's
        pNumClassInstances) so the codegen guards `*pCount` against NULL."""
        def resolve_fields(fields):
            field_map = {}
            # First pass: collect all accessible field names + their indirection
            # and optionality (anonymous inner fields are accessed through parent)
            def collect(flist):
                for f in flist:
                    if f.name:
                        field_map[f.name] = (f.indirection, f.optional)
                    if f.name is None and f.type_ref and \
                            f.type_ref.category in (Category.STRUCT, Category.UNION):
                        collect(f.type_ref.fields)
            collect(fields)

            # Second pass: set deref counts
            # -1 means "not a sibling field — don't prefix" (global constant)
            def _resolve_count_str(s):
                """Check if a count string references known fields.
                Returns (max_deref, any_optional_deref) where any_optional_deref
                is True iff any pointer-deref term targets an optional field.
                Returns (-1, False) if not all terms resolve to fields."""
                parsed = parse_count_expr(s)
                if parsed is None:
                    return -1, False
                # Split on '*' for multiplication terms
                terms = [t.strip() for t in parsed.split('*')]
                max_deref = 0
                any_optional = False
                for term in terms:
                    if term.isdigit() or term.startswith('sizeof('):
                        continue
                    base = term.split('->')[0] if '->' in term else term
                    if base in field_map:
                        ind, opt = field_map[base]
                        if ind > 1:
                            raise ValueError(
                                f"count field '{base}' has indirection "
                                f"{ind} (expected 0 or 1)")
                        max_deref = max(max_deref, ind)
                        if ind >= 1 and opt:
                            any_optional = True
                    else:
                        return -1, False  # unknown term
                return max_deref, any_optional

            def _count_expr_template(s):
                """Bind a count that is a C expression to its siblings.

                A count is normally a bare field reference, which
                _resolve_count_str resolves on its own.  Where the element
                count is not expressible that way -- D3D12
                OMSetRenderTargets marshals one descriptor when
                RTsSingleHandleToDescriptorRange says the handle starts a
                contiguous range, else NumRenderTargetDescriptors of them
                -- the count is a C expression over siblings instead.

                Returns the expression with every sibling reference
                replaced by '{prefix}<derefs><name>', for the codegen to
                bind to whatever accessor is in scope (nothing for a
                command parameter, 'args->' inside a decoded command,
                'val->' inside a struct).  Identifiers naming no sibling
                are global constants and stay untouched.  Returns None
                when the expression references no sibling at all, leaving
                such counts to the bare-reference path."""
                parsed = parse_count_expr(s)
                if parsed is None:
                    return None
                seen = False

                def bind(m):
                    nonlocal seen
                    name = m.group(1)
                    if name not in field_map:
                        return name
                    ind, _opt = field_map[name]
                    if ind > 1:
                        raise ValueError(
                            f"count field '{name}' has indirection {ind} "
                            f"(expected 0 or 1)")
                    seen = True
                    return '*' * ind + '{prefix}' + name

                bound = _COUNT_IDENT_RE.sub(bind, parsed)
                return bound if seen else None

            def set_derefs(flist):
                for f in flist:
                    if isinstance(f.count, str):
                        f._size_deref, f._size_optional = \
                            _resolve_count_str(f.count)
                        if f._size_deref < 0:
                            f._size_expr = _count_expr_template(f.count)
                    if f.count_output:
                        if f.count_output in field_map:
                            ind, opt = field_map[f.count_output]
                            f._size_output_deref = ind
                            f._size_output_optional = ind >= 1 and opt
                    # Recurse into anonymous inner types
                    if f.name is None and f.type_ref and \
                            f.type_ref.category in (Category.STRUCT, Category.UNION):
                        set_derefs(f.type_ref.fields)
            set_derefs(fields)

        anon_names = {t.name for t in self.anonymous_types if t.name}
        for ntype in self.types.values():
            # Skip anonymous types — handled by recursion from parent
            if ntype.name in anon_names:
                continue
            if ntype.fields:
                resolve_fields(ntype.fields)
            if ntype.params:
                resolve_fields(ntype.params)
            for method in ntype.methods:
                if method.params:
                    resolve_fields(method.params)

    def _resolve_anonymous_types(self):
        """Create synthetic named types for anonymous inline type definitions."""
        # Process struct/union fields that have inline type dicts
        types_to_add = {}

        def process_fields(fields, parent_name):
            for i, field in enumerate(fields):
                if field.inline_type is not None:
                    synth_name = f'{parent_name}__anon_{i}'
                    prim = field.inline_type.get('primitive', 'struct')
                    cat = self._categorize_primitive(prim)
                    synth_type = NptType(
                        name=synth_name,
                        primitive=prim,
                        category=cat,
                    )
                    for j, f in enumerate(field.inline_type.get('fields', [])):
                        synth_type.fields.append(
                            _parse_field(f, parent_name=synth_name, index=j))
                    synth_type.is_anonymous = True
                    types_to_add[synth_name] = synth_type
                    self.anonymous_types.append(synth_type)
                    field.type_name = synth_name
                    field.inline_type = None

                    # Recurse into the synthetic type's fields
                    process_fields(synth_type.fields, synth_name)

        for ntype in list(self.types.values()):
            if ntype.category in (Category.STRUCT, Category.UNION) and ntype.name:
                process_fields(ntype.fields, ntype.name)

        self.types.update(types_to_add)

    # Types that are valid C primitives or known non-serializable — they
    # don't need registry entries and should not trigger warnings.
    _KNOWN_UNRESOLVED = (PRIMITIVE_NAMES | STRING_TYPES | WSTRING_TYPES |
                         NON_SERIALIZABLE_TYPES | {'wchar_t'})

    def _resolve_field_type(self, field):
        """Resolve a field's type_name to an NptType reference."""
        if not field.type_name:
            return
        field.type_ref = self.types.get(field.type_name)
        if field.type_ref is None and field.type_name not in self._KNOWN_UNRESOLVED:
            self.warn(f"Unresolved type reference: '{field.type_name}'")

    def _resolve_interface_chain(self, ntype):
        """Resolve parent chain and compute vtable indices for an interface."""
        if ntype.total_vtable_count > 0:
            return  # already resolved (or IUnknown)

        if ntype.parent_name:
            parent = self.types.get(ntype.parent_name)
            if parent:
                ntype.parent = parent
                if parent.category == Category.INTERFACE:
                    self._resolve_interface_chain(parent)
                    ntype.vtable_base = parent.total_vtable_count
                else:
                    self.warn(
                        f"Interface {ntype.name}: parent '{ntype.parent_name}' "
                        f"is {parent.category.name}, not INTERFACE")
            else:
                self.warn(f"Interface {ntype.name}: parent '{ntype.parent_name}' not found")
        # else: no parent (IUnknown itself), vtable_base stays 0

        # Assign vtable indices to methods
        for i, method in enumerate(ntype.methods):
            if method.id is not None:
                method.vtable_index = method.id
            else:
                method.vtable_index = ntype.vtable_base + i

        ntype.total_vtable_count = ntype.vtable_base + len(ntype.methods)

        # Compute family: walk up the parent chain as long as successive
        # parents share the same name base (i.e. they're version bumps of
        # the same interface, like ID3D11Device -> ID3D11Device1 -> ...).
        # Stop when the parent has a fundamentally different name.
        def _name_base(name):
            return re.sub(r'\d+$', '', name)
        root = ntype
        while (root.parent is not None and root.parent.name != 'IUnknown'
               and _name_base(root.parent.name) == _name_base(root.name)):
            root = root.parent
        ntype.family = root.name.lower()

    def get_type(self, name):
        """Look up a type by name, returns None if not found."""
        return self.types.get(name)

    def resolve_alias_chain(self, type_name):
        """Follow alias chain to the base primitive type name."""
        visited = set()
        current = type_name
        while current and current not in visited:
            visited.add(current)
            ntype = self.types.get(current)
            if ntype is None:
                return current
            if ntype.category == Category.ALIAS and ntype.alias_target:
                current = ntype.alias_target
            else:
                return current
        return current

    def is_string_type(self, field):
        """Check if a field is a null-terminated string (CHAR/char with indirection 1)."""
        if field.indirection != 1 or field.count is not None:
            return False
        # Check the field's own type name and one level of alias
        if field.type_name in STRING_TYPES:
            return True
        ntype = self.types.get(field.type_name)
        if ntype and ntype.category == Category.ALIAS and ntype.alias_target in STRING_TYPES:
            return True
        return False

    def is_wstring_type(self, field):
        """Check if a field is a null-terminated wide string (WCHAR with indirection 1)."""
        if field.indirection != 1 or field.count is not None:
            return False
        if field.type_name in WSTRING_TYPES:
            return True
        ntype = self.types.get(field.type_name)
        if ntype and ntype.category == Category.ALIAS and ntype.alias_target in WSTRING_TYPES:
            return True
        return False

    def is_interface_type(self, type_name):
        """Check if a type name refers to an interface."""
        ntype = self.types.get(type_name)
        return ntype is not None and ntype.category == Category.INTERFACE

    def is_dynamic_wire_size(self, type_name):
        """
        True iff a value of ``type_name`` has runtime-unbounded packed wire
        size — i.e., ``sizeof(type_name)`` is *not* a sound upper bound on
        how many bytes the encoder will write.

        Used when sizing a reply slot before the host has filled the data:
        for ``DYNAMIC`` types the guest cannot reserve a meaningful slot
        size in advance, so the codegen refuses to emit a working reply
        path for methods whose reply contains a ``DYNAMIC`` type.

        Returns False for primitives, enums, handles, interfaces, and
        struct/union types whose fields are all statically bounded
        (including discriminated unions — the largest variant fits in
        ``sizeof(T)``).

        Returns True when any reachable field is:
          - a null-terminated string/wstring (runtime strlen);
          - a blob (void* with runtime byte count);
          - a runtime-counted array (count is a sibling field);
          - a simple pointer to a DYNAMIC type (catches linked-list heads);
          - a fixed array whose element type is DYNAMIC.

        Self-referential types (a chain pointer back into the same struct)
        are treated as DYNAMIC — the chain depth is a runtime property.
        """
        return self._is_dynamic_wire_size(type_name, set())

    def _is_dynamic_wire_size(self, type_name, visited):
        if type_name is None or type_name in PRIMITIVE_NAMES:
            return False
        if type_name in visited:
            # Self-reference reached via a pointer chain → unbounded depth.
            # Don't cache: this is a property of the current walk, not of
            # `type_name` in isolation.
            return True
        cached = self._dynamic_wire_size_cache.get(type_name)
        if cached is not None:
            return cached
        ntype = self.types.get(type_name)
        if ntype is None:
            return False
        if ntype.category == Category.ALIAS:
            result = self._is_dynamic_wire_size(ntype.alias_target, visited)
        elif ntype.category in (Category.PRIMITIVE, Category.ENUM,
                                Category.INTERFACE, Category.CONST,
                                Category.FUNCTION):
            result = False
        elif ntype.category not in (Category.STRUCT, Category.UNION):
            result = False
        elif ntype.manual_codec:
            result = True
        else:
            next_visited = visited | {type_name}
            result = any(self._field_makes_dynamic(f, next_visited)
                         for f in ntype.fields)
        self._dynamic_wire_size_cache[type_name] = result
        return result

    def _field_makes_dynamic(self, field, visited):
        # Bitfields encode as a fixed uint32_t — FIXED.
        if field.bitwidth is not None:
            return False
        # Handles are a single uint64_t object id — FIXED.
        if field.is_handle:
            return False
        # Strings (no count) have runtime length.
        if self.is_string_type(field) or self.is_wstring_type(field):
            return True
        # Blob (void* with byte count): runtime length.
        if field.is_blob:
            return True
        # Non-serializable bare types — should not appear in a reply path,
        # but if they do they're definitely not FIXED.  Conservatively dynamic.
        if (field.type_name in NON_SERIALIZABLE_TYPES
                and not field.is_handle
                and not (field.indirection >= 1 and field.count is not None)):
            return True
        # Value field (no indirection): recurse into the pointee type.
        if field.indirection == 0:
            inner_name = field.type_name
            # Anonymous inline struct/union: walk type_ref.fields directly.
            if (field.name is None and field.type_ref is not None
                    and field.type_ref.is_anonymous
                    and field.type_ref.category in (Category.STRUCT,
                                                    Category.UNION)):
                return any(self._field_makes_dynamic(f, visited)
                           for f in field.type_ref.fields)
            return self._is_dynamic_wire_size(inner_name, visited)
        # Interface pointers encode as a single uint64_t — FIXED.
        if self.is_interface_type(field.type_name):
            return False
        # Arrays.
        if field.count is not None:
            if not field.is_fixed_array:
                # Runtime-counted array: unbounded length.
                return True
            # Fixed-count array: dynamic only if elements are dynamic.
            return self._is_dynamic_wire_size(field.type_name, visited)
        # Simple pointer (no count) to a known type.
        if field.indirection == 1:
            return self._is_dynamic_wire_size(field.type_name, visited)
        # T** without count: shouldn't normally appear; treat as dynamic.
        return True

    def field_wire_size_known(self, field):
        """
        Check if a field's wire size can be determined at code generation time.
        Returns True if the field can be encoded, False if it's unsized.
        """
        if field.is_handle:
            return True  # handles are always uint64_t
        # Non-serializable types (void, opaque OS types) — only sized when
        # used as a blob (pointer with explicit byte count)
        if field.type_name in NON_SERIALIZABLE_TYPES:
            return field.indirection >= 1 and field.count is not None
        if field.indirection == 0:
            return True  # value types have known size
        if field.count is not None:
            if isinstance(field.count, str) and parse_count_expr(field.count) is None:
                return False
            # Double pointers with a count are arrays of pointers — the
            # inner pointed-to data may have unknown size
            if field.indirection >= 2 and not field.is_handle:
                # String arrays (WCHAR** with count) are handled specially
                if field.type_name in STRING_TYPES or field.type_name in WSTRING_TYPES:
                    return True
                t = self.types.get(field.type_name)
                if t and t.category == Category.ALIAS and \
                        t.alias_target in (STRING_TYPES | WSTRING_TYPES):
                    return True
                # T**+count where T is a struct/union: array of N pointers,
                # each dereferenced to one inner struct (wire = array_count
                # + N×sizeof(T)).  Used e.g. by ppGeometryDescs.
                if t and t.category in (Category.STRUCT, Category.UNION):
                    return True
                return False
            return True  # explicit size
        if self.is_string_type(field) or self.is_wstring_type(field):
            return True  # implicit strlen/wcslen
        if self.is_interface_type(field.type_name):
            return True  # interface pointer = COM handle
        if field.indirection == 1 and field.type_name != 'void':
            # Pointer to a known type without explicit size = simple pointer
            # (encodes as presence flag + single value)
            ntype = self.types.get(field.type_name)
            if ntype and ntype.category in (
                Category.PRIMITIVE, Category.ALIAS, Category.ENUM,
                Category.STRUCT, Category.UNION,
            ):
                return True
        if field.indirection >= 1:
            return False  # void* without size, or double ptr without handle
        return True

