# Copyright 2026 Turing Software LLC
# SPDX-License-Identifier: Apache-2.0

tests_inc = include_directories('.')

if cc.get_id() == 'msvc' or cc.get_id() == 'clang-cl'
  test_c_args = [
    '/wd4100',  # unreferenced formal parameter (=-Wno-unused-parameter)
    '/wd4505',  # unreferenced local function has been removed (=-Wno-unused-function)
    '/wd4189',  # local variable is initialized but not referenced
    '/wd4101',  # unreferenced local variable
    '/wd4127',  # conditional expression is constant
    '/wd4244',  # conversion, possible loss of data
    '/wd4267',  # conversion from size_t, possible loss of data
    '/wd4245',  # conversion from int to unsigned, signed/unsigned mismatch
    '/wd4389',  # signed/unsigned mismatch
    '/wd4018',  # signed/unsigned mismatch in comparison
    '/wd4459',  # declaration of X hides global declaration
    '/wd4456',  # declaration of X hides previous local declaration
    '/wd4457',  # declaration of X hides function parameter
  ]
else
  test_c_args = [
    '-Wno-unused-function',
    '-Wno-unused-parameter',
  ]
endif

# --- Test generator ---
npt_testgen_outputs = [
  'test_roundtrip_guest.c',
  'test_roundtrip_host.c',
  'test_roundtrip.c',
  'npt_test_ids.h',
]

npt_testgen = custom_target(
  'npt_testgen',
  input: ['../tools/npt_testgen.py'],
  output: npt_testgen_outputs,
  command: [
    py, '@INPUT0@',
    '--outdir', meson.current_build_dir(),
    '--json', meson.current_source_dir() / '..' / npt_json,
    '--overlay', meson.current_source_dir() / '..' / npt_overlay,
  ],
  depend_files: [
    npt_json_files,
    files('../tools/npt_registry.py'),
  ],
  build_by_default: true,
)

# --- Roundtrip test ---
# Two static libraries because host and guest protocol headers conflict
# (same-named static inline functions).

test_roundtrip_host_lib = static_library(
  'test_roundtrip_host',
  npt_testgen[1],  # test_roundtrip_host.c
  'test_roundtrip_manual.c',
  npt_testgen[3],  # npt_test_ids.h (header dep)
  npt_protocol_host,
  npt_protocol_directx_types,
  include_directories: [tests_inc],
  c_args: test_c_args,
)

# One client family, built against the tests' npt_com.h, so the tests can
# call its default thunks: the DRED family's methods are unsupported, and
# fail without going to the host.  test_client_dred.c includes its source;
# the header here only orders the build after the client target.  (The
# other client sources are left out: each needs the consumer's whole
# object model.)
test_client_sources = ['test_client_dred.c']
i = 0
foreach family : command_headers
  if family == 'id3d12deviceremovedextendeddata'
    test_client_sources += npt_protocol_client[i]
  endif
  i += 2
endforeach

test_roundtrip_guest_lib = static_library(
  'test_roundtrip_guest',
  npt_testgen[0],  # test_roundtrip_guest.c
  'test_roundtrip_manual_guest.c',
  npt_testgen[3],  # npt_test_ids.h (header dep)
  test_client_sources,
  npt_protocol_guest,
  npt_protocol_host,  # for npt_protocol_defs.h
  npt_protocol_directx_types,
  include_directories: [tests_inc],
  c_args: test_c_args,
)

test_roundtrip = executable(
  'test_roundtrip',
  npt_testgen[2],  # test_roundtrip.c (main runner only)
  npt_testgen[3],  # npt_test_ids.h (header dep)
  link_with: [test_roundtrip_host_lib, test_roundtrip_guest_lib],
  include_directories: [tests_inc],
  c_args: test_c_args,
)

test('roundtrip', test_roundtrip, timeout: 120)

# The list of D3D capabilities published with the capset (transport header).
test_capset_d3d = executable(
  'test_capset_d3d',
  'test_capset_d3d.c',
  npt_protocol_host,  # npt_protocol_transport.h, npt_protocol_defs.h
  npt_protocol_directx_types,
  include_directories: [tests_inc],
  c_args: test_c_args,
)

test('capset-d3d', test_capset_d3d)

# The layout of the event commands both ends cast directly (transport header).
test_transport_event = executable(
  'test_transport_event',
  'test_transport_event.c',
  npt_protocol_host,  # npt_protocol_transport.h, npt_protocol_defs.h
  npt_protocol_directx_types,
  include_directories: [tests_inc],
  c_args: test_c_args,
)

test('transport-event', test_transport_event)
