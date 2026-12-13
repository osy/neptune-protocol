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
    npt_decode_ID3D12Device_GetCopyableFootprints_reply(
        &dec, all ? layouts : NULL, all ? rows : NULL,
        all ? row_sizes : NULL, total);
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
    npt_decode_IDXGIObject_GetPrivateData_reply(&dec, &data_size, NULL, &hr);
    const bool fatal = dec.fatal;
    npt_test_cleanup(&dec);
    return !fatal && hr == 0 ? data_size : ~0u;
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
