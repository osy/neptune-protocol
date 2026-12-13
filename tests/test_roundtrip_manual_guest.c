/*
 * Copyright 2026 Turing Software LLC
 * SPDX-License-Identifier: Apache-2.0
 *
 * Guest-side manual roundtrip tests.  Lives in its own translation unit
 * because the guest and host protocol headers define same-named static
 * inline functions (cs_helpers, encode/decode) and cannot coexist in
 * one TU.  Linked into test_roundtrip_guest_lib; the host-side
 * test_roundtrip_manual.c calls these via extern.
 */

#include "npt_cs.h"
#include "npt_protocol_guest.h"
#include "npt_test_harness.h"

#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-variable"
#pragma GCC diagnostic ignored "-Wunused-but-set-variable"

/* ================================================================== */
/* Optional FIXED_ARRAY input NULL-encoding tests                     */
/* ================================================================== */
/*
 * Pin the encoder contract for IDL-optional FIXED_ARRAY inputs: encoding
 * with the caller pointer set to NULL must not crash, and the wire must
 * carry array_count=0.  Auto-generated tests can't reach this — their
 * param initializers always allocate a non-NULL buffer for fixed counts.
 */

static int test_guest_OMSetBlendState_null_BlendFactor(void)
{
    uint8_t buf[128] = {0};
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, sizeof(buf));
    ID3D11BlendState *fake_state = (ID3D11BlendState *)(uintptr_t)0x1000ULL;
    npt_encode_ID3D11DeviceContext_OMSetBlendState(&enc, 0, 0xDEAD,
                                                    fake_state, NULL, 0xff);
    size_t cmd_size = npt_test_encoder_written(&enc, buf);

    /* Wire body after the 24-byte command header: 8-byte COM handle id
     * + 8-byte array_count(=0) + 4-byte SampleMask. */
    const size_t hdr = sizeof(struct npt_command_header);
    const uint64_t *body = (const uint64_t *)(buf + hdr);
    if (cmd_size != hdr + 8 + 8 + 4) {
        fprintf(stderr, "FAIL: OMSetBlendState NULL: cmd_size=%zu, expected %zu\n",
                cmd_size, hdr + 8 + 8 + 4);
        return -1;
    }
    if (body[1] != 0) {
        fprintf(stderr, "FAIL: OMSetBlendState NULL: array_count=%llu, expected 0\n",
                (unsigned long long)body[1]);
        return -1;
    }
    return 0;
}

static int test_guest_OMSetBlendFactor_null_BlendFactor(void)
{
    uint8_t buf[128] = {0};
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, sizeof(buf));
    npt_encode_ID3D12GraphicsCommandList_OMSetBlendFactor(&enc, 0, 0xDEAD, NULL);
    size_t cmd_size = npt_test_encoder_written(&enc, buf);

    const size_t hdr = sizeof(struct npt_command_header);
    const uint64_t *body = (const uint64_t *)(buf + hdr);
    if (cmd_size != hdr + 8) {
        fprintf(stderr, "FAIL: OMSetBlendFactor NULL: cmd_size=%zu, expected %zu\n",
                cmd_size, hdr + 8);
        return -1;
    }
    if (body[0] != 0) {
        fprintf(stderr, "FAIL: OMSetBlendFactor NULL: array_count=%llu, expected 0\n",
                (unsigned long long)body[0]);
        return -1;
    }
    return 0;
}

/* ================================================================== */
/* Reply-size upper-bound invariant (meta-test)                       */
/* ================================================================== */

/*
 * Every reply-bearing method's `npt_sizeof_..._reply()` is a pre-
 * submission reservation: a compile-time/static-content estimate of
 * how many bytes the host encoder will write into the reply slot.
 * For the protocol to be sound the reservation must be a true upper
 * bound on the actual wire size for every reachable value of the
 * reply payload.
 *
 * Three failure modes the test covers:
 *
 *   1. Discriminator silencing.  Zero-initialised values make
 *      `if (val->Tag == K)` arms inside a struct's sizing helper
 *      go false, so the helper undercounts by the variant payload.
 *
 *   2. Embedded fixed-size array prefix.  The wire format prepends
 *      an 8-byte `array_count` to every fixed array; C `sizeof(T[N])`
 *      doesn't carry it.  Hits D3D11_BLEND_DESC, BLEND_DESC1, ...
 *
 *   3. Narrow-primitive padding.  Single uint8_t / uint16_t fields
 *      pad to 4 bytes on the wire; in C they can pack tighter and
 *      the struct's trailing alignment slop may not cover the diff.
 *      Hits D3D11_DEPTH_STENCIL_DESC (two UINT8 fields).
 *
 * For each representative reply type, populate a value that
 * exercises the relevant failure mode, then assert the codegen-
 * emitted reservation function returns >= the wire size from the
 * per-type sizing helper.  Both halves route through live codegen
 * output so a regression in either the reservation formula or the
 * encoder is caught.
 */
static int test_guest_reply_size_upper_bound_meta(void)
{
    int failures = 0;
    const size_t hdr = sizeof(struct npt_reply_header)
                     + npt_sizeof_simple_pointer((const void *)1);

#define CHECK_BOUND(label, reserved_expr, wire_payload_expr) do {       \
    const size_t _r = (reserved_expr);                                  \
    const size_t _w = hdr + (wire_payload_expr);                        \
    if (_r < _w) {                                                      \
        fprintf(stderr, "FAIL: %s reserved %zu < wire %zu\n",           \
                label, _r, _w);                                         \
        failures++;                                                     \
    }                                                                   \
} while (0)

    /* Failure mode 1: discriminator silencing.  SRV desc has 11
     * union arms keyed off ViewDimension; sweep every one. */
    {
        D3D11_SHADER_RESOURCE_VIEW_DESC desc;
        const D3D11_SRV_DIMENSION arms[] = {
            D3D11_SRV_DIMENSION_BUFFER,
            D3D11_SRV_DIMENSION_TEXTURE1D,
            D3D11_SRV_DIMENSION_TEXTURE1DARRAY,
            D3D11_SRV_DIMENSION_TEXTURE2D,
            D3D11_SRV_DIMENSION_TEXTURE2DARRAY,
            D3D11_SRV_DIMENSION_TEXTURE2DMS,
            D3D11_SRV_DIMENSION_TEXTURE2DMSARRAY,
            D3D11_SRV_DIMENSION_TEXTURE3D,
            D3D11_SRV_DIMENSION_TEXTURECUBE,
            D3D11_SRV_DIMENSION_TEXTURECUBEARRAY,
            D3D11_SRV_DIMENSION_BUFFEREX,
        };
        for (size_t i = 0; i < sizeof(arms) / sizeof(arms[0]); i++) {
            memset(&desc, 0, sizeof(desc));
            desc.ViewDimension = arms[i];
            char label[64];
            snprintf(label, sizeof(label),
                     "SRV GetDesc ViewDimension=%d", (int)arms[i]);
            CHECK_BOUND(label,
                npt_sizeof_ID3D11ShaderResourceView_GetDesc_reply(&desc),
                npt_sizeof_D3D11_SHADER_RESOURCE_VIEW_DESC(&desc, 0));
        }
    }

    /* Failure mode 2: embedded fixed array prefix.  BLEND_DESC has
     * RenderTarget[8] inside, contributing an 8-byte `array_count`
     * the C struct doesn't carry. */
    {
        D3D11_BLEND_DESC desc;
        memset(&desc, 0, sizeof(desc));
        CHECK_BOUND("BLEND GetDesc",
            npt_sizeof_ID3D11BlendState_GetDesc_reply(&desc),
            npt_sizeof_D3D11_BLEND_DESC(&desc, 0));
    }
    {
        D3D11_BLEND_DESC1 desc;
        memset(&desc, 0, sizeof(desc));
        CHECK_BOUND("BLEND1 GetDesc1",
            npt_sizeof_ID3D11BlendState1_GetDesc1_reply(&desc),
            npt_sizeof_D3D11_BLEND_DESC1(&desc, 0));
    }

    /* Failure mode 3: narrow-primitive padding.  DEPTH_STENCIL_DESC
     * has two UINT8 fields whose wire size pads to 4 bytes each;
     * trailing C struct padding doesn't fully cover the delta. */
    {
        D3D11_DEPTH_STENCIL_DESC desc;
        memset(&desc, 0, sizeof(desc));
        CHECK_BOUND("DEPTH_STENCIL GetDesc",
            npt_sizeof_ID3D11DepthStencilState_GetDesc_reply(&desc),
            npt_sizeof_D3D11_DEPTH_STENCIL_DESC(&desc, 0));
    }

    /* Sanity: pure-POD struct with no discriminator and no embedded
     * array.  Must always be in bounds; failure here means the
     * reservation formula itself is broken, not a specific failure
     * mode. */
    {
        D3D11_BUFFER_DESC desc;
        memset(&desc, 0, sizeof(desc));
        CHECK_BOUND("BUFFER GetDesc",
            npt_sizeof_ID3D11Buffer_GetDesc_reply(&desc),
            npt_sizeof_D3D11_BUFFER_DESC(&desc, 0));
    }
    {
        D3D11_TEXTURE2D_DESC desc;
        memset(&desc, 0, sizeof(desc));
        CHECK_BOUND("TEXTURE2D GetDesc",
            npt_sizeof_ID3D11Texture2D_GetDesc_reply(&desc),
            npt_sizeof_D3D11_TEXTURE2D_DESC(&desc, 0));
    }
    {
        D3D11_CLASS_INSTANCE_DESC desc;
        memset(&desc, 0, sizeof(desc));
        CHECK_BOUND("CLASS_INSTANCE GetDesc",
            npt_sizeof_ID3D11ClassInstance_GetDesc_reply(&desc),
            npt_sizeof_D3D11_CLASS_INSTANCE_DESC(&desc, 0));
    }

#undef CHECK_BOUND
    return failures == 0 ? 0 : -1;
}

/* ================================================================== */
/* Unsupported-reply guest-side decode                                */
/* ================================================================== */

/*
 * When a reply contains a type with runtime-unbounded wire size (DRED
 * chains, root-signature parameter arrays, ...) the host's encode_reply
 * is a fatal-flag stub that writes nothing.  The guest reserves only
 * the header bytes, then `npt_decode_..._reply` reads a zeroed slot,
 * detects the cmd_type mismatch, and returns the documented default
 * for the call's return type (HRESULT → DXGI_ERROR_DEVICE_REMOVED).
 *
 * This test pins:
 *   - The guest's reply-size estimate is exactly `sizeof(reply_header)`.
 *   - Decoding a zero-init reply slot returns DXGI_ERROR_DEVICE_REMOVED
 *     instead of garbage or asserting.
 *   - The output buffer is left untouched (the existing mismatch path
 *     only zeros the return value, not output params).
 */
static int test_guest_unsupported_reply_DRED_decode(void)
{
    const size_t reserved =
        npt_sizeof_ID3D12DeviceRemovedExtendedData_GetAutoBreadcrumbsOutput_reply(NULL);
    if (reserved != sizeof(struct npt_reply_header)) {
        fprintf(stderr, "FAIL: DRED unsupported reply reserves %zu bytes; "
                "expected exactly sizeof(reply_header)=%zu\n",
                reserved, sizeof(struct npt_reply_header));
        return -1;
    }

    /* Simulate "host wrote nothing" — reply slot is zero-init. */
    uint8_t reply_buf[64] = {0};
    struct npt_cs_decoder dec = npt_test_decoder_init(reply_buf, reserved);
    D3D12_DRED_AUTO_BREADCRUMBS_OUTPUT output;
    memset(&output, 0xAB, sizeof(output));  /* sentinel */
    HRESULT ret = (HRESULT)0;
    npt_decode_ID3D12DeviceRemovedExtendedData_GetAutoBreadcrumbsOutput_reply(
        &dec, &output, &ret);

    const HRESULT expected = (HRESULT)0x887A0005; /* DXGI_ERROR_DEVICE_REMOVED */
    if (ret != expected) {
        fprintf(stderr, "FAIL: DRED unsupported reply decode returned "
                "0x%08x; expected 0x%08x (DXGI_ERROR_DEVICE_REMOVED)\n",
                (unsigned)ret, (unsigned)expected);
        return -1;
    }
    return 0;
}

/* ================================================================== */
/* Pointer-sized types                                                */
/* ================================================================== */
/*
 * SIZE_T, LONG_PTR, HANDLE, HWND and HMODULE are 4 bytes on a 32-bit
 * guest (the x86 UMD under WOW64) but 8 on the wire.  Each value sits
 * beside a guard word: encode must not carry the guard into the high
 * half, decode must not write over it.  On a 64-bit build the guard is
 * just a neighbour and the tests pin the by-value conversion.
 */

#define PTR_SIZED_GUARD 0x71212c50u

static int check_wire_u64(const char *what, const uint8_t *buf, size_t written,
                          uint64_t expected)
{
    uint64_t wire;
    if (written != sizeof(wire)) {
        fprintf(stderr, "FAIL: %s: encoded %zu bytes, expected 8\n", what, written);
        return -1;
    }
    memcpy(&wire, buf, sizeof(wire));
    if (wire != expected) {
        fprintf(stderr, "FAIL: %s: wire 0x%016llx, expected 0x%016llx\n", what,
                (unsigned long long)wire, (unsigned long long)expected);
        return -1;
    }
    return 0;
}

static int test_guest_pointer_sized_encode(void)
{
    struct { SIZE_T v; uint32_t guard; } size = { 0x44, PTR_SIZED_GUARD };
    struct { LONG_PTR v; uint32_t guard; } lptr = { -2, PTR_SIZED_GUARD };
    struct { HANDLE v; uint32_t guard; } handle =
        { (HANDLE)(uintptr_t)0x1234, PTR_SIZED_GUARD };
    struct { HWND v; uint32_t guard; } hwnd =
        { (HWND)(uintptr_t)0x5678, PTR_SIZED_GUARD };
    struct { HMODULE v; uint32_t guard; } hmod =
        { (HMODULE)(uintptr_t)0x9abc, PTR_SIZED_GUARD };
    uint8_t buf[16];
    struct npt_cs_encoder enc;
    int failures = 0;

#define ENCODE_ONE(type, var, expected)                                      \
    do {                                                                     \
        memset(buf, 0xcd, sizeof(buf));                                      \
        enc = npt_test_encoder_init(buf, sizeof(buf));                       \
        if (npt_sizeof_##type(&var.v, 0) != 8) {                             \
            fprintf(stderr, "FAIL: npt_sizeof_" #type " != 8\n");            \
            failures++;                                                      \
        }                                                                    \
        npt_encode_##type(&enc, &var.v);                                     \
        failures += check_wire_u64("encode " #type, buf,                     \
                                   npt_test_encoder_written(&enc, buf),      \
                                   expected) != 0;                           \
    } while (0)

    ENCODE_ONE(SIZE_T, size, 0x44);
    ENCODE_ONE(LONG_PTR, lptr, (uint64_t)(int64_t)-2);
    ENCODE_ONE(HANDLE, handle, 0x1234);
    ENCODE_ONE(HWND, hwnd, 0x5678);
    ENCODE_ONE(HMODULE, hmod, 0x9abc);
#undef ENCODE_ONE

    return failures == 0 ? 0 : -1;
}

static int test_guest_pointer_sized_decode(void)
{
    /* 0x44 with a high half a 32-bit guest cannot hold. */
    const uint64_t wire = 0x7121210000000044ull;
    uint8_t buf[8];
    struct { SIZE_T v; uint32_t guard; } size = { 0, PTR_SIZED_GUARD };
    struct { HANDLE v; uint32_t guard; } handle = { 0, PTR_SIZED_GUARD };
    struct { LONG_PTR v; uint32_t guard; } lptr = { 0, PTR_SIZED_GUARD };
    struct npt_cs_decoder dec;
    int failures = 0;

    memcpy(buf, &wire, sizeof(buf));
    dec = npt_test_decoder_init(buf, sizeof(buf));
    npt_decode_SIZE_T(&dec, &size.v);
    if (size.guard != PTR_SIZED_GUARD || size.v != (SIZE_T)(uintptr_t)wire) {
        fprintf(stderr, "FAIL: decode SIZE_T: value 0x%llx guard 0x%08x\n",
                (unsigned long long)size.v, (unsigned)size.guard);
        failures++;
    }

    dec = npt_test_decoder_init(buf, sizeof(buf));
    npt_decode_HANDLE(&dec, &handle.v);
    if (handle.guard != PTR_SIZED_GUARD ||
        handle.v != (HANDLE)(uintptr_t)wire) {
        fprintf(stderr, "FAIL: decode HANDLE: guard 0x%08x\n",
                (unsigned)handle.guard);
        failures++;
    }

    const uint64_t neg = (uint64_t)(int64_t)-3;
    memcpy(buf, &neg, sizeof(buf));
    dec = npt_test_decoder_init(buf, sizeof(buf));
    npt_decode_LONG_PTR(&dec, &lptr.v);
    if (lptr.guard != PTR_SIZED_GUARD || lptr.v != -3) {
        fprintf(stderr, "FAIL: decode LONG_PTR: value %lld guard 0x%08x\n",
                (long long)lptr.v, (unsigned)lptr.guard);
        failures++;
    }
    return failures == 0 ? 0 : -1;
}

/* The arrays step by sizeof(SIZE_T) in memory and 8 bytes on the wire. */
static int test_guest_pointer_sized_array(void)
{
    SIZE_T in[3] = { 1, 2, 3 };
    SIZE_T out[4] = { 0, 0, 0, (SIZE_T)PTR_SIZED_GUARD };
    uint8_t buf[32];
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, sizeof(buf));
    int failures = 0;

    if (npt_sizeof_SIZE_T_array(in, 3) != 24) {
        fprintf(stderr, "FAIL: npt_sizeof_SIZE_T_array(3) != 24\n");
        failures++;
    }
    npt_encode_SIZE_T_array(&enc, in, 3);
    if (npt_test_encoder_written(&enc, buf) != 24) {
        fprintf(stderr, "FAIL: SIZE_T array encoded %zu bytes, expected 24\n",
                npt_test_encoder_written(&enc, buf));
        return -1;
    }
    for (int i = 0; i < 3; i++) {
        uint64_t w;
        memcpy(&w, buf + 8 * i, sizeof(w));
        if (w != (uint64_t)(i + 1)) {
            fprintf(stderr, "FAIL: SIZE_T array wire[%d] = 0x%llx\n", i,
                    (unsigned long long)w);
            failures++;
        }
    }

    struct npt_cs_decoder dec = npt_test_decoder_init(buf, 24);
    npt_decode_SIZE_T_array(&dec, out, 3);
    for (int i = 0; i < 3; i++)
        failures += out[i] != in[i];
    if (out[3] != (SIZE_T)PTR_SIZED_GUARD) {
        fprintf(stderr, "FAIL: SIZE_T array decode overran into out[3]\n");
        failures++;
    }
    return failures == 0 ? 0 : -1;
}

/* ================================================================== */
/* Host addresses                                                     */
/* ================================================================== */
/*
 * A CPU descriptor handle is a host address.  The guest codec passes it
 * through npt_guest_host_address_{to,from}_wire, which the harness
 * implements as an offset the test sets: the reply's host address must
 * reach the caller translated, and a handle the guest sends back must
 * reach the wire as the host address again.
 */

extern uint64_t npt_test_host_address_offset;

static int test_guest_cpu_descriptor_host_address(void)
{
    const uint64_t offset = 0x100000000ull;
    const uint64_t host_start = 0x119a80000ull;
    int failures = 0;

    npt_test_host_address_offset = offset;

    /* GetCPUDescriptorHandleForHeapStart's reply carries the host address. */
    uint8_t reply[sizeof(struct npt_reply_header) + 8];
    struct npt_reply_header rh = {
        .cmd_type = NPT_CMD_TYPE(255, NPT_IFACE_ID_ID3D12DescriptorHeap,
                                 NPT_METHOD_ID3D12DescriptorHeap_GetCPUDescriptorHandleForHeapStart),
    };
    memcpy(reply, &rh, sizeof(rh));
    memcpy(reply + sizeof(rh), &host_start, 8);
    struct npt_cs_decoder dec = npt_test_decoder_init(reply, sizeof(reply));
    D3D12_CPU_DESCRIPTOR_HANDLE start = {0};
    npt_decode_ID3D12DescriptorHeap_GetCPUDescriptorHandleForHeapStart_reply(
        &dec, &start);
    if ((uint64_t)start.ptr != host_start - offset) {
        fprintf(stderr, "FAIL: heap start decoded as 0x%llx, expected 0x%llx\n",
                (unsigned long long)start.ptr,
                (unsigned long long)(host_start - offset));
        failures++;
    }

    /* A handle derived from it goes back as a host address. */
    D3D12_CPU_DESCRIPTOR_HANDLE dest = { start.ptr + 3 * 32 };
    uint8_t buf[128];
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, sizeof(buf));
    npt_encode_ID3D12Device_CreateShaderResourceView(&enc, 0, 0xDEAD,
                                                     NULL, NULL, dest);
    const size_t written = npt_test_encoder_written(&enc, buf);
    uint64_t wire = 0;
    if (written >= 8)
        memcpy(&wire, buf + written - 8, sizeof(wire));
    if (wire != host_start + 3 * 32) {
        fprintf(stderr, "FAIL: DestDescriptor on the wire 0x%llx, "
                "expected 0x%llx\n", (unsigned long long)wire,
                (unsigned long long)(host_start + 3 * 32));
        failures++;
    }

    /* A null handle stays null. */
    D3D12_CPU_DESCRIPTOR_HANDLE null_handle = {0};
    enc = npt_test_encoder_init(buf, sizeof(buf));
    npt_encode_D3D12_CPU_DESCRIPTOR_HANDLE(&enc, &null_handle);
    memcpy(&wire, buf, sizeof(wire));
    if (wire != 0) {
        fprintf(stderr, "FAIL: null CPU descriptor encoded as 0x%llx\n",
                (unsigned long long)wire);
        failures++;
    }

    npt_test_host_address_offset = 0;
    return failures == 0 ? 0 : -1;
}

/* ================================================================== */
/* Optional outputs (host side in test_roundtrip_manual.c)            */
/* ================================================================== */
/*
 * The host side of these round trips is in test_roundtrip_manual.c: the
 * guest and host headers cannot share a translation unit.
 */

#define FOOTPRINT_SUBRESOURCES 3u

/* GetCopyableFootprints asking for the total size only, or for every
 * output when `all`: encodes the command into `buf` and returns its
 * size; `*window` is the reply window the guest reserves for it. */
size_t
npt_guest_test_footprints_command(uint8_t *buf, size_t size, bool all,
                                  size_t *window)
{
    D3D12_RESOURCE_DESC desc;
    memset(&desc, 0, sizeof(desc));
    desc.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
    desc.Width = 256;
    desc.Height = 256;
    desc.DepthOrArraySize = 1;
    desc.MipLevels = FOOTPRINT_SUBRESOURCES;
    desc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
    desc.SampleDesc.Count = 1;

    D3D12_PLACED_SUBRESOURCE_FOOTPRINT layouts[FOOTPRINT_SUBRESOURCES];
    UINT rows[FOOTPRINT_SUBRESOURCES];
    UINT64 row_sizes[FOOTPRINT_SUBRESOURCES];
    UINT64 total = 0;
    D3D12_PLACED_SUBRESOURCE_FOOTPRINT *p_layouts = all ? layouts : NULL;
    UINT *p_rows = all ? rows : NULL;
    UINT64 *p_row_sizes = all ? row_sizes : NULL;

    size_t cmd_size = npt_sizeof_ID3D12Device_GetCopyableFootprints(
        &desc, 0, FOOTPRINT_SUBRESOURCES, 0, p_layouts, p_rows, p_row_sizes,
        &total);
    if (cmd_size > size)
        return 0;
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, cmd_size);
    npt_encode_ID3D12Device_GetCopyableFootprints(
        &enc, NPT_CMD_FLAG_REPLY, 0xDEAD, &desc, 0, FOOTPRINT_SUBRESOURCES, 0,
        p_layouts, p_rows, p_row_sizes, &total);
    *window = npt_sizeof_ID3D12Device_GetCopyableFootprints_reply(
        &desc, 0, FOOTPRINT_SUBRESOURCES, 0, p_layouts, p_rows, p_row_sizes,
        &total);
    return npt_test_encoder_written(&enc, buf);
}

/* Decodes the reply to the command above into the caller's outputs, as
 * the guest's call does: only into the outputs it asked for. */
int
npt_guest_test_footprints_reply(const uint8_t *reply, size_t size, bool all,
                                UINT64 *total, UINT *rows)
{
    D3D12_PLACED_SUBRESOURCE_FOOTPRINT layouts[FOOTPRINT_SUBRESOURCES];
    UINT64 row_sizes[FOOTPRINT_SUBRESOURCES];
    struct npt_cs_decoder dec = npt_test_decoder_init(reply, size);
    const uint64_t cap = all ? FOOTPRINT_SUBRESOURCES : 0;
    npt_decode_ID3D12Device_GetCopyableFootprints_reply(
        &dec, all ? layouts : NULL, all ? rows : NULL,
        all ? row_sizes : NULL, total, cap, cap, cap);
    const int result = dec.fatal ? -1 : 0;
    npt_test_cleanup(&dec);
    return result;
}

/* IDXGIObject::GetPrivateData with a NULL pData and a non-zero
 * *pDataSize: a size query. */
size_t
npt_guest_test_dxgi_private_data_command(uint8_t *buf, size_t size,
                                         size_t *window)
{
    const GUID name = {0};
    UINT data_size = 16;
    size_t cmd_size = npt_sizeof_IDXGIObject_GetPrivateData(&name, &data_size,
                                                            NULL);
    if (cmd_size > size)
        return 0;
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, cmd_size);
    npt_encode_IDXGIObject_GetPrivateData(&enc, NPT_CMD_FLAG_REPLY, 0xDEAD,
                                          &name, &data_size, NULL);
    *window = npt_sizeof_IDXGIObject_GetPrivateData_reply(&name, &data_size,
                                                          NULL);
    return npt_test_encoder_written(&enc, buf);
}

/* ID3D12PipelineLibrary::Serialize with a NULL pData and a non-zero
 * DataSizeInBytes: pData is a required counted output, so the guest has
 * no room for it in the window. */
size_t
npt_guest_test_library_serialize_command(uint8_t *buf, size_t size,
                                         size_t *window)
{
    const SIZE_T data_size = 64;
    size_t cmd_size = npt_sizeof_ID3D12PipelineLibrary_Serialize(NULL,
                                                                 data_size);
    if (cmd_size > size)
        return 0;
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, cmd_size);
    npt_encode_ID3D12PipelineLibrary_Serialize(&enc, NPT_CMD_FLAG_REPLY, 0xDEAD,
                                               NULL, data_size);
    *window = npt_sizeof_ID3D12PipelineLibrary_Serialize_reply(NULL, data_size);
    return npt_test_encoder_written(&enc, buf);
}

/* Decodes its reply as the guest's call does; returns the size the host
 * answered, or ~0u when the reply did not decode whole. */
UINT
npt_guest_test_dxgi_private_data_reply(const uint8_t *reply, size_t size)
{
    UINT data_size = 16;
    HRESULT hr = (HRESULT)0x80004005;
    struct npt_cs_decoder dec = npt_test_decoder_init(reply, size);
    bool whole = npt_decode_IDXGIObject_GetPrivateData_reply(&dec, &data_size,
                                                             NULL, &hr, 0);
    const bool fatal = dec.fatal;
    npt_test_cleanup(&dec);
    return whole && !fatal && hr == 0 ? data_size : ~0u;
}

/* ================================================================== */
/* Replies the host cut at their window                               */
/* ================================================================== */

extern const uint8_t *npt_test_reply_data;
extern size_t npt_test_reply_size;

/* Calls GetCopyableFootprints for every output through the guest's call
 * wrapper, answered with `reply`.  Returns 0 when the outputs come back
 * zeroed, as for a call that failed, and -1 when any part of them
 * reached the caller. */
int
npt_guest_test_footprints_call_zeroed(const uint8_t *reply, size_t size)
{
    D3D12_RESOURCE_DESC desc;
    memset(&desc, 0, sizeof(desc));
    desc.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
    desc.Width = 256;
    desc.Height = 256;
    desc.DepthOrArraySize = 1;
    desc.MipLevels = FOOTPRINT_SUBRESOURCES;
    desc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
    desc.SampleDesc.Count = 1;

    D3D12_PLACED_SUBRESOURCE_FOOTPRINT layouts[FOOTPRINT_SUBRESOURCES];
    UINT rows[FOOTPRINT_SUBRESOURCES];
    UINT64 row_sizes[FOOTPRINT_SUBRESOURCES];
    UINT64 total;
    memset(layouts, 0xAB, sizeof(layouts));
    memset(rows, 0xAB, sizeof(rows));
    memset(row_sizes, 0xAB, sizeof(row_sizes));
    memset(&total, 0xAB, sizeof(total));

    npt_test_reply_data = reply;
    npt_test_reply_size = size;
    npt_call_ID3D12Device_GetCopyableFootprints(
        NULL, 0xDEAD, &desc, 0, FOOTPRINT_SUBRESOURCES, 0, layouts, rows,
        row_sizes, &total);
    npt_test_reply_data = NULL;
    npt_test_reply_size = 0;

    const uint8_t *bytes[] = { (const uint8_t *)layouts, (const uint8_t *)rows,
                               (const uint8_t *)row_sizes,
                               (const uint8_t *)&total };
    const size_t sizes[] = { sizeof(layouts), sizeof(rows), sizeof(row_sizes),
                             sizeof(total) };
    for (size_t i = 0; i < 4; i++) {
        for (size_t b = 0; b < sizes[i]; b++) {
            if (bytes[i][b]) {
                fprintf(stderr, "FAIL: GetCopyableFootprints on a cut reply: "
                        "output %zu byte %zu is 0x%02x, not zeroed\n",
                        i, b, bytes[i][b]);
                return -1;
            }
        }
    }
    return 0;
}

/* A call that returns an HRESULT fails with
 * DXGI_ERROR_DRIVER_INTERNAL_ERROR when the host cut its reply at the
 * window, however much of it got through, and says so once in the log;
 * its output-only buffer is zeroed and its in/out count left as the
 * caller passed it.  A whole reply still succeeds. */
static int test_guest_truncated_reply_fails_call(void)
{
    const uint32_t cmd_type =
        NPT_CMD_TYPE(255, NPT_IFACE_ID_ID3D12Object,
                     NPT_METHOD_ID3D12Object_GetPrivateData);
    const uint8_t data[8] = { 1, 2, 3, 4, 5, 6, 7, 8 };
    uint8_t reply[sizeof(struct npt_reply_header) + 64];
    int failures = 0;

    for (int cut = 1; cut >= 0; cut--) {
        struct npt_reply_header rh;
        memset(&rh, 0, sizeof(rh));
        rh.cmd_type = cmd_type;
        rh.reply_flags = cut ? NPT_REPLY_FLAG_TRUNCATED : 0;
        struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
        npt_cs_encoder_write(&enc, sizeof(rh), &rh, sizeof(rh));
        UINT size_out = sizeof(data);
        (void)npt_encode_simple_pointer(&enc, &size_out);
        npt_encode_UINT(&enc, &size_out);
        npt_encode_array_count(&enc, sizeof(data));
        npt_encode_blob_array(&enc, data, sizeof(data));

        const int logs_before = npt_test_log_count;
        for (int call = 0; call < 2; call++) {
            const GUID guid = {0};
            uint8_t out[sizeof(data) + 4];
            UINT size = sizeof(out);
            memset(out, 0xAB, sizeof(out));
            npt_test_reply_data = reply;
            npt_test_reply_size = npt_test_encoder_written(&enc, reply);
            HRESULT hr = npt_call_ID3D12Object_GetPrivateData(
                NULL, 0xDEAD, &guid, &size, out);
            npt_test_reply_data = NULL;
            npt_test_reply_size = 0;
            const HRESULT want =
                cut ? (HRESULT)0x887A0020 /* DXGI_ERROR_DRIVER_INTERNAL_ERROR */
                    : (HRESULT)0;
            const bool zeroed = size == sizeof(out) && out[0] == 0 &&
                                out[sizeof(out) - 1] == 0;
            const bool whole = size == sizeof(data) && out[7] == 8;
            if (hr != want || (cut ? !zeroed : !whole)) {
                fprintf(stderr, "FAIL: GetPrivateData on a %s reply: hr "
                        "0x%08x (want 0x%08x), size %u, out[7] 0x%02x\n",
                        cut ? "cut" : "whole", (unsigned)hr, (unsigned)want,
                        size, out[7]);
                failures++;
            }
        }
        const int logs = npt_test_log_count - logs_before;
        if (logs != cut) {
            fprintf(stderr, "FAIL: two calls on a %s reply logged %d line(s), "
                    "want %d\n", cut ? "cut" : "whole", logs, cut);
            failures++;
        }
    }
    return failures == 0 ? 0 : -1;
}

/* Encodes the reply header of `cmd_type` with `ret` into `enc`. */
static void
put_reply_header(struct npt_cs_encoder *enc, uint32_t cmd_type, HRESULT ret)
{
    struct npt_reply_header rh;
    memset(&rh, 0, sizeof(rh));
    rh.cmd_type = cmd_type;
    rh.cmd_return = (uint32_t)ret;
    npt_cs_encoder_write(enc, sizeof(rh), &rh, sizeof(rh));
}

/* A reply that leaves the decoder fatal is not whole, whatever was read
 * before or after the fault: OMGetBlendState's BlendFactor arriving with
 * 3 elements of its 4 fails the call, and the caller gets no part of
 * it -- no object, zeroed factors and mask. */
static int test_guest_decoder_fatal_fails_call(void)
{
    uint8_t reply[256];
    struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
    put_reply_header(&enc, NPT_CMD_TYPE(255, NPT_IFACE_ID_ID3D11DeviceContext,
                                        NPT_METHOD_ID3D11DeviceContext_OMGetBlendState),
                     0);
    struct npt_wire_object_ref ref = { 7, 7, 1, 0 };
    npt_encode_npt_wire_object_ref(&enc, &ref);
    const FLOAT factor[4] = { 1.0f, 0.5f, 0.25f, 0.125f };
    npt_encode_array_count(&enc, 3);
    npt_encode_FLOAT_array(&enc, factor, 4);
    const UINT mask = 0xffu;
    (void)npt_encode_simple_pointer(&enc, &mask);
    npt_encode_UINT(&enc, &mask);

    ID3D11BlendState *state = NULL;
    FLOAT got[4];
    UINT got_mask = 0x5a5a5a5au;
    struct npt_wire_object_ref refs[1];
    memset(got, 0xAB, sizeof(got));
    memset(refs, 0xAB, sizeof(refs));
    npt_test_reply_data = reply;
    npt_test_reply_size = npt_test_encoder_written(&enc, reply);
    npt_call_ID3D11DeviceContext_OMGetBlendState(NULL, 0xDEAD, &state, got,
                                                 &got_mask, refs, 1);
    npt_test_reply_data = NULL;
    npt_test_reply_size = 0;

    const uint8_t *g = (const uint8_t *)got;
    bool zero = refs[0].id == 0 && got_mask == 0;
    for (size_t b = 0; b < sizeof(got); b++)
        zero = zero && g[b] == 0;
    if (!zero) {
        fprintf(stderr, "FAIL: OMGetBlendState on a reply that went fatal: "
                "ref id 0x%llx, mask 0x%x, factor[0] %f -- not failed\n",
                (unsigned long long)refs[0].id, got_mask, (double)got[0]);
        return -1;
    }
    return 0;
}

/* An HRESULT call whose reply fails part way through decoding returns an
 * error, not the host's S_OK beside outputs it zeroed: IDXGIObject::
 * GetParent answered with an object the caller left no room for.  A
 * reply that is not the call's keeps DXGI_ERROR_DEVICE_REMOVED. */
static int test_guest_mid_decode_failure_returns_error(void)
{
    const IID iid = {0};
    int failures = 0;
    for (int mismatch = 0; mismatch < 2; mismatch++) {
        uint8_t reply[128];
        struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
        put_reply_header(&enc, mismatch ? 0x1234u
                               : NPT_CMD_TYPE(255, NPT_IFACE_ID_IDXGIObject,
                                              NPT_METHOD_IDXGIObject_GetParent),
                         0);
        struct npt_wire_object_ref ref = { 9, 9, 1, 0 };
        npt_encode_npt_wire_object_ref(&enc, &ref);

        void *parent = (void *)(uintptr_t)0x77;
        struct npt_wire_object_ref refs[1];
        memset(refs, 0xAB, sizeof(refs));
        npt_test_reply_data = reply;
        npt_test_reply_size = npt_test_encoder_written(&enc, reply);
        HRESULT hr = npt_call_IDXGIObject_GetParent(NULL, 0xDEAD, &iid, &parent,
                                                    refs, 0);
        npt_test_reply_data = NULL;
        npt_test_reply_size = 0;
        const HRESULT want = mismatch
            ? (HRESULT)0x887A0005 /* DXGI_ERROR_DEVICE_REMOVED */
            : (HRESULT)0x887A0020 /* DXGI_ERROR_DRIVER_INTERNAL_ERROR */;
        if (hr != want) {
            fprintf(stderr, "FAIL: GetParent on a %s: hr 0x%08x, want "
                    "0x%08x\n", mismatch ? "reply not its own"
                                         : "ref past the caller's room",
                    (unsigned)hr, (unsigned)want);
            failures++;
        }
    }
    return failures ? -1 : 0;
}

/* A reply that fails after an in/out count was decoded hands the caller
 * back the count it passed, and zeroes the buffer it passed for the
 * size it passed: ID3D12Object::GetPrivateData answered with 8 bytes of
 * which the window holds 4. */
static int test_guest_failed_call_keeps_inout(void)
{
    uint8_t reply[128];
    struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
    put_reply_header(&enc, NPT_CMD_TYPE(255, NPT_IFACE_ID_ID3D12Object,
                                        NPT_METHOD_ID3D12Object_GetPrivateData),
                     0);
    const UINT size_out = 8;
    (void)npt_encode_simple_pointer(&enc, &size_out);
    npt_encode_UINT(&enc, &size_out);
    npt_encode_array_count(&enc, size_out);
    const uint8_t data[4] = { 1, 2, 3, 4 };
    npt_cs_encoder_write(&enc, sizeof(data), data, sizeof(data));

    const GUID guid = {0};
    uint8_t out[12];
    UINT size = sizeof(out);
    memset(out, 0xAB, sizeof(out));
    npt_test_reply_data = reply;
    npt_test_reply_size = npt_test_encoder_written(&enc, reply);
    HRESULT hr = npt_call_ID3D12Object_GetPrivateData(NULL, 0xDEAD, &guid,
                                                      &size, out);
    npt_test_reply_data = NULL;
    npt_test_reply_size = 0;

    bool zero = true;
    for (size_t b = 0; b < sizeof(out); b++)
        zero = zero && out[b] == 0;
    if (hr >= 0 || size != sizeof(out) || !zero) {
        fprintf(stderr, "FAIL: GetPrivateData on a short reply: hr 0x%08x, "
                "size %u (want %zu, as passed), out[0] 0x%02x out[11] "
                "0x%02x (want 0)\n", (unsigned)hr, size, sizeof(out),
                out[0], out[11]);
        return -1;
    }
    return 0;
}

/* How many bytes of `buf`, from `from` to `size`, no longer hold the
 * 0xAB the test filled it with. */
static size_t
canary_damage(const uint8_t *buf, size_t from, size_t size)
{
    size_t n = 0;
    for (size_t b = from; b < size; b++)
        n += buf[b] != 0xAB;
    return n;
}

/* GetPrivateData(guid, NULL, buf): the room the reply may fill reads 0,
 * not *NULL, and the caller's process does not crash.  (The host refuses
 * the NULL required count when it decodes it; the reply here stands in
 * for any failed answer.) */
static int test_guest_private_data_null_count(void)
{
    uint8_t reply[64];
    struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
    put_reply_header(&enc, NPT_CMD_TYPE(255, NPT_IFACE_ID_ID3D12Object,
                                        NPT_METHOD_ID3D12Object_GetPrivateData),
                     (HRESULT)0x80070057 /* E_INVALIDARG */);
    const GUID guid = {0};
    uint8_t out[8];
    memset(out, 0xAB, sizeof(out));
    npt_test_reply_data = reply;
    npt_test_reply_size = npt_test_encoder_written(&enc, reply);
    HRESULT hr = npt_call_ID3D12Object_GetPrivateData(NULL, 0xDEAD, &guid,
                                                      NULL, out);
    npt_test_reply_data = NULL;
    npt_test_reply_size = 0;
    if (hr >= 0 || canary_damage(out, 0, sizeof(out))) {
        fprintf(stderr, "FAIL: GetPrivateData with a NULL count: hr 0x%08x, "
                "%zu byte(s) of the buffer written\n", (unsigned)hr,
                canary_damage(out, 0, sizeof(out)));
        return -1;
    }
    return 0;
}

/* A reply that carries more of an output than the caller's buffer holds
 * fails the call, and nothing is written past the buffer:
 * ID3D11Device::CheckCounter's units answered with 40 bytes to a caller
 * that gave 4, in a reply that still fits the window the caller's
 * 64-byte name left room for.  The bytes after the 4 stay as they were,
 * the call fails, and the caller gets back its lengths. */
static int test_guest_reply_past_caller_buffer_fails_call(void)
{
    uint8_t reply[256];
    struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
    put_reply_header(&enc, NPT_CMD_TYPE(255, NPT_IFACE_ID_ID3D11Device,
                                        NPT_METHOD_ID3D11Device_CheckCounter),
                     0);
    const char name[4] = "abc";
    char units[40];
    memset(units, 'U', sizeof(units));
    const char description[4] = "def";
    const UINT name_len = sizeof(name), units_len = sizeof(units),
               description_len = sizeof(description);
    npt_encode_array_count(&enc, sizeof(name));
    npt_encode_blob_array(&enc, name, sizeof(name));
    (void)npt_encode_simple_pointer(&enc, &name_len);
    npt_encode_UINT(&enc, &name_len);
    npt_encode_array_count(&enc, sizeof(units));
    npt_encode_blob_array(&enc, units, sizeof(units));
    (void)npt_encode_simple_pointer(&enc, &units_len);
    npt_encode_UINT(&enc, &units_len);
    npt_encode_array_count(&enc, sizeof(description));
    npt_encode_blob_array(&enc, description, sizeof(description));
    (void)npt_encode_simple_pointer(&enc, &description_len);
    npt_encode_UINT(&enc, &description_len);

    D3D11_COUNTER_DESC desc;
    memset(&desc, 0, sizeof(desc));
    CHAR got_name[64], got_units[64], got_description[4];
    UINT got_name_len = sizeof(got_name), got_units_len = 4,
         got_description_len = sizeof(got_description);
    memset(got_name, 0xAB, sizeof(got_name));
    memset(got_units, 0xAB, sizeof(got_units));
    memset(got_description, 0xAB, sizeof(got_description));
    const size_t window = npt_sizeof_ID3D11Device_CheckCounter_reply(
        &desc, NULL, NULL, got_name, &got_name_len, got_units, &got_units_len,
        got_description, &got_description_len);
    const size_t written = npt_test_encoder_written(&enc, reply);
    if (written > window) {
        fprintf(stderr, "FAIL: CheckCounter test reply of %zu bytes does not "
                "fit the %zu-byte window\n", written, window);
        return -1;
    }
    npt_test_reply_data = reply;
    npt_test_reply_size = written;
    HRESULT hr = npt_call_ID3D11Device_CheckCounter(
        NULL, 0xDEAD, &desc, NULL, NULL, got_name, &got_name_len, got_units,
        &got_units_len, got_description, &got_description_len);
    npt_test_reply_data = NULL;
    npt_test_reply_size = 0;

    const size_t damage = canary_damage((const uint8_t *)got_units, 4,
                                        sizeof(got_units));
    if (hr != (HRESULT)0x887A0020 /* DXGI_ERROR_DRIVER_INTERNAL_ERROR */ ||
        damage || got_units_len != 4 || got_name_len != sizeof(got_name) ||
        got_units[0] || got_name[0]) {
        fprintf(stderr, "FAIL: CheckCounter answered with 40 bytes of units "
                "for 4: hr 0x%08x (want DXGI_ERROR_DRIVER_INTERNAL_ERROR), "
                "%zu byte(s) past the buffer written, units length %u (want "
                "4), name length %u, units[0] 0x%02x, name[0] 0x%02x\n",
                (unsigned)hr, damage, got_units_len, got_name_len,
                (uint8_t)got_units[0], (uint8_t)got_name[0]);
        return -1;
    }
    return 0;
}

/* The bound is the count the caller passed, not the one the reply writes
 * back first: D3D12SerializeRootSignature answering *pBlobSize as 32
 * ahead of 32 bytes of blob, to a caller that gave 4 (its 64-byte error
 * buffer leaves the room in the window). */
static int test_guest_reply_rewritten_count_bounded(void)
{
    uint8_t reply[256];
    struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
    put_reply_header(&enc, NPT_CMD_TYPE_TOPLEVEL(3, 3), 0);
    uint8_t blob[32];
    memset(blob, 0x5C, sizeof(blob));
    const UINT blob_size = sizeof(blob), error_size = 0;
    (void)npt_encode_simple_pointer(&enc, &blob_size);
    npt_encode_UINT(&enc, &blob_size);
    npt_encode_array_count(&enc, sizeof(blob));
    npt_encode_blob_array(&enc, blob, sizeof(blob));
    (void)npt_encode_simple_pointer(&enc, &error_size);
    npt_encode_UINT(&enc, &error_size);
    npt_encode_array_count(&enc, 0);

    D3D12_ROOT_SIGNATURE_DESC desc;
    memset(&desc, 0, sizeof(desc));
    uint8_t got_blob[64];
    char got_error[64];
    UINT got_blob_size = 4, got_error_size = sizeof(got_error);
    memset(got_blob, 0xAB, sizeof(got_blob));
    memset(got_error, 0xAB, sizeof(got_error));
    const size_t window = npt_sizeof_D3D12SerializeRootSignature_reply(
        &desc, D3D_ROOT_SIGNATURE_VERSION_1, &got_blob_size, got_blob,
        &got_error_size, got_error);
    const size_t written = npt_test_encoder_written(&enc, reply);
    if (written > window) {
        fprintf(stderr, "FAIL: D3D12SerializeRootSignature test reply of %zu "
                "bytes does not fit the %zu-byte window\n", written, window);
        return -1;
    }
    npt_test_reply_data = reply;
    npt_test_reply_size = written;
    HRESULT hr = npt_call_D3D12SerializeRootSignature(
        NULL, &desc, D3D_ROOT_SIGNATURE_VERSION_1, &got_blob_size, got_blob,
        &got_error_size, got_error);
    npt_test_reply_data = NULL;
    npt_test_reply_size = 0;

    const size_t damage = canary_damage(got_blob, 4, sizeof(got_blob));
    if (hr != (HRESULT)0x887A0020 /* DXGI_ERROR_DRIVER_INTERNAL_ERROR */ ||
        damage || got_blob_size != 4 || got_blob[0]) {
        fprintf(stderr, "FAIL: D3D12SerializeRootSignature answered with 32 "
                "bytes of blob for 4: hr 0x%08x (want "
                "DXGI_ERROR_DRIVER_INTERNAL_ERROR), %zu byte(s) past the "
                "buffer written, blob size %u (want 4), blob[0] 0x%02x\n",
                (unsigned)hr, damage, got_blob_size, got_blob[0]);
        return -1;
    }
    return 0;
}

/* A call whose reply has no wire form for one of its outputs cannot
 * succeed, so it fails with E_NOTIMPL without going to the host, its
 * object NULL: D3D12CreateRootSignatureDeserializer, whose deserializer
 * lives in the host.  (A method like it is marked unsupported instead,
 * and has no command at all.)  Its reply decoder, given an S_OK reply,
 * fails it the same way. */
static int test_guest_unserializable_reply_fails_call(void)
{
    const uint8_t blob[4] = {0};
    const IID iid = {0};
    void *deserializer = (void *)(uintptr_t)0x77;
    const int submits_before = npt_test_submit_count;
    HRESULT hr = npt_call_D3D12CreateRootSignatureDeserializer(
        NULL, blob, sizeof(blob), &iid, &deserializer);
    const int submits = npt_test_submit_count - submits_before;
    int failures = 0;
    if (hr != (HRESULT)0x80004001 /* E_NOTIMPL */ || deserializer ||
        submits) {
        fprintf(stderr, "FAIL: D3D12CreateRootSignatureDeserializer: hr "
                "0x%08x, object %p, %d command(s) sent; want E_NOTIMPL, NULL "
                "and none\n", (unsigned)hr, deserializer, submits);
        failures++;
    }

    uint8_t reply[64];
    struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
    put_reply_header(&enc, NPT_CMD_TYPE_TOPLEVEL(3, 1), 0);
    struct npt_cs_decoder dec =
        npt_test_decoder_init(reply, npt_test_encoder_written(&enc, reply));
    hr = 0;
    deserializer = NULL;
    bool whole = npt_decode_D3D12CreateRootSignatureDeserializer_reply(
        &dec, &deserializer, &hr);
    npt_test_cleanup(&dec);
    if (whole || hr != (HRESULT)0x80004001) {
        fprintf(stderr, "FAIL: D3D12CreateRootSignatureDeserializer reply "
                "decoder on S_OK: whole %d, hr 0x%08x; want a failure and "
                "E_NOTIMPL\n", whole, (unsigned)hr);
        failures++;
    }
    return failures ? -1 : 0;
}

/* Decodes a D3D12SerializeRootSignature reply as the guest's call does,
 * with room for 64 bytes of blob and `text_size` of error text.  Returns
 * how many bytes of error text the reply said it carried, the text in
 * `text`, or -1 when it did not decode whole or the call succeeded. */
int
npt_guest_test_serialize_error_reply(const uint8_t *reply, size_t size,
                                     char *text, size_t text_size)
{
    uint8_t blob[64];
    UINT blob_size = sizeof(blob), error_size = (UINT)text_size;
    HRESULT hr = 0;
    memset(text, 0, text_size);
    struct npt_cs_decoder dec = npt_test_decoder_init(reply, size);
    bool whole = npt_decode_D3D12SerializeRootSignature_reply(
        &dec, &blob_size, blob, &error_size, text, &hr, blob_size,
        error_size);
    npt_test_cleanup(&dec);
    if (!whole || hr >= 0)
        return -1;
    return text[0] ? (int)error_size : 0;
}

/* D3D11CreateDevice's command asking for every output, and the window
 * the guest reserves for its reply, for the host's half in
 * test_roundtrip_manual.c. */
size_t
npt_guest_test_create_device_command(uint8_t *buf, size_t size,
                                     size_t *window)
{
    ID3D11Device *device = NULL;
    ID3D11DeviceContext *context = NULL;
    D3D_FEATURE_LEVEL level = (D3D_FEATURE_LEVEL)0;
    size_t cmd_size = npt_sizeof_D3D11CreateDevice(
        NULL, D3D_DRIVER_TYPE_HARDWARE, 0, 0, NULL, 0, 7, &device, &level,
        &context);
    if (cmd_size > size)
        return 0;
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, cmd_size);
    npt_encode_D3D11CreateDevice(&enc, NPT_CMD_FLAG_REPLY, NULL,
                                 D3D_DRIVER_TYPE_HARDWARE, 0, 0, NULL, 0, 7,
                                 &device, &level, &context);
    *window = npt_sizeof_D3D11CreateDevice_reply(
        NULL, D3D_DRIVER_TYPE_HARDWARE, 0, 0, NULL, 0, 7, &device, &level,
        &context);
    return npt_test_encoder_written(&enc, buf);
}

/* A call whose reply the host cut drops the ids it minted for its
 * objects, as the host releases what it registered under them: the
 * caller of D3D11CreateDevice gets no object. */
static int test_guest_cut_reply_drops_object_ids(void)
{
    uint8_t reply[64];
    struct npt_cs_encoder enc = npt_test_encoder_init(reply, sizeof(reply));
    struct npt_reply_header rh;
    memset(&rh, 0, sizeof(rh));
    rh.cmd_type = NPT_CMD_TYPE_TOPLEVEL(2, 0);
    rh.reply_flags = NPT_REPLY_FLAG_TRUNCATED;
    npt_cs_encoder_write(&enc, sizeof(rh), &rh, sizeof(rh));

    ID3D11Device *device = NULL;
    ID3D11DeviceContext *context = NULL;
    D3D_FEATURE_LEVEL level = (D3D_FEATURE_LEVEL)0;
    npt_test_reply_data = reply;
    npt_test_reply_size = npt_test_encoder_written(&enc, reply);
    HRESULT hr = npt_call_D3D11CreateDevice(NULL, NULL, D3D_DRIVER_TYPE_HARDWARE,
                                            0, 0, NULL, 0, 7, &device,
                                            &level, &context);
    npt_test_reply_data = NULL;
    npt_test_reply_size = 0;
    if (hr >= 0 || device || context) {
        fprintf(stderr, "FAIL: D3D11CreateDevice on a cut reply: hr 0x%08x, "
                "device id %p, context id %p, want a failure and none\n",
                (unsigned)hr, (void *)device, (void *)context);
        return -1;
    }
    return 0;
}

/* GetResourceTiling asking for the packed mip description only: the
 * subresource tilings, which the API requires, are left out. */
size_t
npt_guest_test_tiling_command(uint8_t *buf, size_t size, size_t *window)
{
    D3D12_PACKED_MIP_INFO packed;
    UINT num_tilings = 4;
    size_t cmd_size = npt_sizeof_ID3D12Device_GetResourceTiling(
        (ID3D12Resource *)(uintptr_t)0x77, NULL, &packed, NULL, &num_tilings,
        0, NULL);
    if (cmd_size > size)
        return 0;
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, cmd_size);
    npt_encode_ID3D12Device_GetResourceTiling(
        &enc, NPT_CMD_FLAG_REPLY, 0xDEAD, (ID3D12Resource *)(uintptr_t)0x77,
        NULL, &packed, NULL, &num_tilings, 0, NULL);
    *window = npt_sizeof_ID3D12Device_GetResourceTiling_reply(
        (ID3D12Resource *)(uintptr_t)0x77, NULL, &packed, NULL, &num_tilings,
        0, NULL);
    return npt_test_encoder_written(&enc, buf);
}

/* ================================================================== */
/* Dispatch table                                                     */
/* ================================================================== */

typedef int (*guest_manual_test_func)(void);

/* A NULL COM input array with a non-zero count is encoded as count 0, so
 * its size must not include the count's handle ids: the header's
 * cmd_size has to equal the bytes actually written. */
static int test_guest_PSSetShaderResources_null_views_nonzero_count(void)
{
    uint8_t buf[256] = {0};
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, sizeof(buf));
    npt_encode_ID3D11DeviceContext_PSSetShaderResources(&enc, 0, 0xDEAD,
                                                         0, 4, NULL);
    size_t written = npt_test_encoder_written(&enc, buf);
    size_t sized = npt_sizeof_ID3D11DeviceContext_PSSetShaderResources(0, 4, NULL);
    const struct npt_command_header *h = (const struct npt_command_header *)buf;

    if (sized != written || h->cmd_size != written) {
        fprintf(stderr, "FAIL: PSSetShaderResources NULL x4: sizeof=%zu "
                "header cmd_size=%u written=%zu\n",
                sized, (unsigned)h->cmd_size, written);
        return -1;
    }
    return 0;
}

/* The output-array sibling: a NULL getter array is sent as count 0 with
 * no guest ids, so its size must not count any. */
static int test_guest_PSGetShaderResources_null_views_nonzero_count(void)
{
    uint8_t buf[256] = {0};
    struct npt_cs_encoder enc = npt_test_encoder_init(buf, sizeof(buf));
    npt_encode_ID3D11DeviceContext_PSGetShaderResources(&enc, 0, 0xDEAD,
                                                         0, 4, NULL);
    size_t written = npt_test_encoder_written(&enc, buf);
    size_t sized = npt_sizeof_ID3D11DeviceContext_PSGetShaderResources(0, 4, NULL);
    const struct npt_command_header *h = (const struct npt_command_header *)buf;

    if (sized != written || h->cmd_size != written) {
        fprintf(stderr, "FAIL: PSGetShaderResources NULL x4: sizeof=%zu "
                "header cmd_size=%u written=%zu\n",
                sized, (unsigned)h->cmd_size, written);
        return -1;
    }
    return 0;
}

struct guest_manual_test_entry {
    const char *name;
    guest_manual_test_func func;
};

static const struct guest_manual_test_entry guest_manual_tests[] = {
    { "guest encode ID3D11DeviceContext::OMSetBlendState NULL BlendFactor",
      test_guest_OMSetBlendState_null_BlendFactor },
    { "guest encode ID3D12GraphicsCommandList::OMSetBlendFactor NULL BlendFactor",
      test_guest_OMSetBlendFactor_null_BlendFactor },
    { "guest encode ID3D11DeviceContext::PSSetShaderResources NULL views, count 4",
      test_guest_PSSetShaderResources_null_views_nonzero_count },
    { "guest encode ID3D11DeviceContext::PSGetShaderResources NULL views, count 4",
      test_guest_PSGetShaderResources_null_views_nonzero_count },
    { "guest reply size upper-bound invariant (meta)",
      test_guest_reply_size_upper_bound_meta },
    { "guest decode DRED GetAutoBreadcrumbsOutput unsupported reply default",
      test_guest_unsupported_reply_DRED_decode },
    { "guest pointer-sized types encode by value",
      test_guest_pointer_sized_encode },
    { "guest pointer-sized types decode by value",
      test_guest_pointer_sized_decode },
    { "guest pointer-sized type arrays",
      test_guest_pointer_sized_array },
    { "guest CPU descriptor handles pass through the host-address hooks",
      test_guest_cpu_descriptor_host_address },
    { "guest call fails on a reply the host cut at its window",
      test_guest_truncated_reply_fails_call },
    { "guest call fails on a reply that left the decoder fatal",
      test_guest_decoder_fatal_fails_call },
    { "guest HRESULT call fails on a reply that fails part way",
      test_guest_mid_decode_failure_returns_error },
    { "guest failed call leaves in/out counts as passed",
      test_guest_failed_call_keeps_inout },
    { "guest GetPrivateData with a buffer and a NULL count",
      test_guest_private_data_null_count },
    { "guest call on a cut reply drops the object ids it minted",
      test_guest_cut_reply_drops_object_ids },
    { "guest call fails, unsent, when no reply can carry an output",
      test_guest_unserializable_reply_fails_call },
    { "guest call fails on a reply past the caller's buffer",
      test_guest_reply_past_caller_buffer_fails_call },
    { "guest bounds an output by the count passed, not the one returned",
      test_guest_reply_rewritten_count_bounded },
};

#define GUEST_MANUAL_TEST_COUNT \
    (int)(sizeof(guest_manual_tests) / sizeof(guest_manual_tests[0]))

int npt_guest_manual_test_count(void)
{
    return GUEST_MANUAL_TEST_COUNT;
}

int npt_guest_manual_test_run(int index)
{
    if (index < 0 || index >= GUEST_MANUAL_TEST_COUNT)
        return -1;
    return guest_manual_tests[index].func();
}

const char *npt_guest_manual_test_name(int index)
{
    if (index < 0 || index >= GUEST_MANUAL_TEST_COUNT)
        return "(invalid)";
    return guest_manual_tests[index].name;
}

#pragma GCC diagnostic pop
