#!/usr/bin/env python3

# Copyright 2026 Turing Software LLC
# SPDX-License-Identifier: Apache-2.0

"""
Neptune protocol code generation logic.

Generates C code strings for sizeof/encode/decode of every field type.
Used by the Mako templates via the Gen object.
"""

from typing import Optional

from npt_registry import (
    TypeRegistry, NptField, NptMethod,
    Category, PRIMITIVE_WIRE_SIZES, PRIMITIVE_NAMES,
    STRING_TYPES, WSTRING_TYPES,
    parse_count_expr, presence_params, bind_range_bound,
)


# Abort lines emitted when a field cannot be serialized.  Sizeof returns 0
# (the encoded stream has no runtime marker); encode/decode set a fatal flag
# on the stream for the unsized case — the peer needs to observe the error.
_NON_SERIALIZABLE_RETURN = {
    'sizeof': ['return 0;'],
    'encode': ['return;'],
    'decode': ['return;'],
}
_UNSIZED_RETURN = {
    'sizeof': ['return 0;'],
    'encode': ['npt_cs_encoder_set_fatal(enc);', 'return;'],
    'decode': ['npt_cs_decoder_set_fatal(dec);', 'return;'],
}


class _ArmPrefix(str):
    """Accessor prefix for the arms of a storage-aliased anonymous union.

    Reads as the accessor string it wraps (``((U *)&val->pDesc)->``) and
    additionally carries ``sibling``, the accessor of the struct that
    encloses the union.  Conditions and count expressions name members
    of that enclosing struct rather than arms of the union, so they are
    resolved against ``sibling`` — carried here instead of recovered
    from the accessor text.
    """

    def __new__(cls, text, sibling):
        obj = super().__new__(cls, text)
        obj.sibling = sibling
        return obj


class Gen:
    """
    Core code generation helper.

    Passed to Mako templates as ``GEN``.  Provides methods that return
    C code snippets for sizeof/encode/decode of individual fields.
    """

    def __init__(self, registry: TypeRegistry, is_host: bool):
        self.reg = registry
        self.is_host = is_host
        self.is_guest = not is_host
        self._context = ''  # current struct/method name for warnings
        # Counted input arrays decoded so far in the command currently being
        # emitted, as (wire-count variable, count expression) pairs.
        self._counted_arrays: list = []
        # (field, C expression): inside encode_output_param, the count to
        # encode for that field in place of its count expression.
        self._count_override = None
        # The host decoder emitted an unconditional fatal return; nothing
        # after it in the same decode function can run.
        self._decode_ended = False
        # Presence bit of each output the current call's presence word
        # covers, by parameter name (begin_call).
        self._presence_bits: dict = {}
        # Decoders emitted that refuse a field outright (it has no wire
        # form and is required), counted for reply_decode_outputs.
        self._decode_refusals = 0
        # Guest: the room the caller gave each variable-length output of
        # the reply being decoded, as (variable, C declaration) by
        # parameter name (reply_capacity).
        self._reply_caps: dict = {}

    # ------------------------------------------------------------------
    # Presence of the outputs a caller asked for
    # ------------------------------------------------------------------

    def begin_call(self, params):
        """Start a method's or function's command and reply: note which
        outputs its presence word covers (npt_registry.presence_params)."""
        self._presence_bits = {p.name: i for i, p
                               in enumerate(presence_params(params))}
        return ''

    def has_presence(self) -> bool:
        """The current call carries a presence word."""
        return bool(self._presence_bits)

    def presence_mask(self) -> str:
        """Every bit the current call's presence word may set."""
        return f'0x{(1 << len(self._presence_bits)) - 1:x}u'

    def _presence_bit(self, field):
        bit = self._presence_bits.get(field.name)
        return None if bit is None else f'(1u << {bit})'

    def presence_encode(self, params) -> str:
        """Guest: the presence word, from the caller's NULL and non-NULL
        output pointers.  It leads the command body."""
        if not self._presence_bits:
            return ''
        terms = ' |\n'.join(
            f'            ({p.name} ? {self._presence_bit(p)} : 0u)'
            for p in params if p.name in self._presence_bits)
        return '\n'.join([
            '    {',
            '        /* Which outputs the caller asked for. */',
            '        const uint32_t _present =',
            f'{terms};',
            '        npt_encode_uint32_t(enc, &_present);',
            '    }',
        ])

    def presence_decode(self, prefix: str) -> str:
        """Host: read the presence word; a bit past the call's outputs is
        malformed."""
        if not self._presence_bits:
            return ''
        return '\n'.join([
            f'    npt_decode_uint32_t(dec, &{prefix}_present);',
            f'    if ({prefix}_present & ~{self.presence_mask()}) {{',
            f'        npt_cs_decoder_set_fatal(dec);',
            f'        return;',
            f'    }}',
        ])

    def if_present(self, field, code: str, prefix: str = '') -> str:
        """Wrap `code` in the condition under which the reply carries
        `field`: on the guest, the caller's pointer is not NULL; on the
        host, its presence bit is set.  An output the presence word does
        not cover is always carried."""
        bit = self._presence_bit(field)
        if bit is None or not code.strip():
            return code
        cond = (f'{prefix}_present & {bit}' if self.is_host
                else f'{field.name}')
        body = [f'    {l}' if l.strip() else l for l in code.split('\n')]
        return '\n'.join([f'    if ({cond}) {{', *body, '    }'])

    # ------------------------------------------------------------------
    # A reply the guest cannot use
    # ------------------------------------------------------------------

    @staticmethod
    def bool_returns(code: str) -> str:
        """Guest reply decoders return whether the caller's outputs are
        whole: every early return in an output's decode is a failure."""
        return code.replace('return;', 'return false;')

    def reply_unserializable(self, output_params,
                             canonical: bool = False):
        """The first output a reply cannot carry -- it has no wire form,
        the call requires it, and nothing makes it conditional -- or None.
        A call with one cannot succeed over the wire."""
        for p in output_params:
            self._decode_refusals = 0
            self.decode_output_param(p, '', canonical=canonical)
            if (self._decode_refusals and p.condition is None
                    and self._presence_bit(p) is None):
                return p
        return None

    @staticmethod
    def unserializable_ret(return_type, var: str = '*ret') -> str:
        """The value a call that cannot go over the wire answers, as the
        default thunk of an unsupported method does: E_NOTIMPL, or zero."""
        if return_type == 'HRESULT':
            return f'{var} = (HRESULT)0x80004001 /* E_NOTIMPL */;'
        return f'memset(&{var}, 0, sizeof({var}));'

    def reply_decode_outputs(self, output_params, return_type,
                             canonical: bool = False) -> str:
        """Guest: decode a reply's outputs into the caller's, then say
        whether they are whole.  They are not when any decode met a
        malformed reply: an early return, or a fault it only flagged (an
        array count that is not the one the call fixes, a read past the
        window), which leaves the decoder fatal.  A reply that cannot
        carry an output (reply_unserializable) fails as E_NOTIMPL."""
        bad = self.reply_unserializable(output_params, canonical)
        if bad is not None:
            lines = [f'    /* {bad.name} has no wire form: no reply can carry '
                     f'it, so the call fails. */']
            if self.has_return(return_type):
                lines.append('    if (ret) ' + self.unserializable_ret(
                    return_type, '*ret'))
            lines.append('    return false;')
            return '\n'.join(lines)
        self._reply_caps = {}
        parts = []
        for p in output_params:
            code = self.if_present(p, self.decode_output_param(
                p, '', canonical=canonical))
            parts.append(self.bool_returns(code))
        parts.append('    return !npt_cs_decoder_get_fatal(dec);')
        self._reply_caps = {}
        return '\n'.join(parts)

    def reply_caps(self, output_params, canonical: bool = False) -> list:
        """Guest: the room the caller gave each variable-length output
        of the call's reply (reply_capacity), as (variable, declaration)
        pairs in parameter order.  The call takes them before it sends
        the command, so they are the counts the caller passed, not the
        ones the reply writes back (an in/out size decodes ahead of its
        buffer), and passes them to the reply decoder, which writes no
        more into any buffer."""
        if self.reply_unserializable(output_params, canonical) is not None:
            return []
        self._reply_caps = {}
        for p in output_params:
            self.decode_output_param(p, '', canonical=canonical)
        caps = list(self._reply_caps.values())
        self._reply_caps = {}
        return caps

    def reply_capacity(self, field, acc: str) -> str:
        """Guest: the decoder argument holding how many elements (bytes,
        for a blob) the caller's buffer for `field` holds -- its count as
        the caller passed it (the in/out count, the size argument), or 0
        for a NULL buffer (reply_caps).  A reply carrying more fails the
        call without writing the buffer.  An output with no count has no
        room to bound and is refused."""
        cap = self._reply_caps.get(field.name)
        if cap is not None:
            return cap[0]
        count = self._get_count_expr(field, '')
        if count is None:
            raise ValueError(
                f'{self._context}: output {field.name} has a length only the '
                f'reply gives, so nothing bounds what the guest writes; give '
                f'it a count in the registry or mark the method unsupported')
        var = f'_cap_{field.name}'
        self._reply_caps[field.name] = (
            var, f'const uint64_t {var} = {acc} ? (uint64_t)({count}) : 0;')
        return var

    @staticmethod
    def _reply_cap_check(var: str, cap: str) -> list:
        """Guest: fail a reply whose count for an output passes the room
        the caller gave it (reply_capacity), before anything is written."""
        return [f'if ({var} > {cap}) {{',
                f'    npt_cs_decoder_set_fatal(dec); /* more than the caller\'s buffer holds */',
                f'    return;',
                f'}}']

    def require_reply_serializable(self, output_params,
                                   canonical: bool = False) -> str:
        """A method on the wire must have a reply that can carry its
        outputs: one that cannot is marked unsupported in the overlay,
        so that it has no command and its default thunk fails it without
        going to the host.  (A top-level function has no such mark and
        fails in its call instead, see call_unserializable.)"""
        bad = self.reply_unserializable(output_params, canonical)
        if bad is not None:
            raise ValueError(
                f'{self._context}: output {bad.name} has no wire form, so '
                f'no reply can carry it: mark the method unsupported in '
                f'the overlay')
        return ''

    def call_unserializable(self, params, return_type) -> str:
        """Guest: the body of a call whose reply cannot carry one of its
        outputs (reply_unserializable): it fails without going to the
        host, its outputs zeroed, as an unsupported method's default
        thunk does."""
        lines = [f'(void)ring;']
        lines += [f'(void){p.name};' for p in params]
        for p in params:
            if p.output and not p.input:
                lines.append(self._zero_output_handle(p)
                             if self.is_output_com_handle(p)
                             else self._zero_output(p))
        lines += ['static bool _logged;',
                  'if (!_logged) {',
                  '    _logged = true;',
                  f'    npt_log("{self._context}: an output has no wire form; '
                  f'failing the call");',
                  '}']
        if self.has_return(return_type):
            lines += [f'{return_type} _ret;',
                      self.unserializable_ret(return_type, '_ret'),
                      'return _ret;']
        return '\n'.join(f'    {l}' for l in lines if l)

    def _inout_snapshot_type(self, field) -> Optional[str]:
        """The type an in/out parameter's value is kept in across the call
        so a failed call can hand it back as the caller passed it, or None
        when it has no fixed size (an in/out buffer, see
        call_inout_snapshot)."""
        if not (field.input and field.output) or field.indirection != 1:
            return None
        if field.count is not None or field.is_com_handle:
            return None
        if field.type_name in ('void', 'VOID', ''):
            return None
        return field.type_name

    def call_inout_snapshot(self, params) -> str:
        """Guest: keep the value of each in/out parameter as the caller
        passed it, before the reply overwrites it, for call_failed.

        An in/out buffer (CheckFeatureSupport's data, a key exchange's) is
        not kept: it is the last output of its reply, so a reply that
        fails has either not reached it or failed in decoding it."""
        lines = []
        outputs = [p for p in params if p.output]
        for i, p in enumerate(outputs):
            if not (p.input and p.output):
                continue
            ty = self._inout_snapshot_type(p)
            if ty is None:
                if p.indirection >= 1 and i != len(outputs) - 1:
                    raise ValueError(
                        f'{self._context}: in/out buffer {p.name} is not '
                        f'the last output of the reply, so a reply failing '
                        f'after it would hand the caller the host\'s half')
                continue
            lines += [f'    {ty} _in_{p.name};  /* as the caller passed it */',
                      f'    memset(&_in_{p.name}, 0, sizeof(_in_{p.name}));',
                      f'    if ({p.name}) _in_{p.name} = *{p.name};']
        return '\n'.join(lines)

    def call_failed(self, params, return_type,
                    canonical: bool = False) -> str:
        """Guest: what a call does with a reply that is not whole, so the
        caller sees a failed call and no part of the reply.

        Each in/out parameter gets back the value the caller passed
        (call_inout_snapshot), and only then is each output-only one
        zeroed, sized by the counts the caller passed, not those the
        reply wrote.  An output COM handle of a canonical method is the
        client thunk's to build from the reply refs, which are zeroed; any
        other holds the id the guest minted for it, which is dropped, as
        the host releases what it registered under it when it cut the
        reply.  An HRESULT that is not already a failure becomes
        DXGI_ERROR_DRIVER_INTERNAL_ERROR; any other return value is
        zeroed."""
        lines = []
        for p in params:
            if self._inout_snapshot_type(p) is not None:
                lines.append(f'if ({p.name}) *{p.name} = _in_{p.name};')
        for p in params:
            if not p.output or p.input:
                continue
            if self.is_output_com_handle(p):
                if not canonical:
                    lines.append(self._zero_output_handle(p))
                continue
            lines.append(self._zero_output(p))
        if canonical:
            lines.append('memset(_refs, 0, sizeof(*_refs) * _ref_cap);')
        if return_type == 'HRESULT':
            lines.append('if ((HRESULT)_ret >= 0)')
            lines.append('    _ret = (HRESULT)0x887A0020 '
                         '/* DXGI_ERROR_DRIVER_INTERNAL_ERROR */;')
        elif self.has_return(return_type):
            lines.append('memset(&_ret, 0, sizeof(_ret));')
        return '\n'.join(f'            {l}' for l in lines if l)

    def _zero_output_handle(self, field) -> str:
        name = field.name
        count = self._get_count_expr(field, '')
        if count is not None:
            return (f'if ({name}) memset({name}, 0, '
                    f'sizeof(*{name}) * (size_t)({count}));')
        return f'if ({name}) *{name} = NULL;'

    def _zero_output(self, field) -> str:
        name = field.name
        count = self._get_count_expr(field, '')
        if field.indirection == 0:
            if field.is_fixed_array and count:
                return (f'if ({name}) memset({name}, 0, '
                        f'sizeof(*{name}) * (size_t)({count}));')
            return ''
        if field.indirection >= 2:
            return f'if ({name}) *{name} = NULL;'
        if field.type_name in ('void', 'VOID'):
            if count is None:
                return ''
            return f'if ({name}) memset({name}, 0, (size_t)({count}));'
        if count is not None:
            return (f'if ({name}) memset({name}, 0, '
                    f'sizeof(*{name}) * (size_t)({count}));')
        return f'if ({name}) memset({name}, 0, sizeof(*{name}));'

    # ------------------------------------------------------------------
    # Counted-array bounds checks
    # ------------------------------------------------------------------

    def begin_decode(self):
        """Start a decode function: a command's input parameters or a
        struct's fields."""
        self._counted_arrays = []
        self._decode_ended = False
        return ''

    def _count_var(self, field):
        """Wire-count variable for a counted array, registered for the
        bounds check emitted once every field has been decoded."""
        return f'_cnt_{field.name}'

    @staticmethod
    def _has_var(var):
        return f'_has{var}'

    def _register_counted_array(self, field, count_expr, exact=False):
        """Record a counted array for counted_array_checks and return its
        wire-count variable.  The decode sets the variable and, when the
        pointer arrived present, its `_has` flag.  `exact`: the array is
        the callee's output buffer, which it fills to the expression's
        length, so the guest must have sized it to exactly that."""
        var = self._count_var(field)
        self._counted_arrays.append((var, count_expr, exact, field.optional))
        return var

    def counted_array_decls(self, indent: int = 1) -> str:
        """Declare the variables of every counted array registered so far:
        the wire count, and whether the array arrived (1), arrived absent
        (0) or was never decoded because its union arm is inactive (-1).
        Emitted before the decode body, since a field may decode inside a
        union arm's condition."""
        ind = '    ' * indent
        return '\n'.join(f'{ind}uint64_t {var} = 0; int {self._has_var(var)} = -1;'
                         for var, _, _, _ in self._counted_arrays)

    def counted_array_checks(self, indent: int = 1,
                             in_struct: bool = False) -> str:
        """Bounds-check every counted array against the expression the
        callee will walk.

        The element count travels on the wire, but the callee walks as many
        elements as the count expression evaluates to, and that expression
        is built from other fields that the sender controls independently.
        A short array would be read, or as an output written, past its
        end.  The check runs once everything is decoded because the
        expression may name fields that decode later.  A present array
        with count 0 (the present-zero marker) is checked like any other;
        an absent one passes only when the array is optional or the count
        is 0.  A field whose union arm was not decoded is not checked.

        A command decoder stops at a failure.  A struct decoder only flags
        it and goes on, because the fields after it have been consumed
        already and its caller decodes on; the dispatcher will not run a
        command that decoded fatal."""
        if not self._counted_arrays or self._decode_ended:
            self._counted_arrays = []
            return ''
        ind = '    ' * indent
        lines = [f'{ind}/* A counted array must hold every element the callee'
                 f' walks. */']
        for var, expr, exact, optional in self._counted_arrays:
            op = '!=' if exact else '<'
            has = self._has_var(var)
            short = f'({has} > 0 && {var} {op} (uint64_t)({expr}))'
            if not optional:
                # A required array the sender left out cannot satisfy a
                # non-zero count; the callee would walk NULL.
                short += f' ||\n{ind}    ({has} == 0 && (uint64_t)({expr}) != 0)'
            cond = f'{ind}if ({short})'

            if in_struct:
                lines += [cond, f'{ind}    npt_cs_decoder_set_fatal(dec);']
            else:
                lines += [cond + ' {',
                          f'{ind}    npt_cs_decoder_set_fatal(dec);',
                          f'{ind}    return;',
                          f'{ind}}}']
        self._counted_arrays = []
        return '\n'.join(lines)

    def slot_range_checks_after(self, params, param, prefix: str,
                                indent: int = 1) -> str:
        """Reject a binding run that leaves the slot table the API fixes,
        emitted right after `param` -- the last of the run's parameters to
        decode -- so a forbidden run is refused before any array sized by
        it is allocated.

        A call such as PSSetConstantBuffers names a run of slots,
        [StartSlot, StartSlot + NumBuffers), in a table of a size the API
        fixes.  The D3D runtime refuses a run that leaves the table; the
        decoder applies the same limit before the call reaches the backend.
        The sum is taken in 64 bits: a 32-bit one wraps, and StartSlot
        0xFFFFFFFF with NumBuffers 2 would pass.  A count equal to the
        'keep' sentinel leaves the bindings alone and selects no slots.
        'after' names a parameter the run must not start below while it
        is non-empty (OMSetRenderTargetsAndUnorderedAccessViews: UAVs
        follow the render targets), unless that parameter equals
        'after_keep'."""
        if self._decode_ended:
            return ''
        order = {p.name: i for i, p in enumerate(params)}
        ind = '    ' * indent
        lines = []
        for p in params:
            sr = p.slot_range
            if not sr:
                continue
            deps = [p.name] + [sr[k] for k in ('start', 'after') if k in sr]
            if max(order[d] for d in deps) != order[param.name]:
                continue
            count = f'{prefix}{p.name}'
            run = f'(uint64_t){count}'
            if 'start' in sr:
                run = f'(uint64_t){prefix}{sr["start"]} + {run}'
            conds = [f'{run} > (uint64_t)({sr["limit"]})']
            if 'after' in sr:
                below = [f'{count} != 0',
                         f'(uint64_t){prefix}{sr["start"]} < '
                         f'(uint64_t){prefix}{sr["after"]}']
                if 'after_keep' in sr:
                    below.insert(1, f'{prefix}{sr["after"]} != '
                                    f'({sr["after_keep"]})')
                conds.append('(' + ' && '.join(below) + ')')
            cond = f' ||\n{ind}    '.join(conds)
            if len(conds) > 1:
                cond = f'({cond})'
            if 'keep' in sr:
                cond = f'{count} != ({sr["keep"]}) &&\n{ind}    {cond}'
            lines += [f'{ind}if ({cond}) {{',
                      f'{ind}    npt_cs_decoder_set_fatal(dec);',
                      f'{ind}    return;',
                      f'{ind}}}']
        if lines:
            lines.insert(0, f'{ind}/* A binding run must stay inside the slot'
                            f' table the API fixes. */')
        return '\n'.join(lines + self._range_checks_after(params, param,
                                                          prefix, ind))

    @staticmethod
    def _range_checks_after(params, param, prefix: str, ind: str) -> list:
        """Reject a parameter outside the range the IDL declares for it
        (NptField.range), where the host enforces that
        (npt_registry.enforced_ranges), emitted like a slot-range check:
        right after `param`, the last parameter the check reads.

        The parameter and the siblings its bounds name are widened to 64
        bits and compared signed (npt_range_excludes).  A bound such as
        SLOT_COUNT - StartSlot then goes negative past the table's end
        instead of wrapping, so it refuses exactly the runs a slot_range
        of that table would: NumBuffers > SLOT_COUNT - StartSlot is
        StartSlot + NumBuffers > SLOT_COUNT."""
        order = {p.name: i for i, p in enumerate(params)}
        call = 'npt_range_excludes('
        lines = []
        for p in params:
            if p.range_refs is None:
                continue
            deps = [p.name] + p.range_refs
            if max(order[d] for d in deps) != order[param.name]:
                continue
            bounds = []
            for key, absent in (('min', 'INT64_MIN'), ('max', 'INT64_MAX')):
                bound = absent
                if key in p.range:
                    bound = bind_range_bound(
                        p.range[key], p.range_refs,
                        lambda name: f'(int64_t){prefix}{name}')
                bounds.append(f'(int64_t)({bound})')
            pad = ' ' * len(f'if ({call}')
            lines += [f'{ind}if ({call}(int64_t){prefix}{p.name}, {bounds[0]},',
                      f'{ind}{pad}{bounds[1]})) {{',
                      f'{ind}    npt_cs_decoder_set_fatal(dec);',
                      f'{ind}    return;',
                      f'{ind}}}']
        if lines:
            lines.insert(0, f'{ind}/* A parameter must stay inside the range'
                            f' the API declares for it. */')
        return lines

    def decode_input_params(self, params, prefix: str,
                            canonical: bool = False) -> str:
        """Decode a command's input parameters, each slot-range check
        right after the parameters it reads."""
        out = []
        for p in params:
            out.append(self.decode_input_param(p, prefix, canonical=canonical))
            out.append(self.slot_range_checks_after(params, p, prefix))
        return '\n'.join(x for x in out if x)

    def decode_struct_body(self, ty, items, prefix: str) -> str:
        """Decode a struct's fields, stopping after one whose decoder
        unconditionally rejects the struct."""
        out = []
        for item in items:
            if isinstance(item, tuple):
                out.append(self.decode_bitfield(item[1], prefix))
                continue
            out.append(self.decode_field(item, prefix, alloc_temp=True))
            if ty.category == Category.STRUCT and self._ends_decode(item):
                self._decode_ended = True
                break
        return '\n'.join(out)

    def _ends_decode(self, field) -> bool:
        """The host decoder of `field` returns fatal unconditionally."""
        return (self.is_host and field.is_non_serializable
                and not field.optional and field.condition is None)

    def set_context(self, ctx: str):
        """Set the current context (struct/method name) for warning messages."""
        self._context = ctx

    # ------------------------------------------------------------------
    # Public API called from templates
    # ------------------------------------------------------------------

    def preprocess_struct_fields(self, fields):
        """
        Preprocess a struct's field list: tag bitfield members.
        Each bitfield is serialized as its own uint32_t on the wire
        (read/written via a temp variable to avoid taking its address).
        Returns a list of items where each is either an NptField or
        a tuple ('bitfield', name) for a bitfield member.
        """
        result = []
        for f in fields:
            if f.bitwidth is not None and f.name:
                result.append(('bitfield', f.name))
            else:
                result.append(f)
        return result

    def sizeof_bitfield(self, name, prefix, dst, indent=1):
        ind = '    ' * indent
        return f'{ind}{dst} += 4; /* bitfield {name} */'

    def encode_bitfield(self, name, prefix, indent=1):
        ind = '    ' * indent
        return '\n'.join([
            f'{ind}{{ uint32_t _tmp = {prefix}{name};',
            f'{ind}  npt_encode_uint32_t(enc, &_tmp); }}',
        ])

    def decode_bitfield(self, name, prefix, indent=1):
        ind = '    ' * indent
        return '\n'.join([
            f'{ind}{{ uint32_t _tmp;',
            f'{ind}  npt_decode_uint32_t(dec, &_tmp);',
            f'{ind}  {prefix}{name} = _tmp; }}',
        ])

    def sizeof_field(self, field: NptField, prefix: str, dst: str,
                     indent: int = 1, for_output: bool = False) -> str:
        """Generate sizeof statement(s) for a field. Returns C code.

        When ``for_output`` is True (reply sizing), simple pointers are
        assumed non-NULL because the host always allocates output storage.

        Anonymous unions (typically discriminator-tagged variants inside
        a struct, e.g. the inner union of ``D3D11_SHADER_RESOURCE_VIEW_DESC``)
        emit a runtime branch on the enclosing function's ``max_mode``
        parameter: in normal mode, walk each arm gated by its condition;
        in max-mode, take ``max`` over all arms regardless of the
        discriminator.  This lets reply sizing call
        ``npt_sizeof_T(NULL, 1)`` and get a sound upper bound for any
        active variant.
        """
        inner = self._anonymous_inner_fields(field)
        if inner is not None:
            if field.type_ref.category == Category.UNION:
                arm_prefix = self._anon_union_arm_prefix(field, prefix,
                                                         const=True)
                return self._sizeof_anon_union(inner, arm_prefix, dst, indent,
                                               for_output)
            return '\n'.join(self.sizeof_field(f, prefix, dst, indent,
                                               for_output) for f in inner)
        lines = self._sizeof_field_impl(field, prefix, dst, for_output)
        return self._wrap_condition(field, lines, prefix, indent)

    def _emit_max_mode_branches(self, items, prefix, dst, indent, for_output):
        """Emit an `if (max_mode) {max-of-arms} else {conditional-sum}`
        block for a list of fields that share memory (a top-level union,
        or an anonymous union inside a struct).

        Each arm is summed into a fresh local in max-mode (without its
        ``condition`` wrap) so the running max captures the largest
        variant; the normal-mode branch keeps the conditional wraps so
        only the active arm contributes."""
        ind = '    ' * indent
        lines = [f'{ind}if (max_mode) {{',
                 f'{ind}    size_t _arm_max = 0;']
        for item in items:
            if isinstance(item, tuple):
                lines.append(
                    f'{ind}    {{ size_t _arm = 4; /* bitfield {item[1]} */ '
                    f'if (_arm > _arm_max) _arm_max = _arm; }}')
                continue
            arm_lines = self._sizeof_field_impl(item, prefix, '_arm',
                                                for_output)
            lines.append(f'{ind}    {{ size_t _arm = 0;')
            for line in arm_lines:
                lines.append(f'{ind}        {line}')
            lines.append(f'{ind}        if (_arm > _arm_max) _arm_max = _arm; }}')
        lines.append(f'{ind}    {dst} += _arm_max;')
        lines.append(f'{ind}}} else {{')
        for item in items:
            if isinstance(item, tuple):
                lines.append(self.sizeof_bitfield(item[1], prefix, dst,
                                                  indent=indent + 1))
            else:
                lines.append(self.sizeof_field(item, prefix, dst,
                                                indent=indent + 1,
                                                for_output=for_output))
        lines.append(f'{ind}}}')
        return '\n'.join(lines)

    def _sizeof_anon_union(self, inner_fields, prefix, dst, indent,
                           for_output):
        return self._emit_max_mode_branches(inner_fields, prefix, dst,
                                            indent, for_output)

    def sizeof_struct_body(self, ty, processed, prefix, dst, indent=1):
        """Emit the body (between `size_t size = 0;` and `return size;`)
        of a per-type ``npt_sizeof_T`` function.

        Top-level unions go through the max-mode dispatch directly.
        Plain structs sum fields; any anonymous union inside picks up
        the same dispatch via ``_sizeof_anon_union``."""
        if ty.category == Category.UNION:
            return self._emit_max_mode_branches(processed, prefix, dst,
                                                 indent, False) + '\n'
        lines = []
        for item in processed:
            if isinstance(item, tuple):
                lines.append(self.sizeof_bitfield(item[1], prefix, dst,
                                                   indent=indent))
            else:
                lines.append(self.sizeof_field(item, prefix, dst,
                                                indent=indent))
        return '\n'.join(lines) + '\n'

    def encode_field(self, field: NptField, prefix: str,
                     indent: int = 1, for_output: bool = False) -> str:
        """Generate encode statement(s) for a field."""
        inner = self._anonymous_inner_fields(field)
        if inner is not None:
            arm_prefix = prefix
            if field.type_ref.category == Category.UNION:
                arm_prefix = self._anon_union_arm_prefix(field, prefix,
                                                         const=True)
            return '\n'.join(self.encode_field(f, arm_prefix, indent,
                                               for_output)
                             for f in inner)
        if field.host_address and self.is_guest:
            lines = self._encode_host_address(field, prefix)
        else:
            lines = self._encode_field_impl(field, prefix, for_output)
        return self._wrap_condition(field, lines, prefix, indent)

    def _check_host_address(self, field: NptField):
        if field.indirection or field.count or \
                self.reg.resolve_alias_chain(field.type_name) != 'uint64_t':
            raise ValueError(f'{self._context}: host_address field '
                             f'{field.name} must be a pointer-sized scalar')

    def _encode_host_address(self, field: NptField, prefix: str) -> list:
        """Guest encode of a host_address field: the consumer maps the
        guest's value back to the host's 64-bit address."""
        self._check_host_address(field)
        return ['{',
                f'    const uint64_t _wire = npt_guest_host_address_to_wire('
                f'(uint64_t)(uintptr_t){self._acc(field, prefix)});',
                '    npt_encode_uint64_t(enc, &_wire);',
                '}']

    def _decode_host_address(self, field: NptField, prefix: str) -> list:
        """Guest decode of a host_address field: the consumer maps the
        host's 64-bit address to a value the guest can hold."""
        self._check_host_address(field)
        return ['{',
                '    uint64_t _wire = 0;',
                '    npt_decode_uint64_t(dec, &_wire);',
                f'    {self._acc(field, prefix)} = ({field.type_name})(uintptr_t)'
                f'npt_guest_host_address_from_wire(_wire);',
                '}']

    def decode_field(self, field: NptField, prefix: str,
                     alloc_temp: bool = True, indent: int = 1,
                     inline_storage: bool = True,
                     is_param: bool = False) -> str:
        """Generate decode statement(s) for a field.

        ``inline_storage`` controls whether fixed-size arrays at indirection 0
        should be written into inline storage (struct fields) or allocated
        from the temp pool first (command args, where ``c_type`` produces a
        pointer instead).

        ``is_param`` marks a command parameter, as opposed to a field inside a
        struct being decoded from the same stream.  A parameter decoder may
        abandon the stream on a malformed value, because the command is
        already lost; a struct decoder may not, because the fields after it
        still have to be consumed to keep the stream aligned.
        """
        inner = self._anonymous_inner_fields(field)
        if inner is not None:
            arm_prefix = prefix
            if field.type_ref.category == Category.UNION:
                arm_prefix = self._anon_union_arm_prefix(field, prefix,
                                                         const=False)
            return '\n'.join(self.decode_field(f, arm_prefix, alloc_temp,
                                               indent, inline_storage,
                                               is_param)
                             for f in inner)
        if field.host_address and self.is_guest:
            lines = self._decode_host_address(field, prefix)
        else:
            lines = self._decode_field_impl(field, prefix, alloc_temp,
                                            inline_storage, is_param)
        return self._wrap_condition(field, lines, prefix, indent)

    def is_output_com_handle(self, field: NptField) -> bool:
        """
        Output-only COM handle: T ** (ID3D11Buffer **, void **, ...).

        Phase-1 refactor: these marshal as a guest-allocated uint64_t id
        in the COMMAND body (not the reply).  The host decodes the id,
        calls dxvk to obtain the real host pointer, and registers
        {guest_id -> host_ptr} in the object table.  The guest side
        treats the caller's output slot as a place to stash the
        allocated id (cast through uintptr_t) until the client thunk
        converts it to a real wrapper via npt_com_get_or_wrap.  This
        removes the reply round-trip that used to carry the host
        pointer back to the guest.
        """
        return (field.is_com_handle
                and field.indirection == 2
                and field.output
                and not field.input)

    def method_canonical(self, method):
        """The registry's `canonical` value for a method or function
        (False, True or 'memo'; None where nothing is returned)."""
        return getattr(method, 'canonical', None)

    def method_is_canonical(self, method) -> bool:
        """Whether the reply names the id each returned object is
        registered under (canonical=true or "memo").  Such a method
        always takes a reply; its output COM handles ride in it as
        struct npt_wire_object_ref, one per slot."""
        return self.method_canonical(method) in (True, 'memo')

    def method_always_sync(self, method) -> bool:
        """
        Whether the guest thunk must wait for a reply.

        Output COM handles are marshaled as guest-allocated ids in the
        command body, so they are not outputs for this decision: the id
        is minted guest-side, and a use of the new object that reaches
        the host before the Create has registered the id waits for the
        registration there (the host object table blocks such lookups on
        ring threads), so Create-then-Use is race-free without a round
        trip.  A failed Create leaves a failed-object record under the
        id; the first use surfaces it (deferred-fatal model).

        HRESULT-only returns are async-eligible under that same model.
        Other scalar returns (BOOL, UINT, ...) and struct returns need a
        sync reply to deliver the value.

        force_sync (registry annotation) is for methods whose HRESULT
        carries control-flow meaning rather than fatal-error semantics --
        enumeration terminators like EnumOutputs / EnumAdapters signal
        end-of-iteration with DXGI_ERROR_NOT_FOUND, and the deferred-fatal
        path would mask that into a fake S_OK and make the caller loop
        forever.

        A canonical method (registry `canonical` true or "memo") replies
        with the id each returned object is registered under, so it is
        sync whatever else it returns.
        """
        has_non_handle_output = any(
            p.output and not self.is_output_com_handle(p)
            for p in method.params)
        has_ret = self.has_return(method.return_type)
        has_sync_ret = has_ret and method.return_type != 'HRESULT'
        return (has_non_handle_output or has_sync_ret
                or getattr(method, 'force_sync', False)
                or self.method_is_canonical(method))

    def method_is_staged(self, iface, method) -> bool:
        """
        Whether the guest may hold the command in the calling thread's
        staging buffer (NptMethod.staged / NptType.staged_methods).  Never
        for a command that carries a reply or registers an output handle:
        a reply is waited for at once, and a Create's id must be
        registered before any thread can use it.
        """
        staged = (method.staged if method.staged is not None
                  else iface.staged_methods)
        if not staged or self.method_always_sync(method):
            return False
        return not any(self.is_output_com_handle(p) for p in method.params)

    def is_output_com_handle_array(self, field: NptField) -> bool:
        return self.is_output_com_handle(field) and field.count is not None

    def is_output_com_handle_single(self, field: NptField) -> bool:
        return self.is_output_com_handle(field) and field.count is None

    def sizeof_input_param(self, field: NptField, prefix: str, dst: str) -> str:
        """Sizeof for a command input parameter."""
        if self.is_output_com_handle(field):
            count_expr = self._get_count_expr(field, prefix)
            if count_expr:
                return (f'{dst} += sizeof(uint64_t) + ({prefix}{field.name} ? '
                        f'(size_t)({count_expr}) : 0) * sizeof(uint64_t);'
                        f'  /* {field.name}: array_count + N guest ids */')
            return f'{dst} += sizeof(uint64_t);  /* {field.name}: guest id */'
        if not field.input:
            return f'/* skip {prefix}{field.name} (output only) */'
        return self.sizeof_field(field, prefix, dst)

    def encode_input_param(self, field: NptField, prefix: str) -> str:
        """Encode a command input parameter."""
        if self.is_output_com_handle(field):
            count_expr = self._get_count_expr(field, prefix)
            ptype = field.type_name
            if count_expr:
                return '\n'.join([
                    f'if ({prefix}{field.name}) {{',
                    f'    const uint64_t _cnt_{field.name} = '
                    f'(uint64_t)({count_expr});',
                    f'    npt_encode_array_count(enc, _cnt_{field.name});',
                    f'    for (uint64_t _i = 0; _i < _cnt_{field.name}; '
                    f'_i++) {{',
                    f'        const uint64_t _gid = npt_com_allocate_next_id();',
                    f'        {prefix}{field.name}[_i] = '
                    f'({ptype} *)(uintptr_t)_gid;',
                    f'        npt_encode_uint64_t(enc, &_gid);',
                    f'    }}',
                    f'}} else {{',
                    f'    npt_encode_array_count(enc, 0);',
                    f'}}',
                ])
            return '\n'.join([
                f'{{',
                f'    uint64_t _gid_{field.name} = 0;',
                f'    if ({prefix}{field.name}) {{',
                f'        _gid_{field.name} = npt_com_allocate_next_id();',
                f'        *{prefix}{field.name} = '
                f'({ptype} *)(uintptr_t)_gid_{field.name};',
                f'    }}',
                f'    npt_encode_uint64_t(enc, &_gid_{field.name});',
                f'}}',
            ])
        if not field.input:
            return f'/* skip {prefix}{field.name} (output only) */'
        return self.encode_field(field, prefix)

    def decode_input_param(self, field: NptField, prefix: str,
                           indent: int = 1, canonical: bool = False) -> str:
        """Decode a command input parameter (host-side, temp alloc).
        Output-only fields are skipped — nothing is on the wire for them,
        EXCEPT output COM handles which now carry a guest-allocated id
        in the command body; we read it into a shadow field so the
        post-dispatch register pass knows which id maps to the host
        pointer dxvk fills in."""
        ind = '    ' * indent
        if self._decode_ended:
            return ''
        if self._ends_decode(field) and field.input:
            self._decode_ended = True
        if self.is_output_com_handle(field):
            count_expr = self._get_count_expr(field, prefix)
            if count_expr:
                # The callee fills the array to count_expr's length, so the
                # wire count, which also counts the guest ids that follow,
                # must match it exactly (counted_array_checks).  An absent
                # array reaches the callee as NULL.
                cnt = self._register_counted_array(field, count_expr,
                                                   exact=True)
                has = self._has_var(cnt)
                return '\n'.join([
                    f'{ind}{cnt} = npt_decode_array_count_unchecked(dec);',
                    f'{ind}{has} = {cnt} != 0;',
                    f'{ind}{prefix}_guest_id_count_{field.name} = (uint32_t){cnt};',
                    f'{ind}if ({cnt}) {{',
                    f'{ind}    {prefix}{field.name} = '
                    f'npt_cs_decoder_alloc_temp_array(dec, sizeof(void *), {cnt});',
                    f'{ind}    {prefix}_guest_ids_{field.name} = '
                    f'npt_cs_decoder_alloc_temp_array(dec, sizeof(uint64_t), {cnt});',
                    f'{ind}    if (!{prefix}{field.name} || '
                    f'!{prefix}_guest_ids_{field.name}) return;',
                    f'{ind}    memset({prefix}{field.name}, 0, sizeof(void *) * {cnt});',
                ] + ([
                    f'{ind}    {prefix}_refs_{field.name} = '
                    f'npt_cs_decoder_alloc_temp_array(dec, '
                    f'sizeof(struct npt_wire_object_ref), {cnt});',
                    f'{ind}    if (!{prefix}_refs_{field.name}) return;',
                    f'{ind}    memset({prefix}_refs_{field.name}, 0, '
                    f'sizeof(struct npt_wire_object_ref) * {cnt});',
                ] if canonical else []) + [
                    f'{ind}    for (uint64_t _i = 0; _i < {cnt}; _i++)',
                    f'{ind}        npt_decode_uint64_t(dec, '
                    f'&{prefix}_guest_ids_{field.name}[_i]);',
                    f'{ind}}} else {{',
                    f'{ind}    {prefix}{field.name} = NULL;',
                    f'{ind}}}',
                ])
            return '\n'.join([
                f'{ind}{{',
                f'{ind}    uint64_t _gid;',
                f'{ind}    npt_decode_uint64_t(dec, &_gid);',
                f'{ind}    {prefix}_guest_id_{field.name} = _gid;',
                # Id 0 is the guest's NULL out pointer, which a Create
                # takes as "validate only": the callee must see NULL too.
                f'{ind}    if (_gid) {{',
                f'{ind}        {prefix}{field.name} = '
                f'npt_cs_decoder_alloc_temp(dec, sizeof(void *));',
                f'{ind}        if (!{prefix}{field.name}) return;',
                f'{ind}        *{prefix}{field.name} = NULL;',
                f'{ind}    }} else {{',
                f'{ind}        {prefix}{field.name} = NULL;',
                f'{ind}    }}',
                f'{ind}}}',
            ])
        if not field.input:
            return ''
        return self.decode_field(field, prefix, alloc_temp=True, indent=indent,
                                 inline_storage=False, is_param=True)

    def has_output_capacity(self, field: NptField) -> bool:
        """An output-only array the host allocates from a count the guest
        sent (GetPrivateData's pData, sized by *pDataSize).  The callee
        may rewrite that count -- GetPrivateData stores the size of the
        data it holds -- so the reply cannot trust it to describe the
        allocation.  The host records the allocated element count in
        `_cap_<name>` and never encodes more."""
        return (self.is_host and field.output and not field.input
                and field.indirection == 1
                and not self.is_output_com_handle(field)
                and self._get_count_expr(field, '') is not None)

    def alloc_output_param(self, field: NptField, prefix: str,
                           indent: int = 1) -> str:
        """Allocate temp storage for an output-only parameter.
        Called after all input params are decoded, so size fields are
        available.  Output COM handles are already allocated inside
        decode_input_param (they carry a guest_id on the wire now)."""
        if self._decode_ended:
            return ''
        if self.is_output_com_handle(field):
            return ''
        if field.input or not field.output:
            return ''
        bit = self._presence_bit(field)
        if bit is not None and field.optional:
            # An optional output the caller left out reaches the back end
            # as NULL, as the caller passed it.  A required one is still
            # backed: the back end may write through it, and the reply
            # leaves it out (if_present).
            ind = '    ' * indent
            return '\n'.join([
                f'{ind}if ({prefix}_present & {bit}) {{',
                self._decode_output_alloc(field, prefix, indent + 1),
                f'{ind}}} else {{',
                f'{ind}    {self._acc(field, prefix)} = NULL;',
                f'{ind}}}',
            ])
        code = self._decode_output_alloc(field, prefix, indent)
        if self.is_host and field.indirection == 1 and \
                field.type_name in ('void', 'VOID') and \
                self._get_count_expr(field, prefix) is None:
            self._decode_ended = True
        return code

    def sizeof_output_param(self, field: NptField, prefix: str, dst: str,
                            canonical: bool = False) -> str:
        """Sizeof for a reply output parameter.

        Uses for_output=True so that simple pointers are assumed non-NULL
        (the host always allocates output storage for an output the
        presence word does not cover; the template leaves out a covered
        one the caller passed NULL, see if_present).  Output COM handles
        are registered on the host under their pre-allocated guest_id and
        ride in the reply only for a canonical method, as one
        npt_wire_object_ref per slot (an array: count + refs, the count
        being the guest's capacity).
        """
        if self.is_output_com_handle(field):
            if not canonical:
                return (f'/* skip {prefix}{field.name} (guest-allocated id, '
                        f'registered host-side; not in reply) */')
            acc = self._acc(field, prefix)
            count_expr = self._get_count_expr(field, prefix)
            if count_expr:
                return (f'{dst} += npt_sizeof_array_count(0) + '
                        f'({acc} ? (size_t)({count_expr}) : 0) * '
                        f'npt_sizeof_npt_wire_object_ref();'
                        f'  /* {field.name}: registered ids */')
            return (f'{dst} += npt_sizeof_npt_wire_object_ref();'
                    f'  /* {field.name}: registered id */')
        if not field.output:
            return f'/* skip {prefix}{field.name} (input only) */'
        return self.sizeof_field(field, prefix, dst, for_output=True)

    def encode_output_param(self, field: NptField, prefix: str,
                            canonical: bool = False,
                            failed: Optional[str] = None) -> str:
        """Encode a reply output parameter (host-side).  `failed` is a C
        condition true when the call failed; an output array with a
        capacity then carries nothing, so the guest leaves the caller's
        buffer as the API does (GetPrivateData's DXGI_ERROR_MORE_DATA),
        unless it is one the callee fills only on failure (an error blob,
        NptField.failure_output)."""
        if self.is_output_com_handle(field):
            if not canonical:
                return (f'/* skip {prefix}{field.name} (guest-allocated id, '
                        f'registered host-side; not in reply) */')
            if self._get_count_expr(field, prefix):
                return '\n'.join([
                    f'{{',
                    f'    const uint32_t _n = '
                    f'{prefix}_guest_id_count_{field.name};',
                    f'    npt_encode_array_count(enc, _n);',
                    f'    for (uint32_t _i = 0; _i < _n; _i++)',
                    f'        npt_encode_npt_wire_object_ref(enc, '
                    f'&{prefix}_refs_{field.name}[_i]);',
                    f'}}',
                ])
            return (f'npt_encode_npt_wire_object_ref(enc, '
                    f'&{prefix}_ref_{field.name});')
        if not field.output:
            return f'/* skip {prefix}{field.name} (input only) */'
        if not self.has_output_capacity(field):
            return self.encode_field(field, prefix, for_output=True)
        raw = self._get_output_count_expr(field, prefix)
        cap = f'{prefix}_cap_{field.name}'
        n = f'_n_{field.name}'
        bounded = f'(uint64_t)({raw}) < {cap} ? (uint64_t)({raw}) : {cap}'
        if failed and not field.failure_output:
            bounded = f'({failed}) ? 0 : ({bounded})'
        self._count_override = (field, n)
        try:
            body = self.encode_field(field, prefix, for_output=True)
        finally:
            self._count_override = None
        return '\n'.join([f'    {{',
                          f'        const uint64_t {n} = {bounded};',
                          *(f'    {l}' for l in body.split('\n')),
                          f'    }}'])

    def decode_output_param(self, field: NptField, prefix: str,
                            canonical: bool = False) -> str:
        """Decode a reply output parameter (guest-side).  A canonical
        method's object refs land in the caller's `_refs` array of
        `_ref_cap` entries, in parameter order, `_ref_i` being the
        running index; a host count past the capacity is fatal."""
        if self.is_output_com_handle(field):
            if not canonical:
                return (f'/* skip {prefix}{field.name} (guest-allocated id, '
                        f'wrapper built on client thunk; not in reply) */')
            if self._get_count_expr(field, prefix):
                return '\n'.join([
                    f'{{',
                    f'    const uint64_t _n = '
                    f'npt_decode_array_count_unchecked(dec);',
                    f'    if (_n > _ref_cap - _ref_i) {{',
                    f'        npt_cs_decoder_set_fatal(dec);',
                    f'        return;',
                    f'    }}',
                    f'    for (uint64_t _i = 0; _i < _n; _i++)',
                    f'        npt_decode_npt_wire_object_ref(dec, '
                    f'&_refs[_ref_i++]);',
                    f'}}',
                ])
            return '\n'.join([
                f'if (_ref_i >= _ref_cap) {{',
                f'    npt_cs_decoder_set_fatal(dec);',
                f'    return;',
                f'}}',
                f'npt_decode_npt_wire_object_ref(dec, &_refs[_ref_i++]);',
            ])
        if not field.output:
            return f'/* skip {prefix}{field.name} (input only) */'
        # Indirection-0 fixed array param: caller supplies the buffer; the
        # helper handles the IDL-optional NULL-buffer case with a scratch
        # fallback so the wire stays aligned.
        if field.indirection == 0 and field.is_fixed_array:
            return self._decode_output_fixed_array(field, prefix)
        return self.decode_field(field, prefix, alloc_temp=False,
                                 inline_storage=False)

    def _decode_output_fixed_array(self, field, prefix):
        acc = self._acc(field, prefix)
        count_expr = self._get_count_expr(field, prefix)
        base = self.reg.resolve_alias_chain(field.type_name)
        is_prim = base in PRIMITIVE_NAMES or field.is_enum
        # An output the presence word covers is in the reply only when the
        # caller's buffer is there to take it (if_present).
        if not field.optional or self._presence_bit(field) is not None:
            if is_prim:
                return '\n'.join([
                    f'    (void)npt_decode_array_count(dec, {count_expr});',
                    f'    npt_decode_{field.type_name}_array(dec, ({field.type_name} *){acc}, {count_expr});',
                ])
            return '\n'.join([
                f'    (void)npt_decode_array_count(dec, {count_expr});',
                f'    for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                f'        npt_decode_{field.type_name}(dec, &{acc}[_i]);',
            ])
        if is_prim:
            decode_call = (f'npt_decode_{field.type_name}_array(dec, _buf, '
                           f'{count_expr})')
        else:
            decode_call = (
                f'for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)\n'
                f'            npt_decode_{field.type_name}(dec, &_buf[_i])'
            )
        return '\n'.join([
            f'    (void)npt_decode_array_count(dec, {count_expr});',
            f'    {{',
            f'        {field.type_name} *_buf = ({field.type_name} *){acc};',
            f'        if (!_buf)',
            f'            _buf = npt_cs_decoder_alloc_temp_array(dec, '
            f'sizeof({field.type_name}), ({count_expr}));',
            f'        if (_buf)',
            f'            {decode_call};',
            f'    }}',
        ])

    # ------------------------------------------------------------------
    # Type name helpers
    # ------------------------------------------------------------------

    def c_type(self, field: NptField, force_const: bool = False) -> str:
        """C type string for a field (e.g. 'const D3D12_COMMAND_QUEUE_DESC *').

        When *force_const* is True the pointed-to type is const-qualified
        even if the field itself is not marked const.  This is used for
        sizeof function signatures where the argument is never modified.
        Double-pointer types (indirection >= 2) are excluded because
        ``const T **`` is not implicitly convertible from ``T **`` in C.
        """
        parts = []
        indirection = field.indirection
        # Fixed-size arrays at indirection 0 are passed as pointers
        if indirection == 0 and field.is_fixed_array:
            indirection = 1
        if field.const or (force_const and indirection <= 1):
            parts.append('const')
        parts.append(field.type_name if field.type_name else 'void')
        result = ' '.join(parts)
        result += ' ' + '*' * indirection
        return result.strip()

    # ------------------------------------------------------------------
    # Return type helpers (used by templates via GEN)
    # ------------------------------------------------------------------

    def has_return(self, ret_type):
        """True if the return type is non-void."""
        return ret_type not in {'VOID', 'void', None, ''}

    def is_scalar_return(self, ret_type):
        """True if the return type fits in cmd_return (uint32_t).

        Resolves aliases and checks wire size instead of matching names."""
        if not self.has_return(ret_type):
            return False
        ref = self.reg.get_type(ret_type)
        if ref and ref.category == Category.ENUM:
            return True
        base = self.reg.resolve_alias_chain(ret_type)
        wire = PRIMITIVE_WIRE_SIZES.get(base)
        return wire is not None and wire <= 4

    def ret_type_str(self, ret_type):
        """C return type string ('void' for void-typed methods)."""
        return ret_type if self.has_return(ret_type) else 'void'

    def is_aggregate_return(self, ret_type):
        """True when the method returns a struct/union by value.

        COM x64 ABI: for methods returning an aggregate, both MSVC C++
        member functions and widl-generated C vtables pass the return
        through a hidden pointer inserted after `this`:

            RET *fn(this, RET *ret, params...)   // returns `ret`

        This holds for EVERY aggregate, even register-sized ones like
        D3D12_CPU_DESCRIPTOR_HANDLE (the famous
        GetCPUDescriptorHandleForHeapStart ABI trap).  Scalar returns
        (enums, primitives, 8-byte UINT64) use plain register return.
        """
        if not self.has_return(ret_type):
            return False
        ref = self.reg.get_type(ret_type)
        if ref and ref.category == Category.ENUM:
            return False
        base = self.reg.resolve_alias_chain(ret_type)
        if PRIMITIVE_WIRE_SIZES.get(base) is not None:
            return False
        # Remaining named types that reach here are struct/union
        # categories (interface returns don't occur by value).
        return True

    def method_returns_aggregate(self, method):
        """is_aggregate_return for a method, which also knows that a
        returned pointer is a scalar in a register."""
        return (not getattr(method, 'return_indirection', 0)
                and self.is_aggregate_return(method.return_type))

    def method_ret_c_type(self, method):
        """C return type of a method's vtable slot: a pointer return as
        declared, an aggregate as the hidden-pointer return
        (`is_aggregate_return`), anything else by value."""
        depth = getattr(method, 'return_indirection', 0)
        if depth:
            base = method.return_type
            if base in (None, '', 'VOID'):
                base = 'void'
            const = 'const ' if method.return_const else ''
            return f'{const}{base} {"*" * depth}'
        if self.is_aggregate_return(method.return_type):
            return f'{method.return_type} *'
        return self.ret_type_str(method.return_type)

    # ------------------------------------------------------------------
    # Reply-payload sizing (used by templates and `_sizeof_pointer`)
    # ------------------------------------------------------------------

    def reply_payload_size_expr(self, type_name):
        """C expression for an upper bound on the packed wire size of a
        single serialised value of ``type_name``, used to reserve reply-
        buffer space before the host has filled the data.

        Returns a string containing the C expression.  Returns ``'0'``
        for types whose wire size is runtime-unbounded
        (`TypeRegistry.is_dynamic_wire_size`); no call on the wire has
        such a reply (`require_reply_bounded`).

        For statically-bounded types this calls the per-type sizing
        helper with ``max_mode = 1`` and a zero-initialised dummy
        value.  In max-mode the helper takes ``max`` over every
        discriminator-conditional union arm instead of walking the
        active arm, and the dummy value is never read — so the
        returned size is a sound upper bound for any value the host
        might encode.  All helpers in this chain are ``static inline``
        and constant-foldable, so the C compiler reduces the
        expression to a literal at the call site.
        """
        if not type_name:
            return '0'
        if self.reg.is_dynamic_wire_size(type_name):
            return '0'
        if type_name == 'void':
            # void has no compound-literal form; the helper ignores its
            # value argument anyway (always returns the uint64 host-id
            # wire size used for void** outputs).
            return 'npt_sizeof_void(NULL, 1)'
        # Same emit for primitive / enum / alias / struct / union — the
        # per-type helper signature is uniform.
        return f'npt_sizeof_{type_name}(&(const {type_name}){{0}}, 1)'

    def reply_unbounded(self, method_or_func):
        """Where this method's or function's reply holds a type whose wire
        size has no bound at codegen time (a DRED breadcrumb chain, a
        node id's name), as a description, or None.  The guest reserves a
        reply's window before the host fills it, so no window can hold
        such a reply: the host would refuse to encode it, and the call
        would have run on the host for nothing."""
        ret = getattr(method_or_func, 'return_type', None)
        if ret and self.has_return(ret) and not self.is_scalar_return(ret):
            if self.reg.is_dynamic_wire_size(ret):
                return f"its return type '{ret}'"
        for p in getattr(method_or_func, 'params', []) or []:
            if not p.output:
                continue
            if self.is_output_com_handle(p):
                continue
            # Blobs (void* with byte count) and strings have runtime
            # length but the count is already known to the sizing pass,
            # so they're bounded -- only typed payloads whose struct
            # content is dynamic are not.
            if p.is_blob:
                continue
            if (self.reg.is_string_type(p) or self.reg.is_wstring_type(p)):
                continue
            if not p.type_name:
                continue
            if self.reg.is_dynamic_wire_size(p.type_name):
                return f"output {p.name} of type '{p.type_name}'"
        return None

    def require_reply_bounded(self, method_or_func) -> str:
        """A call on the wire must have a reply a window can hold
        (reply_unbounded).  A method whose reply has no bound is marked
        unsupported in the overlay, so that it has no command and its
        default thunk fails it without going to the host; a top-level
        function has no such mark, and none has such a reply."""
        where = self.reply_unbounded(method_or_func)
        if where is not None:
            raise ValueError(
                f'{self._context}: {where} has no bounded wire size, so no '
                f'reply window can hold the reply: mark the method '
                f'unsupported in the overlay')
        return ''

    # ------------------------------------------------------------------
    # Internal: field classification
    # ------------------------------------------------------------------

    def _string_array_info(self, field):
        """Check if field is a string array (WCHAR/CHAR at indirection 2 with count).
        Returns (is_string_array, is_wide).
        Checks the type name directly first, then one level of alias."""
        if field.indirection != 2 or field.count is None:
            return False, False
        if field.type_name in WSTRING_TYPES:
            return True, True
        if field.type_name in STRING_TYPES:
            return True, False
        ntype = self.reg.types.get(field.type_name)
        if ntype and ntype.category == Category.ALIAS:
            if ntype.alias_target in WSTRING_TYPES:
                return True, True
            if ntype.alias_target in STRING_TYPES:
                return True, False
        return False, False

    @staticmethod
    def _anonymous_inner_fields(field):
        """Return inner fields if this is an unnamed struct/union to flatten, else None."""
        if (field.name is None and field.type_ref is not None
                and field.type_ref.category in (Category.STRUCT, Category.UNION)):
            return field.type_ref.fields
        return None

    @staticmethod
    def _anon_union_arm_prefix(field, prefix, const):
        """Access prefix for the arms of an anonymous union field.

        A union the vendor headers declare is reached as a plain member
        (``val->Texture2D``).  A union the overlay lays over a single
        vendor-declared member -- ``storage_member``, e.g.
        D3D12_STATE_SUBOBJECT's ``const void *pDesc`` -- has arms that
        exist only in Neptune's own headers, so generated code reaches
        them by reinterpreting that member's storage:
        ``((D3D12_STATE_SUBOBJECT__anon_1 *)&val->pDesc)->pHitGroup``.
        The member itself is one of the arms (the registry validates
        that), and the __anon_N typedef is emitted on every platform, so
        the same code compiles against the vendor headers and against
        the protocol's own definitions."""
        if not field.storage_member:
            return prefix
        c = 'const ' if const else ''
        return _ArmPrefix(
            f'(({c}{field.type_ref.name} *)&{prefix}{field.storage_member})->',
            prefix)

    @staticmethod
    def _sibling_prefix(prefix):
        """Prefix for a field's siblings.

        Conditions and count expressions name siblings of the field they
        annotate.  Inside a storage-aliased union those siblings live in
        the ENCLOSING struct, whose accessor the arm prefix carries
        along; every other prefix is already its own sibling accessor."""
        return getattr(prefix, 'sibling', prefix)

    @staticmethod
    def _acc(field, prefix):
        """C accessor expression for a field (e.g. 'val->Foo' or 'val')."""
        return f'{prefix}{field.name}' if field.name else prefix.rstrip('.')

    @staticmethod
    def _resolve_size_term(term, prefix, deref, optional=False):
        """Resolve a single term in a size expression to a C expression.
        term is one of: "FieldName", "FieldName->Member", "sizeof(TYPE)", or a number.
        prefix is e.g. "val->" or "" (for command params).
        deref is the number of pointer dereferences needed for the base field.
        optional, when True with deref>=1, wraps the deref in a NULL guard so
        a nullable count pointer (e.g. PSGetShader's pNumClassInstances) does
        not crash sizing/encoding paths.
        """
        term = term.strip()
        if term.isdigit():
            return term
        if term.startswith('sizeof('):
            return term  # pass through to the C compiler
        if '->' in term:
            # "pDesc->MipLevels" — the -> already dereferences the pointer,
            # so no additional deref is needed. Just prefix the base field name.
            parts = term.split('->', 1)
            return f'{prefix}{parts[0]}->{parts[1]}'
        # Simple field name — apply dereferences based on the field's indirection.
        # deref == -1 means global constant (not a sibling field) — don't prefix.
        if deref < 0:
            return term
        if deref >= 1 and optional:
            return f'({prefix}{term} ? *{prefix}{term} : 0)'
        return f'{"*" * deref}{prefix}{term}'

    def _get_count_expr(self, field, prefix):
        """Get the C expression for the array count of a pointer field.
        Returns the expression string, or None if the count is unknown."""
        if self._count_override and self._count_override[0] is field:
            return self._count_override[1]
        return self._get_count_expr_raw(field, prefix)

    @staticmethod
    def _mul_sat(terms):
        """The product of `terms` saturating at UINT64_MAX, a count no
        stream can hold, so every bound checked against it fails."""
        expr = f'(uint64_t)({terms[0]})'
        for t in terms[1:]:
            expr = f'npt_mul_sat_u64({expr}, (uint64_t)({t}))'
        return expr

    def _get_count_expr_raw(self, field, prefix):
        prefix = self._sibling_prefix(prefix)
        size = field.count
        if size is None:
            return None

        # A count that is a C expression over siblings rather than a bare
        # field reference: the registry already bound the sibling names.
        if field._size_expr is not None:
            return field._size_expr.replace('{prefix}', prefix)

        if isinstance(size, int):
            return str(size)

        if isinstance(size, list):
            if self.is_host and len(size) > 1:
                return self._mul_sat([str(d) for d in size])
            return ' * '.join(str(d) for d in size)

        if isinstance(size, str):
            parsed = parse_count_expr(size)
            if parsed is None:
                return None
            # Numeric literal
            if parsed.isdigit():
                return parsed
            # Split on '*' for multiplication
            terms = [t.strip() for t in parsed.split('*')]
            deref = field._size_deref
            # The guest reads a count through a pointer only when it is
            # there: a caller may pass a buffer with a NULL count
            # (GetPrivateData(guid, NULL, buf)), which is its error to get
            # back, not a crash in its process.  The host refuses a NULL
            # count the registry does not call optional when it decodes it.
            optional = field._size_optional or not self.is_host
            c_terms = [self._resolve_size_term(t, prefix, deref, optional)
                       for t in terms]
            # The host checks and allocates with this product, so it must
            # not wrap, and a UINT64 term (D3D12_NODE_CPU_INPUT's
            # RecordStrideInBytes) wraps even in 64 bits.
            if self.is_host and len(c_terms) > 1:
                return self._mul_sat(c_terms)
            return ' * '.join(c_terms)

        return None

    def _get_output_count_expr(self, field, prefix):
        """Get the output count expression from the count_output field."""
        prefix = self._sibling_prefix(prefix)
        if self._count_override and self._count_override[0] is field:
            return self._count_override[1]
        if field.count_output:
            return self._get_output_count_expr_raw(field, prefix)
        return self._get_count_expr(field, prefix)

    def _get_output_count_expr_raw(self, field, prefix):
        if field.count_output:
            deref = field._size_output_deref
            if deref < 0:
                return field.count_output
            if deref >= 1 and field._size_output_optional:
                return (f'({prefix}{field.count_output} ? '
                        f'*{prefix}{field.count_output} : 0)')
            return f'{"*" * deref}{prefix}{field.count_output}'
        return self._get_count_expr(field, prefix)

    # ------------------------------------------------------------------
    # Internal: shared validation gates for the three-pass dispatch
    # ------------------------------------------------------------------

    def _non_serializable_err(self, field, op):
        """Emit the non-serializable skip or error block for ``op``."""
        if field.optional:
            return [f'/* {field.name}: non-serializable, skipped */']
        # The host cannot rebuild the pointer, and the fields after it are
        # not on the wire either: a decoder that met one would hand the
        # callee whatever its storage held, so the call is rejected.
        if op == 'decode':
            self._decode_refusals += 1
        if self.is_host and op == 'decode':
            return [f'/* {field.name} ({field.type_name}) is not serializable */',
                    'npt_cs_decoder_set_fatal(dec);', 'return;']
        return [f'/* ERROR: {field.name} ({field.type_name}) is not serializable */',
                *_NON_SERIALIZABLE_RETURN[op]]

    def _unsized_err(self, field, op, *, dst=None, acc=None):
        """Emit the unsized-optional fallback or unsized-required error for ``op``.

        Sizeof is the canonical warn site — encode/decode see the same
        field later and would just echo the same warning, so they stay silent.
        """
        if field.optional:
            if op == 'sizeof':
                return [f'/* {field.name}: unsized optional, always NULL */',
                        f'{dst} += npt_sizeof_array_count(0);']
            if op == 'encode':
                return [f'/* {field.name}: unsized optional, encode NULL */',
                        f'npt_encode_array_count(enc, 0);']
            return [f'/* {field.name}: unsized optional, skip */',
                    f'(void)npt_decode_array_count_unchecked(dec);',
                    f'(void){acc};']
        if op == 'decode':
            self._decode_refusals += 1
        if op == 'sizeof':
            ctx = f" in {self._context}" if self._context else ""
            self.reg.warn(
                f"Field '{field.name}' (type={field.type_name}, "
                f"indirection={field.indirection}) has no determinable size{ctx}")
        return [f'/* ERROR: {field.name} is unsized and not optional */',
                *_UNSIZED_RETURN[op]]

    def _unmatched_warn(self, field, op):
        """Warn and emit a TODO for a field that fell through every dispatch case."""
        self.reg.warn(f"Field '{field.name}' (type={field.type_name}) did not match "
                      f"any {op} pattern in {self._context}")
        return [f'/* TODO: {op} {field.name} */']

    # ------------------------------------------------------------------
    # Internal: sizeof generation
    # ------------------------------------------------------------------

    def _sizeof_field_impl(self, field, prefix, dst, for_output=False):
        acc = self._acc(field, prefix)

        # Non-serializable value types (void* with size is a blob, not this)
        if field.is_non_serializable:
            return self._non_serializable_err(field, 'sizeof')

        # Handle annotations — all cases (single, array, COM, Win32)
        if field.is_handle:
            return self._sizeof_handle(field, prefix, dst)

        # Interface reference without explicit handle annotation
        if field.indirection >= 1 and self.reg.is_interface_type(field.type_name):
            return [f'{dst} += sizeof(uint64_t);']

        # Fixed-size embedded array (indirection=0 but has size) —
        # serialized as a pointer per the wire format spec
        if field.indirection == 0 and field.is_fixed_array:
            return self._sizeof_pointer(field, acc, prefix, dst, for_output)

        # Indirection 0: value types
        if field.indirection == 0:
            return self._sizeof_value(field, acc, dst)

        # Array of strings (WCHAR** or CHAR** with count)
        is_str_arr, is_wide = self._string_array_info(field)
        if is_str_arr:
            return self._sizeof_string_array(field, acc, prefix, dst, is_wide)

        if not self.reg.field_wire_size_known(field):
            return self._unsized_err(field, 'sizeof', dst=dst)

        # String types
        if self.reg.is_string_type(field) or self.reg.is_wstring_type(field):
            return self._sizeof_string(field, acc, dst)

        # Blob pointer (void* with size)
        if field.is_blob:
            return self._sizeof_blob(field, acc, prefix, dst)

        # Pointer to array/value
        if field.indirection >= 1:
            return self._sizeof_pointer(field, acc, prefix, dst, for_output)

        return self._unmatched_warn(field, 'sizeof')

    def _sizeof_handle(self, field, prefix, dst):
        """Sizeof for any handle field (single or array, COM or Win32)."""
        if field.indirection >= 2 and field.count:
            acc = self._acc(field, prefix)
            count_expr = self._get_count_expr(field, prefix)
            wire_count = f'({acc} ? {count_expr} : 0)'
            return [f'{dst} += npt_sizeof_array_count({wire_count});',
                    f'{dst} += sizeof(uint64_t) * {wire_count};']
        return [f'{dst} += sizeof(uint64_t);']

    def _sizeof_value(self, field, acc, dst):
        """Sizeof for a value type (indirection=0)."""
        if field.is_anonymous_type:
            return [f'{dst} += npt_sizeof_{field.type_name}((const {field.type_name} *)&{acc}, max_mode);']
        return [f'{dst} += npt_sizeof_{field.type_name}(&{acc}, max_mode);']

    @staticmethod
    def _strlen_expr(accessor, is_wide):
        """C expression for the byte length of a null-terminated string."""
        if is_wide:
            return f'(npt_wcslen((const WCHAR *){accessor}) + 1) * sizeof(WCHAR)'
        return f'strlen((const char *){accessor}) + 1'

    def _sizeof_string(self, field, acc, dst):
        is_wide = self.reg.is_wstring_type(field)
        var = '_wstr_size' if is_wide else '_str_size'
        len_expr = self._strlen_expr(acc, is_wide)
        return [
            f'if ({acc}) {{',
            f'    const size_t {var} = {len_expr};',
            f'    {dst} += npt_sizeof_array_count({var});',
            f'    {dst} += npt_sizeof_blob_array({acc}, {var});',
            f'}} else {{',
            f'    {dst} += npt_sizeof_array_count(0);',
            f'}}',
        ]

    def _sizeof_string_array(self, field, acc, prefix, dst, is_wide):
        """Sizeof for an array of string pointers (WCHAR** or CHAR**)."""
        count_expr = self._get_count_expr(field, prefix)
        strlen_fn = self._strlen_expr(f'{acc}[_i]', is_wide)
        return [
            f'{dst} += npt_sizeof_array_count({acc} ? {count_expr} : 0);',
            f'for (uint64_t _i = 0; _i < ({acc} ? (uint64_t){count_expr} : 0); _i++) {{',
            f'    const size_t _slen = {acc}[_i] ? {strlen_fn} : 0;',
            f'    {dst} += npt_sizeof_array_count(_slen);',
            f'    {dst} += npt_sizeof_blob_array({acc}[_i], _slen);',
            f'}}',
        ]

    def _sizeof_blob(self, field, acc, prefix, dst):
        # Always use the input count (capacity) for sizing — the output
        # count may reference a field not yet written (e.g. guest pre-
        # allocating the reply buffer before the host call).
        count_expr = self._get_count_expr(field, prefix)
        if count_expr is None:
            # Inexpressible count (e.g. D3D12_PIPELINE_STATE_STREAM_DESC's
            # pPipelineStateSubobjectStream).  Fall back to 0 — callers
            # that need this blob must provide an override.
            count_expr = '0'
        return [
            f'if ({acc}) {{',
            f'    {dst} += npt_sizeof_array_count({count_expr});',
            f'    {dst} += npt_sizeof_blob_array({acc}, {count_expr});',
            f'}} else {{',
            f'    {dst} += npt_sizeof_array_count(0);',
            f'}}',
        ]

    def _sizeof_pointer(self, field, acc, prefix, dst, for_output=False):
        """Sizeof for a pointer to typed data."""
        # Always use the input count (capacity) for sizing — the output
        # count may reference a field not yet written by the host.
        count_expr = self._get_count_expr(field, prefix)

        # T**+count where T is a struct/union: array of N pointers, each
        # dereferenced to a single inner struct.  acc[_i] is already T*,
        # so pass it directly to npt_sizeof_<T> (no `&`).
        #
        # Input path uses the actual filled pointers.  Output path can't
        # — the host hasn't run yet, so acc[_i] is either NULL or an
        # uninitialised buffer; passing it to npt_sizeof_<T> either
        # crashes on NULL deref or silences discriminator-conditional
        # union arms (zero-init).  Emit a constant upper bound instead:
        # `array_count + N * (simple_pointer + reply_payload_size(T))`.
        if field.indirection >= 2 and count_expr is not None and not field.is_handle:
            if for_output:
                payload = self.reply_payload_size_expr(field.type_name)
                return [
                    f'{dst} += npt_sizeof_array_count({count_expr});',
                    f'{dst} += (size_t)({count_expr}) * '
                    f'(npt_sizeof_simple_pointer((const void *)1) + '
                    f'{payload});',
                ]
            return [
                f'{dst} += npt_sizeof_array_count({acc} ? {count_expr} : 0);',
                f'for (uint32_t _i = 0; _i < ({acc} ? {count_expr} : 0); _i++)',
                f'    {dst} += npt_sizeof_{field.type_name}({acc}[_i], max_mode);',
            ]

        if count_expr is None:
            if for_output:
                # Output simple pointer: host always allocates, so the
                # reply always includes the presence flag + data, even
                # if the guest caller passed NULL for an optional param.
                # The payload size cannot use `npt_sizeof_T(&(const
                # T){0})` — passing zero-initialised data silences any
                # discriminator-conditional union arms inside T's
                # sizing helper (`if (val->ViewDimension == ...)`),
                # under-reserving the reply and overflowing the encoder
                # on the host fill.  `reply_payload_size_expr` returns
                # `sizeof(T)` for statically-bounded types (C alignment
                # slop ≥ the 4-byte `array_count` prefix the wire
                # format adds per fixed array, and `sizeof(union)`
                # covers the largest variant), or `0` for types whose
                # wire size is runtime-unbounded — in the latter case
                # the surrounding method is marked unsupported in the
                # overlay and never reaches here (`require_reply_bounded`).
                if field.type_name == 'void':
                    return [
                        f'{dst} += npt_sizeof_simple_pointer((const void *)1);',
                        f'{dst} += npt_sizeof_void(NULL, max_mode);',
                    ]
                payload = self.reply_payload_size_expr(field.type_name)
                return [
                    f'{dst} += npt_sizeof_simple_pointer((const void *)1);',
                    f'{dst} += {payload};',
                ]
            # Simple pointer (single value)
            return [
                f'{dst} += npt_sizeof_simple_pointer({acc});',
                f'if ({acc})',
                f'    {dst} += npt_sizeof_{field.type_name}({acc}, max_mode);',
            ]

        fixed = field.is_fixed_array
        base = self.reg.resolve_alias_chain(field.type_name)

        if base in PRIMITIVE_NAMES or field.is_enum:
            # Primitive arrays are sized by count * wire_size in the
            # `_array` helpers — the helper iterates but every element
            # has the same fixed wire size regardless of value, so the
            # accessor can be zero-init at output sizing time without
            # affecting the result.
            if fixed:
                if field.optional:
                    return [
                        f'{dst} += npt_sizeof_array_count({acc} ? {count_expr} : 0);',
                        f'if ({acc})',
                        f'    {dst} += npt_sizeof_{field.type_name}_array((const {field.type_name} *){acc}, {count_expr});',
                    ]
                return [
                    f'{dst} += npt_sizeof_array_count({count_expr});',
                    f'{dst} += npt_sizeof_{field.type_name}_array((const {field.type_name} *){acc}, {count_expr});',
                ]
            return [
                f'{dst} += npt_sizeof_array_count({acc} ? {count_expr} : 0);',
                f'if ({acc})',
                f'    {dst} += npt_sizeof_{field.type_name}_array({acc}, {count_expr});',
            ]
        else:
            # Struct/union array.  Input path uses real filled data;
            # output path can't (same reasoning as the simple-pointer
            # case above) and must emit `count * reply_payload_size(T)`
            # so that discriminator-silencing doesn't under-reserve.
            if for_output:
                payload = self.reply_payload_size_expr(field.type_name)
                # A non-optional fixed-count array always carries
                # exactly `count_expr` elements; everything else
                # collapses to NULL → empty when the array pointer
                # is absent.
                if fixed and not field.optional:
                    return [
                        f'{dst} += npt_sizeof_array_count({count_expr});',
                        f'{dst} += (size_t)({count_expr}) * {payload};',
                    ]
                return [
                    f'{dst} += npt_sizeof_array_count({acc} ? {count_expr} : 0);',
                    f'if ({acc})',
                    f'    {dst} += (size_t)({count_expr}) * {payload};',
                ]
            if fixed:
                if field.optional:
                    return [
                        f'{dst} += npt_sizeof_array_count({acc} ? {count_expr} : 0);',
                        f'for (uint32_t _i = 0; _i < ({acc} ? (uint32_t)({count_expr}) : 0); _i++)',
                        f'    {dst} += npt_sizeof_{field.type_name}(&{acc}[_i], max_mode);',
                    ]
                return [
                    f'{dst} += npt_sizeof_array_count({count_expr});',
                    f'for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                    f'    {dst} += npt_sizeof_{field.type_name}(&{acc}[_i], max_mode);',
                ]
            return [
                f'{dst} += npt_sizeof_array_count({acc} ? {count_expr} : 0);',
                f'for (uint32_t _i = 0; _i < ({acc} ? {count_expr} : 0); _i++)',
                f'    {dst} += npt_sizeof_{field.type_name}(&{acc}[_i], max_mode);',
            ]

    # ------------------------------------------------------------------
    # Internal: encode generation
    # ------------------------------------------------------------------

    def _encode_field_impl(self, field, prefix, for_output=False):
        acc = self._acc(field, prefix)

        if field.is_non_serializable:
            return self._non_serializable_err(field, 'encode')

        # Handle annotations — _encode_handle dispatches all cases internally
        # (single, array, input, output) so no exclusion guard is needed here
        if field.is_handle:
            return self._encode_handle(field, acc, prefix)

        # Interface reference without explicit handle annotation
        if field.indirection >= 1 and self.reg.is_interface_type(field.type_name):
            return [f'npt_encode_com_handle(enc, npt_object_get_id({acc}));']

        # Fixed-size embedded array
        if field.indirection == 0 and field.is_fixed_array:
            return self._encode_pointer(field, acc, prefix, for_output)

        if field.indirection == 0:
            return self._encode_value(field, acc)

        is_str_arr, is_wide = self._string_array_info(field)
        if is_str_arr:
            return self._encode_string_array(field, acc, prefix, is_wide)

        if not self.reg.field_wire_size_known(field):
            return self._unsized_err(field, 'encode')

        if self.reg.is_string_type(field) or self.reg.is_wstring_type(field):
            return self._encode_string(field, acc)

        if field.is_blob:
            return self._encode_blob(field, acc, prefix, for_output)

        if field.indirection >= 1:
            return self._encode_pointer(field, acc, prefix, for_output)

        return self._unmatched_warn(field, 'encode')

    def _encode_value(self, field, acc):
        if field.is_anonymous_type:
            return [f'npt_encode_{field.type_name}(enc, (const {field.type_name} *)&{acc});']
        return [f'npt_encode_{field.type_name}(enc, &{acc});']

    def _encode_handle(self, field, acc, prefix):
        if field.is_com_handle:
            if field.indirection == 2 and field.output:
                return self._encode_output_com_handle(field, acc, prefix)
            if field.indirection >= 2 and field.count:
                # Input array of COM handles
                count_expr = self._get_count_expr(field, prefix)
                return [
                    f'if ({acc}) {{',
                    f'    npt_encode_array_count(enc, {count_expr});',
                    f'    for (uint32_t _i = 0; _i < (uint32_t){count_expr}; _i++)',
                    f'        npt_encode_com_handle(enc, npt_object_get_id({acc}[_i]));',
                    f'}} else {{',
                    f'    npt_encode_array_count(enc, 0);',
                    f'}}',
                ]
            if field.indirection >= 1:
                # Pointer field: pass the handle pointer directly to the mapping
                return [f'npt_encode_com_handle(enc, npt_object_get_id({acc}));']
            else:
                # Value-type COM handle: cast through uintptr_t to a void *
                return [f'npt_encode_com_handle(enc, npt_object_get_id((const void *)(uintptr_t){acc}));']
        elif field.is_win32_handle or field.is_event_handle:
            # Event handles are wire-identical to win32 handles.
            if field.indirection >= 1:
                # Pointer to handle: dereference to get the handle value
                return [f'npt_encode_win32_handle(enc, npt_win32_handle_get_id((const void *)(uintptr_t)*{acc}));']
            else:
                # Value-type Win32 handle: cast through uintptr_t to a void *
                return [f'npt_encode_win32_handle(enc, npt_win32_handle_get_id((const void *)(uintptr_t){acc}));']
        return [f'/* unknown handle type for {field.name} */']

    def _encode_output_com_handle(self, field, acc, prefix=''):
        count_expr = self._get_count_expr(field, prefix)
        if count_expr:
            # Array of COM handle outputs
            return [
                f'if ({acc}) {{',
                f'    npt_encode_array_count(enc, {count_expr});',
                f'    for (uint32_t _i = 0; _i < (uint32_t){count_expr}; _i++) {{',
                f'        npt_object_id _out_id = {acc}[_i]',
                f'            ? npt_object_get_id({acc}[_i]) : 0;',
                f'        npt_encode_uint64_t(enc, &_out_id);',
                f'    }}',
                f'}} else {{',
                f'    npt_encode_array_count(enc, 0);',
                f'}}',
            ]
        return [
            f'{{',
            f'    npt_object_id _out_id = ({acc} && *{acc})',
            f'        ? npt_object_get_id(*{acc}) : 0;',
            f'    npt_encode_uint64_t(enc, &_out_id);',
            f'}}',
        ]

    def _encode_string(self, field, acc):
        is_wide = self.reg.is_wstring_type(field)
        var = '_wstr_size' if is_wide else '_str_size'
        len_expr = self._strlen_expr(acc, is_wide)
        return [
            f'if ({acc}) {{',
            f'    const size_t {var} = {len_expr};',
            f'    npt_encode_array_count(enc, {var});',
            f'    npt_encode_blob_array(enc, {acc}, {var});',
            f'}} else {{',
            f'    npt_encode_array_count(enc, 0);',
            f'}}',
        ]

    def _encode_string_array(self, field, acc, prefix, is_wide):
        count_expr = self._get_count_expr(field, prefix)
        strlen_fn = self._strlen_expr(f'{acc}[_i]', is_wide)
        return [
            f'if ({acc}) {{',
            f'    npt_encode_array_count(enc, {count_expr});',
            f'    for (uint64_t _i = 0; _i < (uint64_t){count_expr}; _i++) {{',
            f'        const size_t _slen = {acc}[_i] ? {strlen_fn} : 0;',
            f'        npt_encode_array_count(enc, _slen);',
            f'        npt_encode_blob_array(enc, {acc}[_i], _slen);',
            f'    }}',
            f'}} else {{',
            f'    npt_encode_array_count(enc, 0);',
            f'}}',
        ]

    def _encode_blob(self, field, acc, prefix, for_output=False):
        if for_output:
            count_expr = self._get_output_count_expr(field, prefix)
        else:
            count_expr = self._get_count_expr(field, prefix)
        if count_expr is None:
            count_expr = '0'
        return [
            f'if ({acc}) {{',
            f'    npt_encode_array_count(enc, {count_expr});',
            f'    npt_encode_blob_array(enc, {acc}, {count_expr});',
            f'}} else {{',
            f'    npt_encode_array_count(enc, 0);',
            f'}}',
        ]

    def _encode_pointer(self, field, acc, prefix, for_output=False):
        if for_output:
            count_expr = self._get_output_count_expr(field, prefix)
        else:
            count_expr = self._get_count_expr(field, prefix)

        # T**+count where T is a struct/union: array of N pointers, each
        # dereferenced to a single inner struct.  acc[_i] is T*; pass it
        # directly to npt_encode_<T> (no `&`).
        if field.indirection >= 2 and count_expr is not None and not field.is_handle:
            wire_count = count_expr if for_output else (
                f'npt_counted_pointer_wire_count({acc}, (uint64_t)({count_expr}))')
            return [
                f'if ({acc}) {{',
                f'    npt_encode_array_count(enc, {wire_count});',
                f'    for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                f'        npt_encode_{field.type_name}(enc, {acc}[_i]);',
                f'}} else {{',
                f'    npt_encode_array_count(enc, 0);',
                f'}}',
            ]

        if count_expr is None:
            return [
                f'if (npt_encode_simple_pointer(enc, {acc}))',
                f'    npt_encode_{field.type_name}(enc, {acc});',
            ]

        fixed = field.is_fixed_array
        base = self.reg.resolve_alias_chain(field.type_name)

        if base in PRIMITIVE_NAMES or field.is_enum:
            if fixed:
                if field.optional:
                    return [
                        f'if ({acc}) {{',
                        f'    npt_encode_array_count(enc, {count_expr});',
                        f'    npt_encode_{field.type_name}_array(enc, (const {field.type_name} *){acc}, {count_expr});',
                        f'}} else {{',
                        f'    npt_encode_array_count(enc, 0);',
                        f'}}',
                    ]
                return [
                    f'npt_encode_array_count(enc, {count_expr});',
                    f'npt_encode_{field.type_name}_array(enc, (const {field.type_name} *){acc}, {count_expr});',
                ]
            wire_count = count_expr if for_output else (
                f'npt_counted_pointer_wire_count({acc}, (uint64_t)({count_expr}))')
            return [
                f'if ({acc}) {{',
                f'    npt_encode_array_count(enc, {wire_count});',
                f'    npt_encode_{field.type_name}_array(enc, {acc}, {count_expr});',
                f'}} else {{',
                f'    npt_encode_array_count(enc, 0);',
                f'}}',
            ]
        else:
            if fixed:
                if field.optional:
                    return [
                        f'if ({acc}) {{',
                        f'    npt_encode_array_count(enc, {count_expr});',
                        f'    for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                        f'        npt_encode_{field.type_name}(enc, &{acc}[_i]);',
                        f'}} else {{',
                        f'    npt_encode_array_count(enc, 0);',
                        f'}}',
                    ]
                return [
                    f'npt_encode_array_count(enc, {count_expr});',
                    f'for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                    f'    npt_encode_{field.type_name}(enc, &{acc}[_i]);',
                ]
            wire_count = count_expr if for_output else (
                f'npt_counted_pointer_wire_count({acc}, (uint64_t)({count_expr}))')
            return [
                f'if ({acc}) {{',
                f'    npt_encode_array_count(enc, {wire_count});',
                f'    for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                f'        npt_encode_{field.type_name}(enc, &{acc}[_i]);',
                f'}} else {{',
                f'    npt_encode_array_count(enc, 0);',
                f'}}',
            ]

    # ------------------------------------------------------------------
    # Internal: decode generation
    # ------------------------------------------------------------------

    def _struct_unrepresentable(self, type_name, _seen=None):
        """A struct with a required, unconditional field the wire cannot
        carry, directly or through a by-value member struct.  A union is
        not looked into: its codec carries the arm the discriminator
        selects (D3D12_STATE_SUBOBJECT's pDesc)."""
        t = self.reg.types.get(type_name)
        if not t or t.category != Category.STRUCT:
            return False
        seen = _seen or set()
        if type_name in seen:
            return False
        seen.add(type_name)
        for f in t.fields:
            if f.is_non_serializable and not f.optional and f.condition is None:
                return True
            if (f.indirection == 0 and f.type_name
                    and self._struct_unrepresentable(f.type_name, seen)):
                return True
        return False

    def _decode_field_impl(self, field, prefix, alloc_temp,
                           inline_storage=True, is_param=False):
        acc = self._acc(field, prefix)

        if field.is_non_serializable:
            return self._non_serializable_err(field, 'decode')

        # An array of structs the wire cannot carry (D3D11_SUBRESOURCE_DATA,
        # whose pSysMem is a guest pointer) is rejected whenever it is
        # present -- also present but empty, which decodes no element and
        # so never reaches the element decoder's own rejection.
        if (self.is_host and field.indirection >= 1 and field.count is not None
                and self._struct_unrepresentable(field.type_name)):
            return [f'/* {field.name}: {field.type_name} is not serializable */',
                    f'if (npt_decode_array_count_unchecked(dec)) {{',
                    f'    npt_cs_decoder_set_fatal(dec);',
                    f'    return;',
                    f'}}',
                    f'{acc} = NULL;']

        # Handle annotations — COM handles handle all cases (single, double-ptr,
        # array); Win32 handle arrays fall through to the unsized check.
        if field.is_handle and (field.is_com_handle
                                or not (field.indirection >= 2 and field.count)):
            return self._decode_handle(field, acc, prefix, alloc_temp,
                                       is_param)

        if field.indirection >= 1 and self.reg.is_interface_type(field.type_name):
            return [f'npt_decode_com_handle(dec, (npt_object_id *)&{acc});']

        # Fixed-size embedded array
        if field.indirection == 0 and field.is_fixed_array:
            return self._decode_fixed_array(field, acc, prefix, inline_storage)

        if field.indirection == 0:
            return self._decode_value(field, acc)

        is_str_arr, is_wide = self._string_array_info(field)
        if is_str_arr:
            return self._decode_string_array(field, acc, prefix, alloc_temp, is_wide)

        if not self.reg.field_wire_size_known(field):
            return self._unsized_err(field, 'decode', acc=acc)

        if self.reg.is_string_type(field) or self.reg.is_wstring_type(field):
            return self._decode_string(field, acc, alloc_temp)

        if field.is_blob:
            return self._decode_blob(field, acc, prefix, alloc_temp)

        if field.indirection >= 1:
            return self._decode_pointer(field, acc, prefix, alloc_temp,
                                        is_param)

        return self._unmatched_warn(field, 'decode')

    def _decode_value(self, field, acc):
        if field.is_anonymous_type:
            return [f'npt_decode_{field.type_name}(dec, ({field.type_name} *)&{acc});']
        return [f'npt_decode_{field.type_name}(dec, &{acc});']

    @staticmethod
    def _decode_id_block(body_lines, var='_id'):
        """Emit ``{ npt_object_id <var>; npt_decode_uint64_t(dec, &<var>); <body> }``."""
        return [
            '{',
            f'    npt_object_id {var};',
            f'    npt_decode_uint64_t(dec, &{var});',
            *[f'    {line}' for line in body_lines],
            '}',
        ]

    def _decode_handle(self, field, acc, prefix, alloc_temp,
                       is_param=False):
        if field.is_com_handle:
            if field.indirection == 2:
                # Both input and output arrays go through the COM handle path
                return self._decode_output_com_handle(field, acc, alloc_temp,
                                                      prefix, is_param)
            if field.indirection >= 1:
                # Input pointer handle: decode wire ID and convert via project
                # hook. On host (alloc_temp=True), acc is `args->Foo`. The
                # host's npt_object_from_id is a no-op cast so the raw ID
                # stays in the field for the replace pass to convert later.
                # On guest (alloc_temp=False), this path is unreachable for
                # input handles since decode_output_param skips them.
                return self._decode_id_block(
                    [f'{acc} = ({field.type_name} *)npt_object_from_id(_id);'])
            # Value-type COM handle: same convert-via-hook pattern
            return self._decode_id_block(
                [f'{acc} = ({field.type_name})(uintptr_t)npt_object_from_id(_id);'])
        elif field.is_win32_handle or field.is_event_handle:
            # Event handles are wire-identical to win32 handles on decode.
            if field.indirection >= 1 and field.output:
                # Output handle pointer: decode into *pHandle via project hook.
                return self._decode_id_block([
                    f'if ({acc})',
                    f'    *{acc} = ({field.type_name})(uintptr_t)npt_win32_handle_from_id(_id);',
                ])
            if field.indirection >= 1:
                # Input pointer to win32 handle (rare): decode wire ID into
                # the pointer storage. Host's replace pass converts later.
                return [f'npt_decode_win32_handle(dec, (npt_object_id *)&{acc});']
            # Value-type Win32 handle: same convert-via-hook pattern.
            return self._decode_id_block(
                [f'{acc} = ({field.type_name})(uintptr_t)npt_win32_handle_from_id(_id);'])
        return [f'/* unknown handle type for {field.name} */']

    def _decode_output_com_handle(self, field, acc, alloc_temp, prefix='',
                                  is_param=False):
        """Decode for a double-pointer COM handle (void** or Interface**).

        Despite the name, this is also reached for INPUT arrays of COM
        handles (e.g., ID3D11DeviceContext::OMSetRenderTargets's
        ppRenderTargetViews). For inputs we must consume the handle IDs
        from the wire; for outputs we just allocate empty slots and let the
        underlying COM call fill them in.
        """
        count_expr = self._get_count_expr(field, prefix)
        if alloc_temp:
            if count_expr:
                # Array of COM handle pointers
                if field.input:
                    # INPUT array — wire format: array_count, then N handle ids.
                    # Encoder writes 0 when the input pointer is NULL.
                    cnt = self._register_counted_array(field, count_expr)
                    return [
                        f'{cnt} = npt_decode_array_count_unchecked(dec);',
                        f'{self._has_var(cnt)} = {cnt} != 0;',
                        f'if ({cnt}) {{',
                        f'    {acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof(void *), {cnt});',
                        f'    if (!{acc}) return;',
                        f'    for (uint64_t _i = 0; _i < {cnt}; _i++) {{',
                        f'        npt_object_id _id;',
                        f'        npt_decode_uint64_t(dec, &_id);',
                        f'        {acc}[_i] = npt_object_from_id(_id);',
                        f'    }}',
                        f'}} else {{',
                        f'    {acc} = NULL;',
                        f'}}',
                    ]
                # OUTPUT-only array — alloc empty slots for the COM call to fill
                return [
                    f'if ({count_expr}) {{',
                    f'    {acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof(void *), {count_expr});',
                    f'    if (!{acc}) return;',
                    f'    memset({acc}, 0, sizeof(void *) * {count_expr});',
                    f'}} else {{',
                    f'    {acc} = NULL;',
                    f'}}',
                ]
            # Single double-pointer COM handle (e.g., ppDevice).
            # Almost always output-only, but if it's marked input the wire
            # would carry one ID — handle that case too.
            if field.input:
                return [
                    f'{acc} = npt_cs_decoder_alloc_temp(dec, sizeof(void *));',
                    f'if (!{acc}) return;',
                    *self._decode_id_block([f'*{acc} = npt_object_from_id(_id);']),
                ]
            return [
                f'{acc} = npt_cs_decoder_alloc_temp(dec, sizeof(void *));',
                f'if (!{acc}) return;',
                f'*{acc} = NULL;',
            ]
        # Guest-side reply decode
        if count_expr:
            cap = self.reply_capacity(field, acc)
            return [
                f'{{',
                f'    const uint64_t _count = npt_decode_array_count_unchecked(dec);',
                *(f'    {l}' for l in self._reply_cap_check('_count', cap)),
                f'    for (uint64_t _i = 0; _i < _count && {acc}; _i++) {{',
                f'        npt_object_id _out_id;',
                f'        npt_decode_uint64_t(dec, &_out_id);',
                f'        {acc}[_i] = npt_object_from_id(_out_id);',
                f'    }}',
                f'}}',
            ]
        return self._decode_id_block([
            f'if ({acc})',
            f'    *{acc} = npt_object_from_id(_out_id);',
        ], var='_out_id')

    @classmethod
    def _decode_contiguous(cls, acc, alloc_temp, var, decode_fn, cast,
                           cap=None):
        """Decode a contiguous byte sequence (string, wstring, or blob).
        On the guest it lands in the caller's buffer, which holds `cap`
        bytes (reply_capacity)."""
        if alloc_temp:
            return [
                f'{{',
                f'    const uint64_t {var} = npt_decode_array_count_unchecked(dec);',
                f'    if ({var}) {{',
                f'        {acc} = npt_cs_decoder_alloc_temp(dec, {var});',
                f'        if (!{acc}) return;',
                f'        {decode_fn}(dec, {cast}{acc}, {var});',
                f'    }} else {{',
                f'        {acc} = NULL;',
                f'    }}',
                f'}}',
            ]
        return [
            f'{{',
            f'    const uint64_t {var} = npt_decode_array_count_unchecked(dec);',
            *(f'    {l}' for l in cls._reply_cap_check(var, cap)),
            f'    if ({var})',
            f'        {decode_fn}(dec, {cast}{acc}, {var});',
            f'}}',
        ]

    def _decode_string(self, field, acc, alloc_temp):
        cap = None if alloc_temp else self.reply_capacity(field, acc)
        if self.reg.is_wstring_type(field):
            # The wire counts a wide string's bytes, its count WCHARs.
            if cap is not None:
                cap = f'{cap} * sizeof(WCHAR)'
            return self._decode_contiguous(acc, alloc_temp,
                '_wstr_size', 'npt_decode_wchar_array', '(WCHAR *)', cap)
        return self._decode_contiguous(acc, alloc_temp,
            '_str_size', 'npt_decode_char_array', '(char *)', cap)

    def _decode_blob(self, field, acc, prefix, alloc_temp):
        count_expr = self._get_count_expr(field, prefix)
        if not alloc_temp or count_expr is None:
            cap = None if alloc_temp else self.reply_capacity(field, acc)
            return self._decode_contiguous(acc, alloc_temp,
                '_blob_size', 'npt_decode_blob_array', '(void *)', cap)
        cnt = self._register_counted_array(field, count_expr)
        return [
            f'{cnt} = npt_decode_array_count_unchecked(dec);',
            f'{self._has_var(cnt)} = {cnt} != 0;',
            f'if ({cnt}) {{',
            f'    {acc} = npt_cs_decoder_alloc_temp(dec, {cnt});',
            f'    if (!{acc}) return;',
            f'    npt_decode_blob_array(dec, (void *){acc}, {cnt});',
            f'}} else {{',
            f'    {acc} = NULL;',
            f'}}',
        ]

    def _decode_string_array(self, field, acc, prefix, alloc_temp, is_wide):
        # The char variant terminates each string as the wide one does,
        # so the callee's strlen stays inside the buffer.
        decode_fn = 'npt_decode_wchar_array' if is_wide else 'npt_decode_char_array'
        cast = '(WCHAR *)' if is_wide else '(char *)'
        if alloc_temp:
            cnt = self._register_counted_array(
                field, self._get_count_expr(field, prefix))
            return [
                f'{cnt} = npt_decode_array_count_unchecked(dec);',
                f'{self._has_var(cnt)} = {cnt} != 0;',
                f'if ({cnt}) {{',
                f'    {acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof(void *), {cnt});',
                f'    if (!{acc}) return;',
                f'    for (uint64_t _i = 0; _i < {cnt}; _i++) {{',
                f'        const uint64_t _slen = npt_decode_array_count_unchecked(dec);',
                f'        if (_slen) {{',
                f'            {acc}[_i] = npt_cs_decoder_alloc_temp(dec, _slen);',
                f'            if (!{acc}[_i]) return;',
                f'            {decode_fn}(dec, {cast}{acc}[_i], _slen);',
                f'        }} else {{',
                f'            {acc}[_i] = NULL;',
                f'        }}',
                f'    }}',
                f'}} else {{',
                f'    {acc} = NULL;',
                f'}}',
            ]
        # The guest would write each string into a buffer of the caller's
        # whose size nothing gives: no reply can be bounded.
        raise ValueError(
            f'{self._context}: output string array {field.name} has strings '
            f'of a length only the reply gives, so nothing bounds what the '
            f'guest writes; mark the method unsupported')

    def _decode_pointer(self, field, acc, prefix, alloc_temp,
                        is_param=False):
        count_expr = self._get_count_expr(field, prefix)

        # T**+count where T is a struct/union: allocate N inner-pointer
        # slots, then allocate one inner struct per slot and decode into it.
        # acc is the T** field; each acc[i] ends up as a T*.  Only the
        # host-side (alloc_temp=True) path is supported — output T** with
        # count doesn't occur in the registry today.
        if field.indirection >= 2 and count_expr is not None and not field.is_handle \
                and alloc_temp:
            cnt = self._register_counted_array(field, count_expr)
            return [
                f'{self._has_var(cnt)} = 0;',
                f'if (npt_decode_counted_pointer_count(dec, &{cnt})) {{',
                f'    {self._has_var(cnt)} = 1;',
                f'    {acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof({field.type_name} *), {cnt} ? {cnt} : 1);',
                f'    if (!{acc}) return;',
                *([f'    if (!{cnt}) memset((void *){acc}, 0, sizeof({field.type_name} *));']
                  if self.is_host else []),
                f'    for (uint32_t _i = 0; _i < (uint32_t){cnt}; _i++) {{',
                f'        {field.type_name} *_elem = npt_cs_decoder_alloc_temp(dec, sizeof({field.type_name}));',
                f'        if (!_elem) return;',
                f'        npt_decode_{field.type_name}(dec, _elem);',
                f'        (({field.type_name} **){acc})[_i] = _elem;',
                f'    }}',
                f'}} else {{',
                f'    {acc} = NULL;',
                f'}}',
            ]

        if count_expr is None:
            # Simple pointer (no size at all) — uses presence prefix
            if alloc_temp:
                null_lines = [f'    {acc} = NULL;']
                if not field.optional:
                    null_lines.append(f'    npt_cs_decoder_set_fatal(dec); /* non-optional pointer is NULL */')
                    if is_param:
                        # Stop rather than only flag: the output-sizing code
                        # after the parameters dereferences these pointers.
                        null_lines.append(f'    return;')
                return [
                    f'if (npt_decode_simple_pointer(dec)) {{',
                    f'    {acc} = npt_cs_decoder_alloc_temp(dec, sizeof({field.type_name}));',
                    f'    if (!{acc}) return;',
                    f'    npt_decode_{field.type_name}(dec, ({field.type_name} *){acc});',
                    f'}} else {{',
                    *null_lines,
                    f'}}',
                ]
            else:
                return [
                    f'if (npt_decode_simple_pointer(dec)) {{',
                    f'    if ({acc})',
                    f'        npt_decode_{field.type_name}(dec, ({field.type_name} *){acc});',
                    f'}}',
                ]

        base = self.reg.resolve_alias_chain(field.type_name)
        if alloc_temp:
            # The encoder writes 0 for a NULL pointer, the present-zero
            # marker for a non-NULL one with count 0, N otherwise.  A NULL
            # array with a non-zero count is the callee's to judge (D3D11
            # textures without initial data), a present one is checked
            # against the count by counted_array_checks.
            cnt = self._register_counted_array(field, count_expr)
            if base in PRIMITIVE_NAMES or field.is_enum:
                elem = [
                    f'    npt_decode_{field.type_name}_array(dec, '
                    f'({field.type_name} *){acc}, {cnt});',
                ]
            else:
                elem = [
                    f'    for (uint32_t _i = 0; _i < (uint32_t){cnt}; _i++)',
                    f'        npt_decode_{field.type_name}(dec, '
                    f'({field.type_name} *)&{acc}[_i]);',
                ]
            return [
                f'{self._has_var(cnt)} = 0;',
                f'if (npt_decode_counted_pointer_count(dec, &{cnt})) {{',
                f'    {self._has_var(cnt)} = 1;',
                f'    {acc} = npt_cs_decoder_alloc_temp_array(dec, '
                f'sizeof({field.type_name}), {cnt} ? {cnt} : 1);',
                f'    if (!{acc}) return;',
                *([f'    /* Present but empty: a callee that walks it anyway '
                   f'reads zeros, not the previous command. */',
                   f'    if (!{cnt}) memset((void *){acc}, 0, sizeof({field.type_name}));']
                  if self.is_host else []),
                *elem,
                f'}} else {{',
                f'    {acc} = NULL;',
                f'}}',
            ]
        else:
            # Into the caller's buffer: a NULL one has room for nothing.
            check = [f'    {l}' for l in self._reply_cap_check(
                '_count', self.reply_capacity(field, acc))]
            if base in PRIMITIVE_NAMES or field.is_enum:
                return [
                    f'{{',
                    f'    const uint64_t _count = npt_decode_array_count_unchecked(dec);',
                    *check,
                    f'    if (_count)',
                    f'        npt_decode_{field.type_name}_array(dec, ({field.type_name} *){acc}, _count);',
                    f'}}',
                ]
            else:
                return [
                    f'{{',
                    f'    const uint64_t _count = npt_decode_array_count_unchecked(dec);',
                    *check,
                    f'    for (uint64_t _i = 0; _i < _count; _i++)',
                    f'        npt_decode_{field.type_name}(dec, ({field.type_name} *)&{acc}[_i]);',
                    f'}}',
                ]

    def _decode_fixed_array(self, field, acc, prefix, inline_storage=True):
        """Decode a fixed-size array.

        When ``inline_storage=True`` (struct fields, e.g., ``val->Transform``),
        the storage is part of the parent struct so we just write into it.

        When ``inline_storage=False`` (command args, e.g., ``args->ColorRGBA``),
        ``c_type`` bumped the field's indirection to 1 in the generated args
        struct, so the field is a NULL pointer that needs temp storage allocated
        before we can decode into it.
        """
        count_expr = self._get_count_expr(field, prefix)
        base = self.reg.resolve_alias_chain(field.type_name)
        # Optional input fixed arrays carry count=N+data or count=0 (caller
        # passed NULL).  Only command params, never embedded struct fields.
        optional_input = field.optional and not inline_storage
        if base in PRIMITIVE_NAMES or field.is_enum:
            if inline_storage:
                return [
                    f'(void)npt_decode_array_count(dec, {count_expr});',
                    f'npt_decode_{field.type_name}_array(dec, ({field.type_name} *){acc}, {count_expr});',
                ]
            if optional_input:
                return [
                    f'{{',
                    f'    const uint64_t _count = npt_decode_array_count_unchecked(dec);',
                    f'    if (_count) {{',
                    f'        if (_count != ({count_expr})) {{ npt_cs_decoder_set_fatal(dec); return; }}',
                    f'        {acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof({field.type_name}), ({count_expr}));',
                    f'        if (!{acc}) return;',
                    f'        npt_decode_{field.type_name}_array(dec, ({field.type_name} *){acc}, {count_expr});',
                    f'    }} else {{',
                    f'        {acc} = NULL;',
                    f'    }}',
                    f'}}',
                ]
            return [
                f'(void)npt_decode_array_count(dec, {count_expr});',
                f'{acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof({field.type_name}), ({count_expr}));',
                f'if (!{acc}) return;',
                f'npt_decode_{field.type_name}_array(dec, ({field.type_name} *){acc}, {count_expr});',
            ]
        else:
            if inline_storage:
                return [
                    f'(void)npt_decode_array_count(dec, {count_expr});',
                    f'for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                    f'    npt_decode_{field.type_name}(dec, ({field.type_name} *)&{acc}[_i]);',
                ]
            if optional_input:
                return [
                    f'{{',
                    f'    const uint64_t _count = npt_decode_array_count_unchecked(dec);',
                    f'    if (_count) {{',
                    f'        if (_count != ({count_expr})) {{ npt_cs_decoder_set_fatal(dec); return; }}',
                    f'        {acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof({field.type_name}), ({count_expr}));',
                    f'        if (!{acc}) return;',
                    f'        for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                    f'            npt_decode_{field.type_name}(dec, ({field.type_name} *)&{acc}[_i]);',
                    f'    }} else {{',
                    f'        {acc} = NULL;',
                    f'    }}',
                    f'}}',
                ]
            return [
                f'(void)npt_decode_array_count(dec, {count_expr});',
                f'{acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof({field.type_name}), ({count_expr}));',
                f'if (!{acc}) return;',
                f'for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                f'    npt_decode_{field.type_name}(dec, ({field.type_name} *)&{acc}[_i]);',
            ]

    # The most bytes an output array the host allocates from a count the
    # guest sent may take.  The allocation is zeroed before the callee
    # writes it, so an unchecked count would have the host commit up to the
    # decoder's whole temp pool for one small command.  No API output comes
    # near it: the largest are D3D12 subresource footprints and tilings,
    # bounded by D3D12_REQ_SUBRESOURCES (30720) elements of a few dozen
    # bytes, and private data.
    OUTPUT_ARRAY_MAX_BYTES = '(UINT64_C(64) << 20)'

    @classmethod
    def _alloc_temp_guarded(cls, acc, cond, alloc_call, memset_size, ind,
                            count=None, elem_size='1'):
        """Emit an ``if (cond) { bound; alloc; check; memset } else { acc = NULL }``
        block.  ``count`` elements of ``elem_size`` bytes are refused (the
        call fails as malformed) past OUTPUT_ARRAY_MAX_BYTES."""
        bound = []
        if count is not None:
            bound = [
                f'{ind}    if ((uint64_t)({count}) > {cls.OUTPUT_ARRAY_MAX_BYTES} / {elem_size}) {{',
                f'{ind}        npt_cs_decoder_set_fatal(dec);',
                f'{ind}        return;',
                f'{ind}    }}',
            ]
        return '\n'.join([
            f'{ind}if ({cond}) {{',
            *bound,
            f'{ind}    {acc} = {alloc_call};',
            f'{ind}    if (!{acc}) return;',
            f'{ind}    memset({acc}, 0, {memset_size});',
            f'{ind}}} else {{',
            f'{ind}    {acc} = NULL;',
            f'{ind}}}',
        ])

    def _decode_output_alloc(self, field, prefix, indent=1):
        """For output-only params on host decode: just allocate temp storage."""
        acc = self._acc(field, prefix)
        ind = '    ' * indent
        if field.indirection == 2 and field.is_com_handle:
            count_expr = self._get_count_expr(field, prefix)
            if count_expr:
                return self._alloc_temp_guarded(
                    acc, count_expr,
                    f'npt_cs_decoder_alloc_temp_array(dec, sizeof(void *), {count_expr})',
                    f'sizeof(void *) * {count_expr}', ind,
                    count=count_expr, elem_size='sizeof(void *)')
            return '\n'.join([
                f'{ind}{acc} = npt_cs_decoder_alloc_temp(dec, sizeof(void *));',
                f'{ind}if (!{acc}) return;',
                f'{ind}*{acc} = NULL;',
            ])
        if field.indirection == 1 and field.output:
            # Use the size field if available (for blob outputs like void* with size)
            size_expr = self._get_count_expr(field, prefix)
            cap = (f'\n{ind}{prefix}_cap_{field.name} = {acc} ? '
                   f'(uint64_t)({size_expr}) : 0;'
                   if self.has_output_capacity(field) else '')
            if size_expr and field.type_name in ('void', 'VOID'):
                return self._alloc_temp_guarded(
                    acc, size_expr,
                    f'npt_cs_decoder_alloc_temp(dec, {size_expr})',
                    size_expr, ind, count=size_expr) + cap
            if size_expr:
                return self._alloc_temp_guarded(
                    acc, size_expr,
                    f'npt_cs_decoder_alloc_temp_array(dec, sizeof({field.type_name}), {size_expr})',
                    f'sizeof({field.type_name}) * {size_expr}', ind,
                    count=size_expr,
                    elem_size=f'sizeof({field.type_name})') + cap
            # Unsized void* output (e.g. ID3D11Device3::ReadFromSubresource
            # pDstData): nothing tells the host how much the callee writes,
            # so no allocation can hold it.  The call is rejected.
            if field.type_name in ('void', 'VOID'):
                return '\n'.join([
                    f'{ind}/* {field.name} ({field.type_name}) is not serializable */',
                    f'{ind}npt_cs_decoder_set_fatal(dec);',
                    f'{ind}return;',
                ])
            elem_size = f'sizeof({field.type_name})'
            return '\n'.join([
                f'{ind}{acc} = npt_cs_decoder_alloc_temp(dec, {elem_size});',
                f'{ind}if (!{acc}) return;',
                f'{ind}memset({acc}, 0, {elem_size});',
            ])
        # Fixed-size output array: c_type bumps indirection to 1 in the args
        # struct, so the field is a NULL pointer at decode time.  The reply
        # encoder reads `count` elements unconditionally — back it with temp
        # storage before the original is called.
        if field.indirection == 0 and field.is_fixed_array and field.output:
            count_expr = self._get_count_expr(field, prefix)
            return '\n'.join([
                f'{ind}{acc} = npt_cs_decoder_alloc_temp_array(dec, sizeof({field.type_name}), {count_expr});',
                f'{ind}if (!{acc}) return;',
                f'{ind}memset({acc}, 0, sizeof({field.type_name}) * ({count_expr}));',
            ])
        # Output T** that isn't a COM handle: the original writes `*acc =
        # <ptr>`, so allocate one pointer slot.  A count (when present)
        # describes the data behind the slot, not the slot itself.
        if field.indirection == 2 and field.output:
            return '\n'.join([
                f'{ind}{acc} = npt_cs_decoder_alloc_temp(dec, sizeof(void *));',
                f'{ind}if (!{acc}) return;',
                f'{ind}*{acc} = NULL;',
            ])
        return f'{ind}/* skip {prefix}{field.name} (output only, no alloc needed) */'

    # ------------------------------------------------------------------
    # Internal: condition wrapping
    # ------------------------------------------------------------------

    def _wrap_condition(self, field, lines, prefix, indent):
        """Wrap generated lines in a condition check if field has one."""
        prefix = self._sibling_prefix(prefix)
        if not lines:
            return ''

        ind = '    ' * indent
        code = '\n'.join(f'{ind}{line}' for line in lines)

        cond = field.condition
        if cond is None:
            return code
        if cond is False:
            return f'{ind}/* {field.name}: condition=false, always skip */'
        if isinstance(cond, str):
            # Replace self. with the struct accessor
            c_expr = cond.replace('self.', prefix)
            return f'{ind}if ({c_expr}) {{\n{code}\n{ind}}}'
        return code

    # ------------------------------------------------------------------
    # Handle replacement pass
    # ------------------------------------------------------------------

    def replace_handle_field(self, field: NptField, prefix: str,
                             indent: int = 1, param: bool = False) -> str:
        """
        Generate handle replacement code for a field.
        Walks nested structs to replace COM/Win32 object IDs with real pointers.
        Called on host side after decode, before dispatch.  ``param`` marks
        a method's or function's own parameter (not a struct member): one
        that is not optional must name an object (see _required_object).
        """
        inner = self._anonymous_inner_fields(field)
        if inner is not None:
            arm_prefix = prefix
            if field.type_ref.category == Category.UNION:
                arm_prefix = self._anon_union_arm_prefix(field, prefix,
                                                         const=False)
            return '\n'.join(p for p in
                             (self.replace_handle_field(f, arm_prefix, indent)
                              for f in inner) if p)
        lines = self._replace_handle_field_impl(field, prefix, param)
        return self._wrap_condition(field, lines, prefix, indent)

    @staticmethod
    def _required_object(acc: str, when: Optional[str] = None,
                         member: bool = False) -> list:
        """A required object parameter which resolves to NULL -- id 0 as
        much as an id the context does not know -- is a miss: the call is
        dropped or goes fatal as for an unknown id, so that the back end
        is never handed NULL where the API does not allow it.  ``when``,
        a C expression, limits that to when the API requires it.  A
        structure's handle pass (``member``) sees the dispatch context only
        as a declaration, so it records the miss through the context."""
        cond = f'({when}) && !{acc}' if when else f'!{acc}'
        note = ('npt_cs_handle_note_miss(ctx);' if member else
                'npt_cs_decoder_note_handle_miss(ctx->decoder);')
        return [f'if ({cond})', f'    {note}']

    @staticmethod
    def _lookup_fn(required: bool, obj_type: str) -> str:
        """The host lookup for an object argument.  A typed lookup waits
        for a Create another ring has yet to register; an IUnknown-typed
        one does not (it is permissive), so a required one -- which the
        call cannot do without -- asks to wait as well."""
        if required and obj_type == 'NPT_OBJECT_TYPE_IUNKNOWN':
            return 'npt_cs_handle_lookup_wait'
        return 'npt_cs_handle_lookup'

    def _required_objects_when(self, field: NptField, prefix: str):
        """The overlay's ``required_objects`` on `field`: None when not
        required, '' when always, else the C condition."""
        req = field.required_objects
        if not req:
            return None
        if req is True:
            return ''
        return req.replace('self.', self._sibling_prefix(prefix))

    def _replace_handle_field_impl(self, field: NptField, prefix: str,
                                   param: bool = False) -> list:
        """Return raw (un-indented) lines for the handle-replace pass on a
        single named field.  ``replace_handle_field`` wraps the result with
        ``_wrap_condition`` so per-arm overlay conditions gate execution the
        same way they do for sizeof/encode/decode."""
        acc = self._acc(field, prefix)
        # A struct member, or each element of an array, is required only
        # where the overlay says so (required_objects); a parameter is
        # unless it is optional.
        when = self._required_objects_when(field, prefix)
        required = (param and not field.optional) or when is not None

        # COM handle field — replace raw object ID with real pointer
        if field.is_com_handle:
            if field.indirection == 2 and field.output:
                return []  # output handles don't need replacement
            obj_type = self._object_type_for_field(field)
            if field.indirection == 2 and field.input and field.count is not None:
                # Input array of COM handles (e.g. ppRenderTargetViews):
                # iterate and replace each element.  The decoder filled the
                # array with raw object ids cast to void*.  NULL elements
                # are legal (unbinding a slot) unless required_objects.
                count_expr = self._get_count_expr(field, prefix)
                if count_expr and when is not None:
                    return [
                        f'if ({acc}) {{',
                        f'    for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++) {{',
                        f'        {acc}[_i] = {self._lookup_fn(True, obj_type)}(ctx,',
                        f'            (npt_object_id)(uintptr_t){acc}[_i], {obj_type});',
                        *(f'        {line}' for line in
                          self._required_object(f'{acc}[_i]', when or None,
                                                member=not param)),
                        f'    }}',
                        f'}}',
                    ]
                if count_expr:
                    return [
                        f'if ({acc}) {{',
                        f'    for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                        f'        {acc}[_i] = npt_cs_handle_lookup(ctx,',
                        f'            (npt_object_id)(uintptr_t){acc}[_i], {obj_type});',
                        f'}}',
                    ]
                return []
            if field.indirection >= 1:
                # Pointer field: decode stored npt_object_id in the pointer
                fn = self._lookup_fn(required and field.indirection == 1,
                                     obj_type)
                lines = [f'{acc} = {fn}(ctx, '
                         f'(npt_object_id)(uintptr_t){acc}, {obj_type});']
                if required and field.indirection == 1:
                    lines += self._required_object(acc, when or None,
                                                member=not param)
                return lines
            # Value field: the uint64_t IS the object ID
            return [f'{acc} = (uintptr_t)npt_cs_handle_lookup(ctx, '
                    f'(npt_object_id){acc}, {obj_type});']

        # Win32 handle field (event handles share the same wire form but use a
        # distinct replace hook: npt_event_handle_replace maps an unregistered
        # id to NULL, whereas npt_win32_handle_replace falls back to identity).
        if field.is_win32_handle or field.is_event_handle:
            if field.output and not field.input:
                return []  # output-only handles don't need replacement
            replace_fn = ('npt_event_handle_replace' if field.is_event_handle
                          else 'npt_win32_handle_replace')
            if field.indirection >= 1:
                return [f'{acc} = {replace_fn}(ctx, '
                        f'(npt_object_id)(uintptr_t){acc});']
            return [f'{acc} = ({field.type_name})(uintptr_t){replace_fn}(ctx, '
                    f'(npt_object_id){acc});']

        # Interface ref without explicit handle annotation
        if field.indirection >= 1 and self.reg.is_interface_type(field.type_name):
            obj_type = f'NPT_OBJECT_TYPE_{field.type_name.upper()}'
            fn = self._lookup_fn(required and field.indirection == 1, obj_type)
            lines = [f'{acc} = {fn}(ctx, '
                     f'(npt_object_id)(uintptr_t){acc}, {obj_type});']
            if required and field.indirection == 1:
                lines += self._required_object(acc, when or None,
                                                member=not param)
            return lines

        # Struct/union value that might contain handles — recurse
        if field.indirection == 0 and (field.is_struct or field.is_union):
            if self._type_might_contain_handle(field.type_ref):
                return [f'npt_replace_{field.type_name}_handle(ctx, &{acc});']
            return []

        # Pointer to struct that might contain handles
        if field.indirection == 1 and field.count is None and \
                (field.is_struct or field.is_union):
            if self._type_might_contain_handle(field.type_ref):
                return [
                    f'if ({acc})',
                    f'    npt_replace_{field.type_name}_handle(ctx, ({field.type_name} *){acc});',
                ]
            return []

        # Array of structs that might contain handles
        if field.indirection == 1 and field.count is not None and \
                (field.is_struct or field.is_union):
            if self._type_might_contain_handle(field.type_ref):
                count_expr = self._get_count_expr(field, prefix)
                if count_expr:
                    return [
                        f'if ({acc}) {{',
                        f'    for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                        f'        npt_replace_{field.type_name}_handle(ctx, &(({field.type_name} *){acc})[_i]);',
                        f'}}',
                    ]
            return []

        # Array of pointers to structs that might contain handles
        # (T**+count, e.g. D3D12_GENERIC_PROGRAM_DESC.ppSubobjects).
        # acc[_i] is already T*, so pass it directly to npt_replace_<T>_handle.
        if field.indirection >= 2 and field.count is not None and not field.is_handle \
                and (field.is_struct or field.is_union):
            if self._type_might_contain_handle(field.type_ref):
                count_expr = self._get_count_expr(field, prefix)
                if count_expr:
                    return [
                        f'if ({acc}) {{',
                        f'    for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                        f'        npt_replace_{field.type_name}_handle(ctx, ({field.type_name} *){acc}[_i]);',
                        f'}}',
                    ]
            return []

        # Fixed-size embedded array of structs with handles
        if field.indirection == 0 and field.is_fixed_array and \
                (field.is_struct or field.is_union):
            if self._type_might_contain_handle(field.type_ref):
                count_expr = self._get_count_expr(field, prefix)
                return [
                    f'for (uint32_t _i = 0; _i < (uint32_t)({count_expr}); _i++)',
                    f'    npt_replace_{field.type_name}_handle(ctx, &{acc}[_i]);',
                ]
            return []

        return []

    def register_output_handle_field(self, field: NptField, prefix: str,
                                     indent: int = 1,
                                     riid_expr: Optional[str] = None,
                                     canonical: bool = False) -> str:
        """
        Generate handle registration code for an output COM handle field.
        Called on host side after the dispatched method returns so the
        produced COM pointers are entered in the context object table.

        When `riid_expr` is non-None and the field's type is void (the
        classic riid-based Create pattern, e.g. QueryInterface or
        D3D12CreateDevice), the emitted code resolves the type at
        runtime via `npt_object_type_from_iid`.  Otherwise void* outputs
        without a riid are skipped -- the consumer's override must
        register them.  Static-type outputs always emit direct
        registration with the compile-time type.
        """
        if not field.output:
            return ''
        if not field.is_com_handle:
            return ''

        inner = self._anonymous_inner_fields(field)
        if inner is not None:
            return '\n'.join(p for p in
                             (self.register_output_handle_field(
                                 f, prefix, indent, riid_expr, canonical)
                              for f in inner) if p)

        acc = self._acc(field, prefix)
        ind = '    ' * indent

        if field.type_name in ('void', 'VOID'):
            # riid + void** pattern: resolve the riid at runtime.  The
            # guest_id was decoded from the command body earlier; we
            # register {guest_id -> host_ptr} so subsequent method
            # dispatches against that id find the dxvk pointer.
            if riid_expr is None:
                return ''
            if field.indirection != 2:
                return ''
            if canonical:
                return (
                    f'{ind}if ({acc})\n'
                    f'{ind}    npt_cs_handle_register_canonical_guest_id(ctx, '
                    f'{prefix}_guest_id_{field.name}, *{acc},\n'
                    f'{ind}        npt_object_type_from_iid({riid_expr}), '
                    f'&{prefix}_ref_{field.name});'
                )
            return (
                f'{ind}if ({acc} && *{acc})\n'
                f'{ind}    npt_cs_handle_register_guest_id(ctx, '
                f'{prefix}_guest_id_{field.name}, *{acc},\n'
                f'{ind}        npt_object_type_from_iid({riid_expr}));\n'
                f'{ind}else if ({acc})\n'
                f'{ind}    npt_cs_handle_register_failed_guest_id(ctx, '
                f'{prefix}_guest_id_{field.name});'
            )

        obj_type = self._object_type_for_field(field)

        # Output double-pointer: either Create* returning a single object
        # (T **pp) or Create* returning an array (T ***pp + count).  A
        # canonical method answers each slot's registered id into the
        # command's reply refs instead of recording a failed id.
        if field.indirection == 2 and canonical:
            count_expr = self._get_count_expr(field, prefix)
            if count_expr:
                return (f'{ind}if ({acc} && {prefix}_guest_ids_{field.name}) {{\n'
                        f'{ind}    const uint32_t _n = '
                        f'{prefix}_guest_id_count_{field.name};\n'
                        f'{ind}    for (uint32_t _i = 0; _i < _n; _i++)\n'
                        f'{ind}        npt_cs_handle_register_canonical_guest_id(ctx,\n'
                        f'{ind}            {prefix}_guest_ids_{field.name}[_i], '
                        f'{acc}[_i], {obj_type}, '
                        f'&{prefix}_refs_{field.name}[_i]);\n'
                        f'{ind}}}')
            return (f'{ind}if ({acc})\n'
                    f'{ind}    npt_cs_handle_register_canonical_guest_id(ctx, '
                    f'{prefix}_guest_id_{field.name}, *{acc}, {obj_type}, '
                    f'&{prefix}_ref_{field.name});')
        if field.indirection == 2:
            count_expr = self._get_count_expr(field, prefix)
            if count_expr:
                # A slot the call left NULL still has a guest id in use;
                # its failed record answers lookups that would otherwise
                # wait for a registration that never comes.
                return (f'{ind}if ({acc} && {prefix}_guest_ids_{field.name}) {{\n'
                        f'{ind}    const uint32_t _n = '
                        f'{prefix}_guest_id_count_{field.name};\n'
                        f'{ind}    for (uint32_t _i = 0; _i < _n; _i++) {{\n'
                        f'{ind}        if ({acc}[_i])\n'
                        f'{ind}            npt_cs_handle_register_guest_id(ctx,\n'
                        f'{ind}                {prefix}_guest_ids_{field.name}[_i], '
                        f'{acc}[_i], {obj_type});\n'
                        f'{ind}        else\n'
                        f'{ind}            npt_cs_handle_register_failed_guest_id(ctx,\n'
                        f'{ind}                {prefix}_guest_ids_{field.name}[_i]);\n'
                        f'{ind}    }}\n'
                        f'{ind}}}')
            return (f'{ind}if ({acc} && *{acc})\n'
                    f'{ind}    npt_cs_handle_register_guest_id(ctx, '
                    f'{prefix}_guest_id_{field.name}, *{acc}, {obj_type});\n'
                    f'{ind}else if ({acc})\n'
                    f'{ind}    npt_cs_handle_register_failed_guest_id(ctx, '
                    f'{prefix}_guest_id_{field.name});')

        return ''

    def register_failed_output_handles(self, params, prefix: str,
                                       indent: int = 3) -> str:
        """
        Emit, for every output COM handle among `params`, the
        failed-object registration for each guest-minted id.  Used on the
        dispatch paths that drop a call before the backend runs, so the
        ids the guest already hands around are answered instead of
        waited for.
        """
        ind = '    ' * indent
        lines = []
        for p in params:
            if not p.output or not p.is_com_handle:
                continue
            inner = self._anonymous_inner_fields(p)
            fields = inner if inner is not None else [p]
            for f in fields:
                if f.indirection != 2:
                    continue
                if self._get_count_expr(f, prefix):
                    lines += [
                        f'{ind}for (uint32_t _i = 0; '
                        f'_i < {prefix}_guest_id_count_{f.name}; _i++)',
                        f'{ind}    npt_cs_handle_register_failed_guest_id('
                        f'ctx, {prefix}_guest_ids_{f.name}[_i]);',
                    ]
                    continue
                lines.append(f'{ind}npt_cs_handle_register_failed_guest_id('
                             f'ctx, {prefix}_guest_id_{f.name});')
        return '\n'.join(lines)

    def release_output_handles(self, params, prefix: str,
                               canonical: bool = False,
                               indent: int = 5) -> str:
        """
        Emit, for every output COM handle among `params`, the release of
        the registration the call made for it: the id each slot is
        registered under (a canonical method's reply refs, else the id the
        guest minted), skipping 0.  Used when the call's reply was cut at
        its window: the guest then fails the call and never learns of the
        objects, so the host undoes their registrations, as the guest's
        COM_RELEASE of each would, instead of holding them for the
        context's lifetime under ids the guest has dropped.
        """
        ind = '    ' * indent
        lines = []
        for p in params:
            if not p.output or not p.is_com_handle:
                continue
            inner = self._anonymous_inner_fields(p)
            for f in (inner if inner is not None else [p]):
                if f.indirection != 2:
                    continue
                if self._get_count_expr(f, prefix):
                    ids = (f'{prefix}_refs_{f.name}' if canonical
                           else f'{prefix}_guest_ids_{f.name}')
                    elem = f'{ids}[_i].id' if canonical else f'{ids}[_i]'
                    lines += [
                        f'{ind}if ({ids}) {{',
                        f'{ind}    for (uint32_t _i = 0; '
                        f'_i < {prefix}_guest_id_count_{f.name}; _i++) {{',
                        f'{ind}        if ({elem})',
                        f'{ind}            npt_cs_handle_release_guest_id('
                        f'ctx, {elem});',
                        f'{ind}    }}',
                        f'{ind}}}',
                    ]
                    continue
                one = (f'{prefix}_ref_{f.name}.id' if canonical
                       else f'{prefix}_guest_id_{f.name}')
                lines += [f'{ind}if ({one})',
                          f'{ind}    npt_cs_handle_release_guest_id(ctx, {one});']
        return '\n'.join(lines)

    def riid_exprs_for(self, params, prefix: str) -> dict:
        """Map each void ** output parameter's name to the C expression
        (a const GUID *) of the REFIID input that names its interface:
        the i-th IID input belongs to the i-th void ** output, which is
        how every such method in the registry pairs them
        (GetParent(riid, ppv), GetCurrentResourceAndCommandQueue(
        riidResource, ppvResource, riidQueue, ppvQueue), ...)."""
        riids = []
        for p in params:
            if not p.input or p.type_name != 'IID':
                continue
            if p.indirection == 1:
                riids.append(f'{prefix}{p.name}')
            elif p.indirection == 0:
                riids.append(f'&{prefix}{p.name}')
        outs = [p for p in params
                if self.is_output_com_handle(p)
                and p.type_name in ('void', 'VOID')]
        return {o.name: r for o, r in zip(outs, riids)}

    def _type_might_contain_handle(self, ntype, _visited=None):
        """Check recursively if a struct/union type contains any handle fields."""
        if ntype is None:
            return False
        if ntype.manual_codec:
            return True  # hand-written replace pass; always called
        if _visited is None:
            _visited = set()
        if ntype.name in _visited:
            return False  # break cycles (self-referential pNext etc.)
        _visited.add(ntype.name)
        for field in ntype.fields:
            if field.is_handle:
                return True
            if self.reg.is_interface_type(field.type_name):
                return True
            ref = field.type_ref
            if ref and ref.category in (Category.STRUCT, Category.UNION):
                if self._type_might_contain_handle(ref, _visited):
                    return True
        return False

    def type_is_recursive(self, ntype):
        """Can decoding a value of `ntype` reach another value of `ntype`
        (D3D12_STATE_SUBOBJECT through an association's subobject or a
        generic program's subobjects)?  Such a type's decoder recurses as
        deep as the wire nests it, so it is guarded (structs.h)."""
        cache = self.__dict__.setdefault('_recursive_types', {})
        if ntype.name in cache:
            return cache[ntype.name]
        seen = set()

        def walk(t):
            for field in t.fields:
                ref = field.type_ref
                if ref is None or ref.manual_codec or \
                        ref.category not in (Category.STRUCT, Category.UNION):
                    continue
                if ref is ntype or (ref.name and ref.name == ntype.name):
                    return True
                key = ref.name or id(ref)
                if key in seen:
                    continue
                seen.add(key)
                if walk(ref):
                    return True
            return False

        cache[ntype.name] = walk(ntype)
        return cache[ntype.name]

    def any_type_recursive(self, types):
        return any(self.type_is_recursive(t) for t in types)

    def type_needs_replace_handle(self, ntype):
        """Public API: does this type need a npt_replace_*_handle function?"""
        return self._type_might_contain_handle(ntype)

    # ------------------------------------------------------------------
    # CPU descriptor pass
    # ------------------------------------------------------------------
    #
    # A D3D12 CPU descriptor handle is an address in the host process the
    # back end writes or reads descriptors through.  Before the call, the
    # host decoder asks the consumer whether each one the call carries --
    # a parameter, an array's element, a structure's member --
    # lies inside a live descriptor heap of the type the overlay's
    # cpu_descriptor names, with every descriptor the call reaches from
    # it:
    #
    #   bool npt_cs_cpu_descriptors_valid(struct npt_dispatch_context *ctx,
    #                                     uint64_t ptr, uint32_t heap_type,
    #                                     uint64_t count)
    #
    # A check function per call (npt_check_<call>_cpu_descriptors) and per
    # structure that holds a handle (npt_check_<T>_cpu_descriptors) answers
    # false at the first that does not.

    def type_needs_cpu_descriptor_check(self, ntype, _visited=None) -> bool:
        """Does a value of `ntype` hold a CPU descriptor handle the host
        passes to the back end, directly or through a member?"""
        if ntype is None or ntype.manual_codec or \
                ntype.category not in (Category.STRUCT, Category.UNION):
            return False
        cache = self.__dict__.setdefault('_cpud_types', {})
        key = ntype.name or id(ntype)
        if key in cache:
            return cache[key]
        if _visited is None:
            _visited = set()
        if key in _visited:
            return False
        _visited.add(key)
        needs = any(self._field_needs_cpu_descriptor_check(f, _visited)
                    for f in ntype.fields)
        if ntype.name:
            cache[key] = needs
        return needs

    def _field_needs_cpu_descriptor_check(self, field, _visited=None):
        if field.output and not field.input:
            return False
        if field.cpu_descriptor and 'heap' in field.cpu_descriptor:
            return True
        return self.type_needs_cpu_descriptor_check(field.type_ref, _visited)

    def params_need_cpu_descriptor_check(self, params) -> bool:
        return self.is_host and any(
            self._field_needs_cpu_descriptor_check(p) for p in params)

    @staticmethod
    def _cpud_total_var(name):
        return f'_cpud_total_{name}'

    def cpu_descriptor_check_params(self, params, prefix: str) -> str:
        """The body of a call's check function: each parameter's check,
        then the totals the overlay pairs (total_equals)."""
        pairs = [(p.name, p.cpu_descriptor['total_equals']) for p in params
                 if p.cpu_descriptor and 'total_equals' in p.cpu_descriptor]
        totals = sorted({n for pair in pairs for n in pair})
        out = [f'    uint64_t {self._cpud_total_var(n)} = 0;' for n in totals]
        for p in params:
            code = self.cpu_descriptor_check_field(
                p, prefix, total=p.name in totals)
            if code.strip():
                out.append(code)
        for a, b in pairs:
            out += [f'    /* Copied ranges hold as many descriptors on both '
                    f'sides. */',
                    f'    if ({self._cpud_total_var(a)} != '
                    f'{self._cpud_total_var(b)})',
                    f'        return false;']
        return '\n'.join(out)

    def cpu_descriptor_check_field(self, field: NptField, prefix: str,
                                   indent: int = 1,
                                   total: bool = False) -> str:
        """Lines that return false when `field` holds a CPU descriptor
        handle outside the heaps the call may name."""
        inner = self._anonymous_inner_fields(field)
        if inner is not None:
            arm_prefix = prefix
            if field.type_ref.category == Category.UNION:
                arm_prefix = self._anon_union_arm_prefix(field, prefix,
                                                         const=True)
            return '\n'.join(c for c in
                             (self.cpu_descriptor_check_field(f, arm_prefix,
                                                              indent)
                              for f in inner) if c)
        if not self._field_needs_cpu_descriptor_check(field):
            return ''
        lines = self._cpu_descriptor_check_impl(field, prefix, total)
        return self._wrap_condition(field, lines, prefix, indent)

    def _cpu_descriptor_check_impl(self, field, prefix, total):
        acc = self._acc(field, prefix)
        sib = self._sibling_prefix(prefix)
        ann = field.cpu_descriptor
        is_array = field.indirection == 1 and field.count is not None
        if ann and 'heap' in ann:
            heap = ann['heap'].replace('self.', sib)
            count = ann.get('count', '1').replace('self.', sib)

            def valid(elem):
                return (f'npt_cs_cpu_descriptors_valid(ctx, '
                        f'(uint64_t){elem}.ptr, (uint32_t)({heap}), '
                        f'(uint64_t)({count}))')

            absent = []
            if 'present_if' in ann:
                cond = ann['present_if'].replace('self.', sib)
                absent = [f'if (!{acc} && ({cond}))', '    return false;']
            if field.indirection == 0:
                return [f'if (!{valid(acc)})', '    return false;']
            if not is_array:
                return absent + [f'if ({acc} && !{valid("(*" + acc + ")")})',
                                 '    return false;']
            n = self._get_count_expr(field, prefix)
            body = [f'    if (!{valid(acc + "[_i]")})',
                    f'        return false;']
            if total:
                body.append(f'    {self._cpud_total_var(field.name)} += '
                            f'(uint64_t)({count});')
            return absent + [
                f'if ({acc}) {{',
                f'    for (uint32_t _i = 0; _i < (uint32_t)({n}); _i++) {{',
                *('    ' + b for b in body),
                f'    }}',
                f'}}']

        # A structure that holds a handle, as a value, through a pointer,
        # or as an array of them.
        fn = f'npt_check_{field.type_name}_cpu_descriptors'
        absent = []
        if field.cpu_descriptor and 'present_if' in field.cpu_descriptor:
            cond = field.cpu_descriptor['present_if'].replace('self.', sib)
            absent = [f'if (!{acc} && ({cond}))', '    return false;']
        if field.indirection == 0 and field.is_fixed_array:
            n = self._get_count_expr(field, prefix)
            return [f'for (uint32_t _i = 0; _i < (uint32_t)({n}); _i++) {{',
                    f'    if (!{fn}(ctx, &{acc}[_i]))',
                    f'        return false;',
                    f'}}']
        if field.indirection == 0:
            return [f'if (!{fn}(ctx, &{acc}))', '    return false;']
        if is_array:
            n = self._get_count_expr(field, prefix)
            return absent + [
                f'if ({acc}) {{',
                f'    for (uint32_t _i = 0; _i < (uint32_t)({n}); _i++) {{',
                f'        if (!{fn}(ctx, &{acc}[_i]))',
                f'            return false;',
                f'    }}',
                f'}}']
        if field.indirection == 1:
            return absent + [f'if ({acc} && !{fn}(ctx, {acc}))',
                             '    return false;']
        raise ValueError(f'{self._context}: {field.name}: a CPU descriptor '
                         f'handle the host decoder cannot reach')

    # ------------------------------------------------------------------
    # Helpers for dispatch / template code generation
    # ------------------------------------------------------------------

    @staticmethod
    def method_full_name(iface_name, method_name):
        """Canonical '{Interface}_{Method}' name used for command structs."""
        return f'{iface_name}_{method_name}'

    def param_decl(self, p):
        """Format a parameter as 'CType name' for C declarations."""
        return f'{self.c_type(p)} {p.name}'

    @staticmethod
    def thunk_name(iface_name, method_name):
        """Default thunk name for a COM method."""
        return f'npt_{iface_name.lower()}_default_{method_name}'

    def _object_type_for_field(self, field):
        """Get NPT_OBJECT_TYPE_XXX for a handle field.  Resolves through
        interface-to-interface type aliases (e.g. ID3DBlob -> ID3D10Blob)
        so the emitted macro always matches a real NPT_OBJECT_TYPE_*
        #define in npt_protocol_defs.h."""
        type_name = field.type_name
        if type_name == 'void':
            return 'NPT_OBJECT_TYPE_UNKNOWN'
        base = self.reg.resolve_alias_chain(type_name)
        return f'NPT_OBJECT_TYPE_{base.upper()}'

    # ---- interface families ----------------------------------------
    # A family is one logical interface across its versions
    # (ID3D11Device .. ID3D11Device5): a linear chain, each tier
    # deriving from the one before.  Every tier's wrapper carries the
    # family's one vtable, as wide as the last tier.

    def family_tiers(self, interfaces):
        """The uuid-bearing interfaces of one family, root first.  Raises
        when the family is not a linear chain, which the one-vtable
        model relies on."""
        tiers = sorted((i for i in interfaces if i.uuid),
                       key=lambda i: i.total_vtable_count)
        for prev, cur in zip(tiers, tiers[1:]):
            if cur.parent is not prev:
                raise RuntimeError(
                    f'family {cur.family}: {cur.name} does not derive from '
                    f'{prev.name}; a family must be a linear chain of tiers')
        return tiers

    def family_ancestor_names(self, tiers):
        """IIDs every tier of the family answers QueryInterface for
        besides its own chain: IUnknown and the interfaces above the
        family's root, topmost first."""
        return tiers[0].parent_iid_chain_names()[:-1]

    def family_index(self, family_name):
        """Dense id of a family among those with uuid-bearing members,
        in sorted-name order; indexes npt_com_families[] and is what
        npt_object_type_family[] holds."""
        if not hasattr(self, '_family_ids'):
            names = set()
            for iface in self.reg.interfaces:
                if iface.uuid and iface.name != 'IUnknown':
                    names.add(iface.family)
            self._family_ids = {n: i for i, n in enumerate(sorted(names))}
        return self._family_ids[family_name]

    def family_names(self):
        self.family_index(next(i.family for i in self.reg.interfaces
                               if i.uuid and i.name != 'IUnknown'))
        return sorted(self._family_ids, key=self._family_ids.get)

    def parent_interface_name(self, iface):
        """Return the name of the parent interface, or None if the
        parent is IUnknown or the root.  Used by the parent table
        template to emit the base class for runtime upcast checks.
        IUnknown itself is registered so its parent is 0."""
        parent = getattr(iface, 'parent', None)
        parent_name = getattr(iface, 'parent_name', None)
        name = parent.name if parent else parent_name
        if not name or name == 'IUnknown':
            return None
        return name

    def pfn_typedef_name(self, iface_name: str, method_name: str):
        """Global typedef name for a COM vtable function pointer."""
        return f'PFN_{iface_name}_{method_name}'

    def vtable_call_args(self, method: NptMethod, iface_name: str):
        """
        Generate the typedef and call for a default COM vtable call.
        Returns (pfn_name, typedef_str, call_args_str, vtable_index).

        Aggregate returns use the COM x64 hidden-return-pointer ABI
        (see `is_aggregate_return`): the typedef becomes
        ``RET *(this, RET *ret, params...)`` and the call passes
        ``&args.ret`` as the hidden pointer.  The dispatch template
        discards the returned pointer (it aliases &args.ret).
        """
        aggregate = self.is_aggregate_return(method.return_type)
        param_types = ['void *']  # 'this' pointer
        param_names = ['args._self']

        if aggregate:
            ret_type = f'{method.return_type} *'
            param_types.append(f'{method.return_type} *')
            param_names.append('&args.ret')
        else:
            ret_type = self.ret_type_str(method.return_type)

        for p in method.params:
            c_decl = self.c_type(p)
            param_types.append(c_decl)
            param_names.append(f'args.{p.name}')

        typedef_params = ', '.join(param_types)
        pfn_name = self.pfn_typedef_name(iface_name, method.name)
        typedef = f'typedef {ret_type} (NPT_STDMETHODCALLTYPE *{pfn_name})({typedef_params})'
        call_args = ', '.join(param_names)

        return pfn_name, typedef, call_args, method.vtable_index

    @staticmethod
    def function_pfn_typedef_name(func_name: str):
        """Global typedef name for a top-level function pointer."""
        return f'PFN_{func_name}'

    def function_pfn_typedef(self, func):
        """
        Generate the typedef line for a top-level function pointer
        (e.g. PFN_D3D11CreateDevice).  Mirrors `vtable_call_args` but
        without the leading 'this' parameter.
        """
        ret_type = self.ret_type_str(func.return_type)
        param_types = [self.c_type(p) for p in func.params] or ['void']
        pfn_name = self.function_pfn_typedef_name(func.name)
        return f'typedef {ret_type} (NPT_STDMETHODCALLTYPE *{pfn_name})({", ".join(param_types)})'
