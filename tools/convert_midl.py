#!/usr/bin/env python3
"""Convert MIDL IDL files to npt_registry.json and
npt_registry_overlay_generated.json using midl_classic.

Usage:
    python convert_midl.py file1.idl file2.idl ... \\
        [-o npt_registry.json] [-g npt_registry_overlay_generated.json]

The IDL files should be listed in dependency order (base types first).

OUTPUTS.  This script writes two files; never edit them by hand.

  npt_registry.json
      What the MIDL parser reports directly: types, fields, methods,
      attributes, parsed SAL annotations.  Nothing in this file may depend
      on how a name is spelled, on a comment, or on text the parser leaves
      unparsed (cpp_quote, #define).

  npt_registry_overlay_generated.json
      What is guessed from the text of the MIDL: name spellings, comments,
      cpp_quote and #define lines.  All such guesses are made by the
      TextRules class below.

A guess that was right for one SDK can be wrong for the next without
causing any error.  So when this script overwrites an existing generated
overlay, it prints every entry that was added, changed or removed, and
the user must review that list before committing the file.
"""

import argparse
import json
import os
import re
import sys

from midl_classic import *

# ---------------------------------------------------------------------------
# What the registry knows of the types these IDLs use and do not declare.
# The three tables below are the whole of it: fixed facts about Windows'
# base types (their declarations are in IDLs outside the input), not
# inferences from how a name is spelt.  They are the one place the
# registry path looks at a name; anything that reads more into a name
# than that is a text rule (TextRules) and goes to the generated overlay.
# ---------------------------------------------------------------------------

# Implicit pointer/const typedefs: (base_type, is_const)
# These are decomposed into their base type with proper indirection/const.

IMPLICIT_POINTER_TYPES = {
    "REFGUID":  ("GUID",  True),
    "REFIID":   ("IID",   True),
    "REFCLSID": ("CLSID", True),
    "LPCSTR":   ("CHAR",  True),
    "LPSTR":    ("CHAR",  False),
    "LPCWSTR":  ("WCHAR", True),
    "LPWSTR":   ("WCHAR", False),
    "LPCVOID":  ("VOID",  True),
    "LPVOID":   ("VOID",  False),
}

# Types that map to win32 handles
HANDLE_TYPES = {"HANDLE", "HWND", "HMODULE"}

# Base COM interfaces not defined in the input IDLs
BASE_INTERFACES = {"IUnknown", "ID3DBlob", "ID3D10Blob"}

# ---------------------------------------------------------------------------
# Expression evaluator
# ---------------------------------------------------------------------------

class ExpressionEvaluator:
    """Evaluates constant expressions to integer values."""

    def __init__(self):
        self.known_values: dict[str, int] = {}

    def register(self, name: str, value: int):
        self.known_values[name] = value

    def evaluate(self, expr) -> int | None:
        if isinstance(expr, IntegerLiteral):
            return expr.value
        if isinstance(expr, FloatLiteral):
            return None
        if isinstance(expr, StringLiteral):
            return None
        if isinstance(expr, IdentifierRef):
            return self.known_values.get(expr.name)
        if isinstance(expr, ParenExpr):
            return self.evaluate(expr.inner)
        if isinstance(expr, UnaryOp):
            val = self.evaluate(expr.operand)
            if val is None:
                return None
            if expr.op == "-":
                return -val
            if expr.op == "~":
                return ~val
            if expr.op == "!":
                return int(not val)
            return None
        if isinstance(expr, BinaryOp):
            left = self.evaluate(expr.left)
            right = self.evaluate(expr.right)
            if left is None or right is None:
                return None
            op = expr.op
            if op == "|":
                return left | right
            if op == "&":
                return left & right
            if op == "^":
                return left ^ right
            if op == "+":
                return left + right
            if op == "-":
                return left - right
            if op == "*":
                return left * right
            if op == "/":
                return left // right if right != 0 else None
            if op == "%":
                return left % right if right != 0 else None
            if op == "<<":
                return left << right
            if op == ">>":
                return left >> right
            return None
        return None


# ---------------------------------------------------------------------------
# Converter
# ---------------------------------------------------------------------------

class MidlConverter:
    """Converts parsed MIDL AST nodes to npt_types.json format."""

    def __init__(self):
        self.evaluator = ExpressionEvaluator()
        self.known_interfaces: set[str] = set(BASE_INTERFACES)
        self.types: list[dict] = []
        self.source_files: list[str] = []
        # What only the text of the IDL gives; see TextRules.  None of it
        # reaches the registry.
        self.functions: list[dict] = []
        self.defines: dict[str, int] = {}
        self.enum_comments: dict[str, dict[str, str]] = {}

    # -- Type resolution ---------------------------------------------------

    def resolve_type(self, ts: TypeSpec) -> tuple[str, int, bool, str | None]:
        """Resolve a TypeSpec to (type_name, indirection, is_const, handle_kind).

        handle_kind is "com" for interface types, "win32" for native handle
        types (HANDLE, HWND, HMODULE), or None for non-handle types.
        """
        base = ts.base_name
        indirection = ts.pointer_depth
        is_const = ts.is_const
        handle_kind = None

        # Decompose implicit pointer typedefs into base type + indirection
        if base in IMPLICIT_POINTER_TYPES:
            base, impl_const = IMPLICIT_POINTER_TYPES[base]
            indirection += 1
            is_const = is_const or impl_const

        # Check if this is an interface type -> com handle
        if base in self.known_interfaces:
            handle_kind = "com"

        # Check native handle types -> win32 handle
        if base in HANDLE_TYPES:
            handle_kind = "win32"

        return base, indirection, is_const, handle_kind

    @staticmethod
    def _strip_deref(expr: str) -> str:
        """Strip leading pointer dereference(s) from a size expression."""
        return expr.lstrip("*").strip()

    # -- Annotation handling -----------------------------------------------

    def apply_annotation(self, field: dict, ann: ParsedAnnotation):
        """Apply a parsed SAL annotation to a field dict."""
        if ann.kind == AnnotationKind.COM_OUTPTR:
            field["handle"] = "com"
            field["output"] = True
            field["input"] = False
            if ann.optional:
                field["optional"] = True
            return

        if ann.kind == AnnotationKind.OUTPTR:
            field["output"] = True
            field["input"] = False
            if ann.optional:
                field["optional"] = True
            if ann.size_expr:
                field["count"] = self._strip_deref(ann.size_expr)
            return

        if ann.kind == AnnotationKind.FIELD_SIZE:
            if ann.size_expr:
                field["count"] = self._strip_deref(ann.size_expr)
            if ann.optional:
                field["optional"] = True
            # Byte-sized field annotations need the type overridden to void
            if ann.access == AnnotationAccess.FIELD_SIZE_BYTES:
                _BYTE_TYPES = {"BYTE", "UCHAR", "CHAR", "UINT8", "INT8",
                               "void", "VOID"}
                ftype = field.get("type", "")
                if ftype not in _BYTE_TYPES:
                    print(
                        f"WARNING: FIELD_SIZE_BYTES annotation on "
                        f"'{field.get('name')}': overriding type "
                        f"'{ftype}' to 'void'",
                        file=sys.stderr,
                    )
                    field["type"] = "void"
            return

        if ann.kind == AnnotationKind.NUL_TERMINATED:
            # Direction is IN, which is the default
            return

        if ann.kind == AnnotationKind.RANGE:
            # _In_range_(min, max): the bounds as the IDL writes them,
            # expressions over constants and sibling parameters.
            bounds = {}
            if ann.range_min is not None:
                bounds["min"] = ann.range_min
            if ann.range_max is not None:
                bounds["max"] = ann.range_max
            if bounds:
                field["range"] = bounds
            return

        # PARAM kind (or OTHER fallthrough)
        if ann.direction == AnnotationDirection.IN:
            pass  # input=True is the default
        elif ann.direction == AnnotationDirection.OUT:
            field["output"] = True
            field["input"] = False
        elif ann.direction == AnnotationDirection.INOUT:
            field["output"] = True
            # input=True is the default

        if ann.optional:
            field["optional"] = True

        if ann.access != AnnotationAccess.NONE:
            # Byte-sized annotations require a byte/void type
            _BYTE_ACCESS = (
                AnnotationAccess.READS_BYTES,
                AnnotationAccess.WRITES_BYTES,
                AnnotationAccess.WRITES_BYTES_TO,
                AnnotationAccess.UPDATES_BYTES,
                AnnotationAccess.FIELD_SIZE_BYTES,
            )
            if ann.access in _BYTE_ACCESS:
                _BYTE_TYPES = {"BYTE", "UCHAR", "CHAR", "UINT8", "INT8", "void", "VOID"}
                ftype = field.get("type", "")
                if ftype not in _BYTE_TYPES:
                    print(
                        f"WARNING: {ann.access.value} annotation on "
                        f"'{field.get('name')}': overriding type '{ftype}' "
                        f"to 'void'",
                        file=sys.stderr,
                    )
                    field["type"] = "void"

            if ann.access in (AnnotationAccess.WRITES_TO, AnnotationAccess.WRITES_BYTES_TO):
                if ann.capacity_expr:
                    field["count"] = self._strip_deref(ann.capacity_expr)
                if ann.size_expr:
                    field["count_output"] = self._strip_deref(ann.size_expr)
            elif ann.size_expr:
                field["count"] = self._strip_deref(ann.size_expr)


    # -- Array dimension handling ------------------------------------------

    def _eval_array_dim(self, dim: ArrayDimension) -> int | str | None:
        """Evaluate an array dimension to an integer or string."""
        if dim.size is None:
            return None
        if isinstance(dim.size, IntegerLiteral):
            return dim.size.value
        if isinstance(dim.size, IdentifierRef):
            val = self.evaluator.known_values.get(dim.size.name)
            if val is not None:
                return val
            return dim.size.name
        # Try numeric evaluation
        val = self.evaluator.evaluate(dim.size)
        if val is not None:
            return val
        return None

    # -- Field conversion --------------------------------------------------

    def convert_struct_field(self, f: StructField) -> dict:
        """Convert a StructField to a FieldObject dict."""
        type_name, indirection, is_const, handle_kind = self.resolve_type(f.type_spec)

        field: dict = {"name": f.name, "type": type_name}
        if indirection:
            field["indirection"] = indirection
        if is_const:
            field["const"] = True
        if handle_kind:
            field["handle"] = handle_kind

        # Array dimensions -> size
        if f.array_dimensions:
            dims = [self._eval_array_dim(d) for d in f.array_dimensions]
            dims = [d for d in dims if d is not None]
            if len(dims) == 1:
                field["count"] = dims[0]
            elif len(dims) > 1:
                # Multi-dimensional: all must be integers
                if all(isinstance(d, int) for d in dims):
                    field["count"] = dims
                else:
                    raise ValueError(
                        f"multi-dimensional array with non-integer dims "
                        f"in {field.get('name', '?')}: {dims}")

        # Bitfield
        if f.bitfield_width is not None:
            field["bitwidth"] = f.bitfield_width

        # SAL annotation
        ann = f.parsed_annotation
        if ann:
            self.apply_annotation(field, ann)

        return field

    def convert_struct_member(self, m) -> dict:
        """Convert a StructMember (StructField, AnonymousUnion, AnonymousStruct)."""
        if isinstance(m, StructField):
            return self.convert_struct_field(m)

        if isinstance(m, AnonymousUnion):
            fields = [self.convert_struct_member(sub) for sub in m.members]
            inline_type = {"primitive": "union", "fields": fields}
            return {"name": m.name, "type": inline_type}

        if isinstance(m, AnonymousStruct):
            fields = [self.convert_struct_member(sub) for sub in m.members]
            inline_type = {"primitive": "struct", "fields": fields}
            return {"name": m.name, "type": inline_type}

        return {"name": str(m)}

    # -- Top-level element converters --------------------------------------

    def convert_constant(self, c: Constant, source: str) -> dict | None:
        val = self.evaluator.evaluate(c.value)
        if val is None:
            return None
        self.evaluator.register(c.name, val)
        return {"name": c.name, "primitive": "const", "value": val, "source": source}

    def convert_enum(self, e: EnumDef, source: str) -> dict:
        fields = []
        next_val = 0
        for member in e.members:
            if member.value is not None:
                val = self.evaluator.evaluate(member.value)
                if val is not None:
                    next_val = val
                else:
                    raise ValueError(
                        f"could not evaluate enum value for "
                        f"{e.name}.{member.name}")
            entry: dict = {"name": member.name, "value": next_val}
            self.evaluator.register(member.name, next_val)
            fields.append(entry)
            next_val += 1
        return {"name": e.name, "primitive": "enum", "fields": fields, "source": source}

    def convert_struct(self, s: StructDef, source: str) -> dict:
        fields = [self.convert_struct_member(m) for m in s.members]
        return {"name": s.name, "primitive": "struct", "fields": fields, "source": source}

    def convert_union(self, u: UnionDef, source: str) -> dict:
        fields = []
        if u.members:
            fields = [self.convert_struct_member(m) for m in u.members]
        if u.cases:
            for case in u.cases:
                if case.member is None:
                    continue
                if isinstance(case.member, StructField):
                    fields.append(self.convert_struct_field(case.member))
                elif isinstance(case.member, AnonymousStruct):
                    sub_fields = [self.convert_struct_field(f) for f in case.member.members]
                    inline_type = {"primitive": "struct", "fields": sub_fields}
                    fields.append({"name": case.member.name, "type": inline_type})
        return {"name": u.name, "primitive": "union", "fields": fields, "source": source}

    def convert_typedef(self, t: TypeAlias, source: str) -> dict | None:
        type_name, indirection, is_const, _ = self.resolve_type(t.type_spec)
        if indirection > 0:
            # Pointer typedefs (like typedef void* HANDLE) are not directly
            # representable as top-level TypeObject. Skip them.
            return None
        if t.name == type_name:
            return None  # Identity typedef
        return {"name": t.name, "primitive": type_name, "source": source}

    def convert_method_param(self, p) -> dict:
        """Convert a MethodParam to a FieldObject dict."""
        type_name, indirection, is_const, handle_kind = self.resolve_type(p.type_spec)

        field: dict = {"name": p.name, "type": type_name}
        if indirection:
            field["indirection"] = indirection
        if is_const:
            field["const"] = True
        if handle_kind:
            field["handle"] = handle_kind

        # Array dimensions
        if p.array_dimensions:
            dims = [self._eval_array_dim(d) for d in p.array_dimensions]
            dims = [d for d in dims if d is not None]
            if len(dims) == 1:
                field["count"] = dims[0]
            elif len(dims) > 1:
                if all(isinstance(d, int) for d in dims):
                    field["count"] = dims
                else:
                    raise ValueError(
                        f"multi-dimensional array with non-integer dims "
                        f"in param {field.get('name', '?')}: {dims}")

        # MIDL [size_is()] attribute
        if hasattr(p, "size_is") and p.size_is:
            field["count"] = self._strip_deref(p.size_is)

        # SAL annotation
        ann = p.parsed_annotation if hasattr(p, "parsed_annotation") else None
        if ann:
            self.apply_annotation(field, ann)

        # MIDL [in]/[out] attributes as fallback, for a parameter whose
        # annotation states no direction (IDXGIOutput3::CheckOverlaySupport
        # marks pConcernedDevice [out] and _In_; the annotation is right)
        stated = ann is not None and ann.direction != AnnotationDirection.NONE
        if not stated and hasattr(p, "is_in") and hasattr(p, "is_out"):
            if "input" not in field and "output" not in field:
                if p.is_out and not p.is_in:
                    field["output"] = True
                    field["input"] = False
                elif p.is_out and p.is_in:
                    field["output"] = True

        return field

    def convert_method(self, m) -> dict:
        ret_type, ret_indirection, ret_const, _ = self.resolve_type(m.return_type)
        result: dict = {"name": m.name}
        if ret_type != "void" or ret_indirection:
            result["return"] = ret_type
        if ret_indirection:
            # The pointer has no wire form; the generator needs to know it
            # is there to get the vtable slot's ABI right.
            result["return_indirection"] = ret_indirection
            if ret_const:
                result["return_const"] = True
        if m.params:
            result["params"] = [
                self.convert_method_param(p) for p in m.params
            ]
        return result

    def convert_interface(self, iface: InterfaceDef, source: str) -> list[dict]:
        """Convert an interface and any inline typedefs. Returns list of types."""
        self.known_interfaces.add(iface.name)
        result_types = []

        # Process inline typedefs as separate top-level types
        for itd in iface.typedefs:
            td = itd.typedef
            if isinstance(td, EnumDef):
                result_types.append(self.convert_enum(td, source))
            elif isinstance(td, StructDef):
                result_types.append(self.convert_struct(td, source))
            elif isinstance(td, UnionDef):
                result_types.append(self.convert_union(td, source))
            elif isinstance(td, TypeAlias):
                converted = self.convert_typedef(td, source)
                if converted:
                    result_types.append(converted)

        # Build interface object
        iface_obj: dict = {
            "name": iface.name,
            "primitive": "interface",
            "source": source,
        }
        if iface.uuid:
            iface_obj["uuid"] = iface.uuid
        if iface.parent:
            iface_obj["parent"] = iface.parent
        if iface.methods:
            iface_obj["methods"] = [self.convert_method(m) for m in iface.methods]

        result_types.append(iface_obj)
        return result_types

    # -- cpp_quote function parsing ----------------------------------------

    def parse_cpp_quote_functions(self, elements: list, source: str) -> list[dict]:
        """Extract function declarations from consecutive cpp_quote blocks."""
        functions = []

        # Accumulate consecutive CppQuote texts
        blocks: list[str] = []
        current: list[str] = []

        for elem in elements:
            if isinstance(elem, CppQuote):
                current.append(elem.text)
            else:
                if current:
                    blocks.append("\n".join(current))
                    current = []
        if current:
            blocks.append("\n".join(current))

        for block in blocks:
            functions.extend(self._parse_function_block(block, source))

        return functions

    def _parse_function_block(self, text: str, source: str) -> list[dict]:
        """Parse function declarations from a cpp_quote text block."""
        results = []

        # Match non-typedef function declarations: RETURN_TYPE WINAPI NAME(...)
        # Allow multi-line with re.DOTALL
        pattern = re.compile(
            r'(?<!\w)(?!typedef\b)(\w+)\s+WINAPI\s+(\w+)\s*\('
            r'((?:[^()]*|\((?:[^()]*|\([^()]*\))*\))*)\)\s*;',
            re.DOTALL,
        )

        for m in pattern.finditer(text):
            ret_type_str = m.group(1)
            func_name = m.group(2)
            params_str = m.group(3).strip()

            ret_type = ret_type_str

            func: dict = {
                "name": func_name,
                "primitive": "function",
                "source": source,
            }
            if ret_type != "void":
                func["return"] = ret_type

            if params_str and params_str.lower() != "void":
                params = self._parse_function_params(params_str)
                if params:
                    func["params"] = params

            results.append(func)

        return results

    def _parse_function_params(self, params_str: str) -> list[dict]:
        """Parse a comma-separated parameter list from a C function prototype."""
        params = []

        # Split on commas, but not within parentheses
        parts = self._split_params(params_str)

        for part in parts:
            part = part.strip()
            if not part:
                continue

            param = self._parse_single_param(part)
            if param:
                params.append(param)

        return params

    def _split_params(self, s: str) -> list[str]:
        """Split parameter string on commas, respecting parentheses."""
        parts = []
        depth = 0
        current = []
        for ch in s:
            if ch == "(":
                depth += 1
                current.append(ch)
            elif ch == ")":
                depth -= 1
                current.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(current))
                current = []
            else:
                current.append(ch)
        if current:
            parts.append("".join(current))
        return parts

    def _parse_single_param(self, text: str) -> dict | None:
        """Parse a single parameter from a C function prototype in cpp_quote."""
        # Strip inline // comments
        text = re.sub(r'//.*', '', text)
        text = text.strip()
        if not text:
            return None

        # Remove line continuations and normalize whitespace
        text = re.sub(r'\s+', ' ', text)

        annotation = None
        rest = text

        # Extract SAL annotation (starts with _)
        ann_match = re.match(r'(_\w+(?:\s*\([^)]*\))?)\s+(.*)', text)
        if ann_match:
            annotation = ann_match.group(1)
            rest = ann_match.group(2)

        # Parse: [CONST] TYPE [*...] NAME [[ N ]]
        is_const = False
        if rest.startswith("CONST ") or rest.startswith("const "):
            is_const = True
            rest = rest[6:]

        # Extract array suffix like [ 4 ]
        array_size = None
        arr_match = re.search(r'\[\s*(\w+)\s*\]\s*$', rest)
        if arr_match:
            arr_str = arr_match.group(1)
            try:
                array_size = int(arr_str)
            except ValueError:
                array_size = arr_str  # string reference
            rest = rest[:arr_match.start()].strip()

        # Split into tokens
        tokens = rest.split()
        if not tokens:
            return None

        # Separate pointer stars from type and name
        # Last token might be the name (or type if no name)
        pointers = 0
        param_name = None

        # Count leading/trailing stars; strip CONST between pointers
        cleaned = []
        for tok in tokens:
            while tok.startswith("*"):
                pointers += 1
                tok = tok[1:]
            while tok.endswith("*"):
                pointers += 1
                tok = tok[:-1]
            if tok and tok in ("CONST", "const"):
                is_const = True
                continue
            if tok:
                cleaned.append(tok)

        if len(cleaned) >= 2:
            type_name_raw = " ".join(cleaned[:-1])
            param_name = cleaned[-1]
        elif len(cleaned) == 1:
            type_name_raw = cleaned[0]
            param_name = None
        else:
            return None

        # Resolve type
        handle_kind = None
        type_name = type_name_raw

        # Decompose implicit pointer typedefs
        if type_name_raw in IMPLICIT_POINTER_TYPES:
            type_name, impl_const = IMPLICIT_POINTER_TYPES[type_name_raw]
            pointers += 1
            is_const = is_const or impl_const

        if type_name in self.known_interfaces:
            handle_kind = "com"
        elif type_name in HANDLE_TYPES:
            handle_kind = "win32"

        field: dict = {}
        if param_name:
            field["name"] = param_name
        field["type"] = type_name
        if pointers:
            field["indirection"] = pointers
        if is_const:
            field["const"] = True
        if handle_kind:
            field["handle"] = handle_kind
        if array_size is not None:
            field["count"] = array_size

        # Apply SAL annotation
        if annotation:
            ann = parse_sal_annotation(annotation)
            self.apply_annotation(field, ann)

        return field

    # -- File processing ---------------------------------------------------

    def declare_interfaces(self, midl):
        """Record every interface a parsed file declares or defines.

        Run over all the files before any is converted, so that a
        parameter naming an interface is a COM handle whichever file
        defines it (d3d11on12.idl takes ID3D12Fence from d3d12.idl, which
        it imports and which is listed after it).
        """
        for elem in midl.elements:
            if isinstance(elem, InterfaceDef):
                self.known_interfaces.add(elem.name)
            elif isinstance(elem, ForwardDecl) and elem.kind == "interface":
                self.known_interfaces.add(elem.name)

    # A trailing // comment
    _COMMENT_RE = re.compile(r'//(.*)$')
    # The content of a #define of a name to an integer literal
    _DEFINE_INT_RE = re.compile(r'^([A-Za-z_]\w*)\s+(0[xX][0-9a-fA-F]+|\d+)\s*$')

    def read_text(self, filepath: str, midl):
        """Record what the text rules read and the parser does not keep:
        #define NAME <integer>, and the comment that trails an enum
        member."""
        with open(filepath, "r", encoding="utf-8-sig") as f:
            lines = f.read().split("\n")

        def enums(elements):
            for elem in elements:
                if isinstance(elem, EnumDef):
                    yield elem
                elif isinstance(elem, InterfaceDef):
                    yield from enums(t.typedef for t in elem.typedefs)

        for elem in midl.elements:
            if (isinstance(elem, PreprocessorDirective)
                    and elem.directive == "define"):
                m = self._DEFINE_INT_RE.match(elem.content.strip())
                if m:
                    self.defines[m.group(1)] = int(m.group(2), 0)
        for enum in enums(midl.elements):
            for member in enum.members:
                if not 0 < member.line <= len(lines):
                    continue
                m = self._COMMENT_RE.search(lines[member.line - 1])
                if m:
                    self.enum_comments.setdefault(
                        enum.name, {})[member.name] = m.group(1).strip()

    def process_file(self, filepath: str, midl=None):
        """Convert a single IDL file, parsing it unless already parsed."""
        if midl is None:
            midl = parse_file(filepath)
        source = os.path.basename(filepath)
        self.source_files.append(source)
        self.read_text(filepath, midl)

        for elem in midl.elements:
            if isinstance(elem, Constant):
                result = self.convert_constant(elem, source)
                if result:
                    self.types.append(result)

            elif isinstance(elem, EnumDef):
                self.types.append(self.convert_enum(elem, source))

            elif isinstance(elem, StructDef):
                self.types.append(self.convert_struct(elem, source))

            elif isinstance(elem, UnionDef):
                self.types.append(self.convert_union(elem, source))

            elif isinstance(elem, TypeAlias):
                result = self.convert_typedef(elem, source)
                if result:
                    self.types.append(result)

            elif isinstance(elem, InterfaceDef):
                self.types.extend(self.convert_interface(elem, source))

            elif isinstance(elem, ForwardDecl):
                if elem.kind == "interface":
                    self.known_interfaces.add(elem.name)

            elif isinstance(elem, FuncPointerTypedef):
                pass  # Skip

        # cpp_quote function declarations are text the parser does not
        # parse: they go to the generated overlay, not the registry
        self.functions.extend(
            self.parse_cpp_quote_functions(midl.elements, source))

    def to_json(self, version: int) -> dict:
        """Build the registry: what the MIDL states schematically."""
        # Clean all output dicts
        cleaned_types = [clean_dict(t) for t in self.types]
        return {
            "version": version,
            "source_files": self.source_files,
            "types": cleaned_types,
        }

    def to_generated_overlay(self, version: int) -> dict:
        """Build the generated overlay: what the text rules infer."""
        rules = TextRules(self)
        self.discriminators = rules.discriminators()
        return {
            "version": version,
            "source_files": self.source_files,
            "types": rules.run(),
        }


# ---------------------------------------------------------------------------
# Text rules: the generated overlay
# ---------------------------------------------------------------------------

class TextRules:
    """Builds the generated overlay by guessing from the text of the IDL.

    A guess can silently become wrong with a new SDK, so every rule here,
    and any rule added later, must follow these constraints:

      - Compare whole names only (after removing case and underscores).
        No prefix, suffix or closest-match comparison.
      - All or nothing: if any part of a struct, union or method does not
        match, emit nothing for it.
      - Only add information.  Never contradict the registry.

    The rules:

      functions     A cpp_quote block declares `RET WINAPI Name(params);`.
      define_counts A fixed array's dimension is an identifier that a
                    `#define NAME <integer>` gives a value.
      union_arms    A struct holds an anonymous union and an enum-typed
                    member, and every arm of the union has the name of one
                    member of that enum (case and underscores aside, the
                    enum's own name as prefix removed): each arm is
                    serialized when the member equals it.
      void_payload  A struct is an enum-typed member and a `const void *`,
                    and every comment trailing one of the enum's members
                    is the name of a type: the pointer is a union over one
                    pointer per named type, chosen by the member.
      event_handles A by-value HANDLE parameter named hEvent is an event
                    handle.
    """

    def __init__(self, converter: MidlConverter):
        self.functions = converter.functions
        self.defines = converter.defines
        self.enum_comments = converter.enum_comments
        self.types = converter.types
        enums = {t["name"]: [m["name"] for m in t["fields"]]
                 for t in self.types if t.get("primitive") == "enum"}
        aliases = {t["name"]: t["primitive"] for t in self.types
                   if "fields" not in t and "methods" not in t
                   and "value" not in t and t.get("name")}
        # {type name: (enum it is or is a typedef of, that enum's members)}
        self.enums: dict[str, tuple[str, list[str]]] = {}
        for name in list(enums) + list(aliases):
            target, seen = name, set()
            while target in aliases and target not in seen:
                seen.add(target)
                target = aliases[target]
            if target in enums:
                self.enums[name] = (target, enums[target])
        # Every name the IDL uses as a type: one it declares, or one it
        # takes from elsewhere for a member or a parameter (UINT).
        self.type_names = {t["name"] for t in self.types if t.get("name")}

        def used(owner):
            for field in owner.get("fields", []) + owner.get("params", []):
                if isinstance(field.get("type"), str):
                    self.type_names.add(field["type"])
                elif isinstance(field.get("type"), dict):
                    used(field["type"])
        for t in self.types:
            used(t)
            for method in t.get("methods", []):
                used(method)
        self.entries: dict[str, dict] = {}

    def discriminators(self) -> dict[str, list[str]]:
        """{enum: [struct.member]} for every enum-typed member of a struct
        that also holds an anonymous union or a void pointer.  The value
        of such a member may select which union arm is serialized, so a
        new value of the enum needs a matching arm."""
        found: dict[str, list[str]] = {}
        for t in self.types:
            if t.get("primitive") != "struct":
                continue
            if not any(isinstance(f.get("type"), dict)
                       or (f.get("type") in ("void", "VOID")
                           and f.get("indirection"))
                       for f in t["fields"]):
                continue
            for disc in self._enum_members_of(t):
                found.setdefault(self.enums[disc["type"]][0], []).append(
                    f'{t["name"]}.{disc["name"]}')
        return found

    def run(self) -> list[dict]:
        for t in self.types:
            if t.get("primitive") == "struct":
                self.define_counts(t)
                self.union_arms(t)
                self.void_payload(t)
            elif t.get("primitive") == "interface":
                self.event_handles(t)
        return (list(self.entries.values())
                + [clean_dict(f) for f in self.functions])

    # -- Entry building ----------------------------------------------------

    def _type(self, name: str) -> dict:
        return self.entries.setdefault(name, {"name": name})

    def _named(self, array: list, name: str) -> dict:
        for item in array:
            if item.get("name") == name:
                return item
        array.append({"name": name})
        return array[-1]

    # -- Rules -------------------------------------------------------------

    def define_counts(self, t: dict):
        for field in t["fields"]:
            count = field.get("count")
            if isinstance(count, str) and count in self.defines:
                fields = self._type(t["name"]).setdefault("fields", [])
                self._named(fields, field["name"])["count"] = \
                    self.defines[count]

    @staticmethod
    def _spelling(name: str) -> str:
        """A name with case and underscores set aside."""
        return name.replace("_", "").upper()

    def _enum_suffixes(self, enum: str) -> dict[str, list[str]]:
        """{spelling: [members]} of an enum's members, each without the
        enum's own name in front (D3D12_SRV_DIMENSION_TEXTURE2D of
        D3D12_SRV_DIMENSION is TEXTURE2D).  A member not named after the
        type has no suffix and matches nothing: `enum` is the name the
        struct uses, so of D3D_SRV_DIMENSION's members only the
        D3D11_SRV_DIMENSION_ ones match through that typedef."""
        suffixes: dict[str, list[str]] = {}
        prefix = enum + "_"
        for member in self.enums[enum][1]:
            if member.startswith(prefix) and len(member) > len(prefix):
                suffixes.setdefault(
                    self._spelling(member[len(prefix):]), []).append(member)
        return suffixes

    def _enum_members_of(self, t: dict) -> list[dict]:
        """The by-value enum-typed members of a struct."""
        return [f for f in t["fields"]
                if isinstance(f.get("type"), str) and f["type"] in self.enums
                and f.get("name") and not f.get("indirection")
                and "count" not in f]

    def union_arms(self, t: dict):
        for index, field in enumerate(t["fields"]):
            inline = field.get("type")
            if not (isinstance(inline, dict)
                    and inline.get("primitive") == "union"):
                continue
            arms = inline.get("fields", [])
            if not arms or not all(arm.get("name") for arm in arms):
                continue
            # The discriminators under which every arm is exactly one
            # member, no two arms the same one.
            found = []
            for disc in self._enum_members_of(t):
                suffixes = self._enum_suffixes(disc["type"])
                members = [suffixes.get(self._spelling(arm["name"]), [])
                           for arm in arms]
                if (all(len(m) == 1 for m in members)
                        and len({m[0] for m in members}) == len(arms)):
                    found.append((disc["name"], [m[0] for m in members]))
            if len(found) != 1:
                continue
            disc, members = found[0]
            fields = self._type(t["name"]).setdefault("fields", [])
            fields.append({"index": index, "type": {"fields": [
                {"name": arm["name"], "condition": f"self.{disc} == {member}"}
                for arm, member in zip(arms, members)]}})

    def void_payload(self, t: dict):
        fields = t["fields"]
        if len(fields) != 2:
            return
        discs = self._enum_members_of(t)
        voids = [f for f in fields
                 if f.get("type") in ("void", "VOID")
                 and f.get("indirection") == 1 and f.get("const")
                 and f.get("name") and "count" not in f]
        if len(discs) != 1 or len(voids) != 1:
            return
        disc, payload = discs[0], voids[0]
        enum = disc["type"]
        declared, members = self.enums[enum]
        comments = self.enum_comments.get(declared, {})
        prefix = enum + "_"
        arms = []
        for member in members:
            named = comments.get(member)
            if named is None:
                continue
            # Every comment must be the name of a type and nothing more,
            # and every commented member be named after the enum, or none
            # of it is trusted.  (A member with no comment has no payload.)
            if named not in self.type_names or not member.startswith(prefix):
                return
            arm = "p" + "".join(word.capitalize() for word in
                                member[len(prefix):].split("_"))
            arms.append({"name": arm, "type": named, "indirection": 1,
                         "const": True,
                         "condition": f"self.{disc['name']} == {member}"})
        if not arms or len({a["name"] for a in arms}) != len(arms):
            return
        # The union lies over the pointer the vendor headers declare,
        # which stays as an arm no value selects.
        storage = {"name": payload["name"], "type": payload["type"],
                   "indirection": 1, "const": True, "condition": False}
        self._type(t["name"]).setdefault("fields", []).append({
            "index": fields.index(payload), "name": None,
            "indirection": 0, "const": False,
            "storage_member": payload["name"],
            "type": {"primitive": "union", "fields": [storage] + arms}})

    def event_handles(self, t: dict):
        for method in t.get("methods", []):
            for param in method.get("params", []):
                if (param.get("type") == "HANDLE"
                        and not param.get("indirection")
                        and not param.get("output")
                        and param.get("name") == "hEvent"):
                    methods = self._type(t["name"]).setdefault("methods", [])
                    params = self._named(methods, method["name"]).setdefault(
                        "params", [])
                    self._named(params, param["name"])["handle"] = "event"


# ---------------------------------------------------------------------------
# Output hygiene
# ---------------------------------------------------------------------------

def clean_dict(d: dict) -> dict:
    """Remove keys with schema-default values for cleaner output."""
    result = {}
    for key, val in d.items():
        # Remove None values (null is the default for "name" and "handle")
        if val is None:
            continue
        # Remove default values
        if key == "indirection" and val == 0:
            continue
        if key == "const" and val is False:
            continue
        if key == "input" and val is True:
            continue
        if key == "output" and val is False:
            continue
        if key == "optional" and val is False:
            continue
        # Recursively clean nested dicts and lists
        if isinstance(val, dict):
            val = clean_dict(val)
        elif isinstance(val, list):
            val = [clean_dict(item) if isinstance(item, dict) else item for item in val]
        result[key] = val
    return result


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def format_overlay(value, indent: int = 0) -> str:
    """JSON with an object or array of plain values on one line, so that
    one inferred item is one line to read and to diff."""
    pad = "  " * indent

    def plain(v):
        return not isinstance(v, (dict, list))

    if isinstance(value, dict):
        if all(plain(v) for v in value.values()):
            return json.dumps(value)
        items = [f'{pad}  {json.dumps(k)}: {format_overlay(v, indent + 1)}'
                 for k, v in value.items()]
        return "{\n" + ",\n".join(items) + f"\n{pad}}}"
    if isinstance(value, list):
        if all(plain(v) for v in value):
            return json.dumps(value)
        items = [f'{pad}  {format_overlay(v, indent + 1)}' for v in value]
        return "[\n" + ",\n".join(items) + f"\n{pad}]"
    return json.dumps(value)


def load_existing(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def overlay_items(doc: dict) -> dict[str, object]:
    """{path: value} of every value under a document's types, the path
    spelled with names (TYPE.methods[NAME].params[NAME].handle)."""
    items: dict[str, object] = {}

    def walk(value, path):
        if isinstance(value, dict):
            for key, sub in value.items():
                if key != "name":  # already in the path
                    walk(sub, f"{path}.{key}")
        elif isinstance(value, list):
            for position, sub in enumerate(value):
                key = position
                if isinstance(sub, dict):
                    key = sub.get("name") or sub.get("index", position)
                walk(sub, f"{path}[{key}]")
        else:
            items[path] = value

    for t in doc.get("types", []):
        walk({k: v for k, v in t.items() if k != "name"}, t.get("name") or "?")
    return items


def report_overlay(path: str, old: dict | None, new: dict):
    """Print every entry of the new generated overlay that was added,
    changed or removed compared to the file it replaces, and ask the user
    to review them."""
    after = overlay_items(new)
    if old is None:
        print(f"{path}: created with {len(after)} entries.  Review them "
              f"against the IDL.", file=sys.stderr)
        return
    before = overlay_items(old)
    added = [k for k in after if k not in before]
    changed = [k for k in after if k in before and before[k] != after[k]]
    removed = [k for k in before if k not in after]
    if not (added or changed or removed):
        print(f"{path}: unchanged ({len(after)} entries).",
              file=sys.stderr)
        return
    print(f"\n{path}: {len(added)} new, {len(changed)} changed, "
          f"{len(removed)} removed entries", file=sys.stderr)
    for k in added:
        print(f"  new      {k} = {json.dumps(after[k])}", file=sys.stderr)
    for k in changed:
        print(f"  changed  {k}: {json.dumps(before[k])} -> "
              f"{json.dumps(after[k])}", file=sys.stderr)
    for k in removed:
        print(f"  removed  {k} (was {json.dumps(before[k])})",
              file=sys.stderr)
    print(
        "\nREVIEW EACH ENTRY ABOVE AGAINST THE IDL BEFORE COMMITTING THIS "
        "FILE.\nThe entries are guessed from names and comments in the "
        "IDL and may be\nwrong for this SDK.  Do not edit the file by "
        "hand; see \"Where to make a\nchange\" in README.md.",
        file=sys.stderr)


def report_discriminators(old: dict | None, new: dict,
                          discriminators: dict[str, list[str]]) -> bool:
    """Print the new values of every enum in `discriminators`.  A new
    value does not change the generated overlay, so report_overlay says
    nothing about it, but it has no union arm unless one was added."""
    if old is None:
        return False

    def members(doc):
        return {t["name"]: [m["name"] for m in t.get("fields", [])]
                for t in doc.get("types", []) if t.get("primitive") == "enum"}
    before, after = members(old), members(new)
    gained = {enum: [m for m in after.get(enum, [])
                     if m not in before.get(enum, [])]
              for enum in discriminators if enum in before}
    gained = {enum: new for enum, new in gained.items() if new}
    for enum, new in gained.items():
        print(f"\n{enum} has new values: {', '.join(new)}\n  It may "
              f"select a union arm in {', '.join(discriminators[enum])}."
              f"\n  Check that each new value has an arm.",
              file=sys.stderr)
    return bool(gained)


def report_registry(path: str, old: dict | None, new: dict):
    """Name the types a regenerated registry adds, changes or drops."""
    if old is None:
        return
    before = {t.get("name"): t for t in old.get("types", [])}
    after = {t.get("name"): t for t in new.get("types", [])}
    for label, names in (
            ("new", [n for n in after if n not in before]),
            ("changed", [n for n in after
                         if n in before and before[n] != after[n]]),
            ("removed", [n for n in before if n not in after])):
        if names:
            print(f"{path}: {len(names)} {label} types: "
                  f"{', '.join(str(n) for n in names)}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Convert MIDL IDL files to npt_registry.json and "
                    "npt_registry_overlay_generated.json",
    )
    parser.add_argument(
        "files",
        nargs="+",
        help="IDL files to parse (in dependency order)",
    )
    parser.add_argument(
        "-o", "--output",
        default="npt_registry.json",
        help="Registry to write: what the MIDL states schematically "
             "(default: npt_registry.json)",
    )
    parser.add_argument(
        "-g", "--generated-overlay",
        help="Overlay to write: what is inferred from the MIDL's text "
             "(default: npt_registry_overlay_generated.json beside the "
             "registry)",
    )
    parser.add_argument(
        "--version", type=int,
        help="Registry (wire) version to write into both files (default: "
             "the version of the registry being overwritten)",
    )
    args = parser.parse_args()
    overlay_path = args.generated_overlay or os.path.join(
        os.path.dirname(args.output), "npt_registry_overlay_generated.json")

    # The version is the wire version, which a conversion does not change.
    old_registry = load_existing(args.output)
    old_overlay = load_existing(overlay_path)
    version = args.version
    if version is None:
        if old_registry is None:
            parser.error(f"{args.output} does not exist to take the "
                         f"registry version from: pass --version")
        version = old_registry["version"]

    converter = MidlConverter()

    parsed = [(filepath, parse_file(filepath)) for filepath in args.files]
    for _, midl in parsed:
        converter.declare_interfaces(midl)
    for filepath, midl in parsed:
        print(f"Processing {filepath}...", file=sys.stderr)
        converter.process_file(filepath, midl)

    registry = converter.to_json(version)
    overlay = converter.to_generated_overlay(version)

    with open(args.output, "w") as f:
        json.dump(registry, f, indent=2)
        f.write("\n")
    with open(overlay_path, "w") as f:
        f.write(format_overlay(overlay))
        f.write("\n")

    print(
        f"Wrote {len(registry['types'])} types to {args.output}",
        file=sys.stderr,
    )
    report_registry(args.output, old_registry, registry)
    report_discriminators(old_registry, registry, converter.discriminators)
    report_overlay(overlay_path, old_overlay, overlay)


if __name__ == "__main__":
    main()
