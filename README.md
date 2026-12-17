# neptune-protocol

A code-generation toolchain that turns Microsoft DirectX MIDL definitions
into a wire protocol for serializing DXGI / Direct3D 11 / Direct3D 12 COM
calls between two processes (typically a guest and a host, e.g. a VM
graphics stack).

The repository ships:

- a JSON registry generated from the DirectX MIDL files
  (`npt_registry.json`) and two overlay files that add to it,
- a small set of Python generators that turn the registry into C headers
  for both ends of the wire (`tools/`),
- Mako templates that drive the generators (`templates/`),
- a Meson build that wires everything together and runs a roundtrip test
  suite (`meson.build`, `tests/`).

The protocol itself — command/reply framing, encoding rules, COM-handle
representation, etc. — is documented in
[`docs/neptune_command_serialization.txt`](docs/neptune_command_serialization.txt).

## Repository layout

| Path | Purpose |
| --- | --- |
| `npt_registry.json` | Generated. Every type, struct, enum, interface, and method in the DirectX MIDL files. |
| `npt_registry_overlay_generated.json` | Generated. Extra information guessed from names and comments in the MIDL files. |
| `npt_registry_overlay_manual.json` | Hand-written. Everything the generators need that the MIDL files do not provide. |
| `npt_registry_schema.json` | JSON Schema (draft-07) describing the registry + overlay format. |
| `npt_interface_ids.json` | Authoritative GUID ↔ 16-bit interface-id pinning file. Once allocated, an id is **never** reused (protobuf field-number policy). |
| `tools/` | Python generators (see below). |
| `templates/` | Mako templates that the generators expand into C headers / sources. |
| `codecs/` | Hand-written codecs for `manual_codec` types, shipped beside the generated headers. |
| `transport/` | Hand-written transport (group 0) command definitions, shipped verbatim beside the generated headers so both ends compile one copy. |
| `tests/` | Meson-driven roundtrip tests that encode and decode every method on every interface. |
| `docs/` | Protocol design notes. |
| `meson.build`, `meson_options.txt` | Build configuration. |

## Generators

All scripts live in `tools/` and are normally driven by Meson; they can
also be invoked directly.

| Script | Role |
| --- | --- |
| `convert_midl.py` | Parses MIDL `.idl` files (via the [`midl_classic`](https://pypi.org/project/midl-classic/) package) and emits `npt_registry.json` and `npt_registry_overlay_generated.json`. Run only when refreshing against a new DirectX SDK or after changing the script. |
| `npt_protocol.py` | Main code generator. Emits host-side (decoder + dispatch), guest-side (encoder), and client-side (per-family COM client + IID→ctor table) C headers and sources from the registry + overlay. |
| `gen_headers.py` | Emits `npt_protocol_directx_types.h`, a Microsoft-layout-compatible C header containing all enums, structs, unions, typedefs, and forward declarations referenced by the protocol. |
| `npt_testgen.py` | Emits the roundtrip test sources consumed by `tests/`. |
| `npt_allocate_interface_id.py` | Allocates the next free 16-bit interface id in `npt_interface_ids.json` for a new `(name, guid)` pair. |
| `list_families.py` | Prints the sorted list of interface families. Used by `meson.build` to derive the per-family output file list at configure time. |

## Building

Prerequisites:

- Python 3 with [`mako`](https://www.makotemplates.org/) installed (only
  needed if Meson cannot find it via your distro packages).
- Meson ≥ 0.56.0 and Ninja.
- A C11 compiler.

```sh
meson setup builddir
ninja -C builddir
meson test -C builddir
```

By default Meson reads `npt_registry.json` and the two overlay files from
the source tree. The paths can be overridden; `overlay` is a
comma-separated list, applied in the order given:

```sh
meson setup builddir \
    -Djson=path/to/registry.json \
    -Doverlay=path/to/generated.json,path/to/manual.json
```

The build emits four custom-target groups into the build directory:

- `npt_protocol_directx_types` — Microsoft-layout C types header.
- `npt_protocol_host` — host (decoder + dispatch) headers, including
  shared `npt_protocol_defs.h`, `npt_protocol_common_*`, per-family
  headers, top-level function dispatch, and the umbrella
  `npt_protocol_host.h`.
- `npt_protocol_guest` — guest (encoder) headers, plus the umbrella
  `npt_protocol_guest.h`.
- `npt_protocol_client` — per-family COM client header + out-of-line
  `.c` bodies, the global IID→ctor table, and `npt_client_families.txt`.
  Compiled by the consumer (e.g. mesa), not by this repository.

## Refreshing the registry from MIDL

`npt_registry.json` and `npt_registry_overlay_generated.json` are checked
in. To regenerate them from a Windows SDK:

```sh
pip install midl-classic
./tools/convert_midl.py \
    -o npt_registry.json \
    -g npt_registry_overlay_generated.json \
    dxgiformat.idl \
    dxgicommon.idl \
    dxgitype.idl \
    dxgi.idl \
    dxgi1_2.idl \
    dxgi1_3.idl \
    dxgi1_4.idl \
    dxgi1_5.idl \
    dxgi1_6.idl \
    d3dcommon.idl \
    d3d11.idl \
    d3d11_1.idl \
    d3d11_2.idl \
    d3d11_3.idl \
    d3d11_4.idl \
    d3d11on12.idl \
    d3d12.idl
```

All MIDL files must live in the same directory; pass them in dependency
order (base types first).

The script prints what changed compared to the files it replaced. **Review
that output before committing.** The generated overlay is built from
naming patterns in the SDK, and a new SDK can break a pattern without
causing an error.

## Where to make a change

The generators read `npt_registry.json`, then apply the generated overlay,
then the manual overlay. A later file overrides an earlier one.

| If you want to... | Then... |
| --- | --- |
| add something the MIDL files do not describe (wire ids, `skip_default`, `unsupported`, host-side checks) | add it to `npt_registry_overlay_manual.json` |
| fix a wrong entry in a generated file | override it in `npt_registry_overlay_manual.json` |
| pick up something the MIDL parser already reports (an attribute, an annotation) | change `convert_midl.py` so it is written to `npt_registry.json` |
| derive something from a naming pattern or a comment in the MIDL files | add a rule to `TextRules` in `convert_midl.py` so it is written to `npt_registry_overlay_generated.json` |

Never edit the two generated files by hand; the next regeneration
overwrites them.

## Overlays

Overlays are JSON documents that share the registry schema and are merged
on top of `npt_registry.json` at every generator invocation. The manual
overlay carries information that cannot be expressed in MIDL, for
example:

- typedef base types (`{"name": "DWORD", "primitive": "uint32_t"}`),
- group/id assignments for top-level entry points like
  `D3D11CreateDevice` (top-level functions without a group/id are
  dropped from the wire),
- per-method tweaks such as `skip_default: true` to opt a method out of
  the generator's default thunk in favour of a hand-written one,
- `unsupported: true` on a method the protocol cannot carry (one that
  returns a pointer, hands back host memory, or has a reply of no bounded
  size, which the generator refuses on the wire): it gets no command on
  the wire and its default thunk fails the call locally,
- `canonical` on a method that returns a COM object, only where it differs
  from the default for its name: a `Create*`/`Open*` method defaults to
  `false` (a new object: the guest mints its id, no reply), any other to
  `true` (the reply names the id the host registered the object under,
  an existing id for an object the host already knows; correct either
  way, so a method added without thought is never wrong, only one round
  trip slower). `"memo"` additionally memoizes a lifetime-fixed getter's
  answer on the wrapper.
- per-parameter fixes (handle classification, input/output direction,
  array counts),
- `range_checks: true` on an interface, so that the host rejects a call
  whose parameters fall outside the ranges the MIDL declares for them
  (`_In_range_`); `slot_range` on a parameter sets such a limit by hand
  where the MIDL has none or has it wrong,
- `manual_codec: true` on a struct whose wire form no field annotation
  can express: its codec is hand-written in `codecs/`.

Arrays of typed objects are merged by `name` (or by `index` for positional
overrides). See `docs/neptune_command_serialization.txt` for the full
merge rules.

## Adding a new interface

When the generator encounters an interface whose GUID is not pinned in
`npt_interface_ids.json`, it refuses to emit code. To allocate the next
free id:

```sh
./tools/npt_allocate_interface_id.py ID3D11Foo aec22fb8-76f3-4639-9be0-28eb43a67a2e
```

The script is idempotent: repeated invocations with the same arguments
print the existing id rather than re-allocating. Retired interfaces stay
in the file with `"retired": true` so their slots are reserved forever.

## Tests

`tests/` builds a roundtrip executable that exercises every encode/decode
pair via generator-emitted fixtures. Run it through Meson:

```sh
meson test -C builddir
```

The `roundtrip` test has a 120-second timeout and exits non-zero on the
first mismatch.

## License

Apache-2.0. See [`LICENSE`](LICENSE).
