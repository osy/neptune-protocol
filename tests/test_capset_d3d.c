/*
 * Copyright 2026 Turing Software LLC
 * SPDX-License-Identifier: Apache-2.0
 *
 * The list of D3D capabilities a host publishes with its capset: walking
 * it, and stopping at an entry which says more than the list holds.
 */

#include <stdio.h>
#include <string.h>

#include "npt_cs.h"
#include "npt_protocol_host.h"
#include "npt_protocol_transport.h"

#if !defined(NPT_WA_FLAGS_PRESENT) || !defined(NPT_WA_STREAM_OUTPUT_GAPS)
#error "npt_protocol_transport.h defines the workaround bits for both ends"
#endif

/* A consumer's own copy of the workaround bits, as virglrenderer's
 * npt_library.h and Mesa's npt_workaround.h have them, must still compile
 * beside the transport header's until it is dropped: the same values,
 * token for token. */
#define NPT_WA_FLAGS_PRESENT                     (1u << 31) /* host wrote the word */
#define NPT_WA_WIDEN_SCALAR_VS_INPUT_MASK        (1u << 0)  /* scalar .x IA VS input -> .xy */
#define NPT_WA_TYPE_VS_INPUT_FROM_VERTEX_FORMAT  (1u << 1)  /* VS ISGN comp type from bound format */
#define NPT_WA_LINEARIZE_NOPERSPECTIVE_PS_INPUT  (1u << 2)  /* dcl_input_ps noperspective -> linear */
#define NPT_WA_FILL_PS_INPUT_COVERAGE_UNDER_TIR  (1u << 3)  /* PS vCoverage = the forced count's mask */
#define NPT_WA_OM_SAMPLE_MASK_WITHOUT_TARGETS    (1u << 4)  /* sample mask ignored with no target bound */
#define NPT_WA_STREAM_OUTPUT_GAPS                (1u << 5)  /* SO decl gaps refused; SO without a GS dropped */

static int g_fails;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); g_fails++; } } while (0)

static uint32_t
put(uint32_t *list, uint32_t off, uint16_t api, uint16_t feature,
    const void *data, uint32_t size)
{
   struct npt_capset_d3d_entry e = { api, feature, size };
   memcpy((uint8_t *)list + off, &e, sizeof(e));
   memcpy((uint8_t *)list + off + sizeof(e), data, size);
   return off + (uint32_t)sizeof(e) + ((size + 3u) & ~3u);
}

int
main(void)
{
   uint32_t list[32];
   memset(list, 0, sizeof(list));
   const uint32_t level = 0xb100, flags = 0xff7;
   const uint8_t odd[5] = { 1, 2, 3, 4, 5 };

   /* The workaround bits are one each, and the word's written-marker is
    * none of them. */
   const uint32_t wa[] = {
      NPT_WA_WIDEN_SCALAR_VS_INPUT_MASK, NPT_WA_TYPE_VS_INPUT_FROM_VERTEX_FORMAT,
      NPT_WA_LINEARIZE_NOPERSPECTIVE_PS_INPUT,
      NPT_WA_FILL_PS_INPUT_COVERAGE_UNDER_TIR,
      NPT_WA_OM_SAMPLE_MASK_WITHOUT_TARGETS, NPT_WA_STREAM_OUTPUT_GAPS,
   };
   uint32_t seen = 0;
   for (unsigned i = 0; i < sizeof(wa) / sizeof(wa[0]); i++) {
      CHECK(wa[i] && !(wa[i] & (wa[i] - 1)) && !(seen & wa[i]));
      seen |= wa[i];
   }
   CHECK(!(seen & NPT_WA_FLAGS_PRESENT));

   CHECK(sizeof(struct npt_capset_d3d_entry) == 8);
   CHECK(npt_capset_d3d_next(list, 0, NULL) == NULL);

   uint32_t n = 0;
   n = put(list, n, NPT_CAPSET_D3D_API_D3D11, NPT_CAPSET_D3D_FEATURE_LEVEL,
           &level, sizeof(level));
   n = put(list, n, NPT_CAPSET_D3D_API_D3D12, 7, odd, sizeof(odd));
   n = put(list, n, NPT_CAPSET_D3D_API_D3D11, NPT_CAPSET_D3D_WORKAROUND_FLAGS,
           &flags, sizeof(flags));
   CHECK(n == 12 + 16 + 12);

   const struct npt_capset_d3d_entry *e = npt_capset_d3d_next(list, n, NULL);
   CHECK(e && e->feature == NPT_CAPSET_D3D_FEATURE_LEVEL && e->size == 4 &&
         !memcmp(npt_capset_d3d_data(e), &level, 4));
   e = npt_capset_d3d_next(list, n, e);
   CHECK(e && e->api == NPT_CAPSET_D3D_API_D3D12 && e->size == 5 &&
         !memcmp(npt_capset_d3d_data(e), odd, 5));
   e = npt_capset_d3d_next(list, n, e);
   CHECK(e && e->feature == NPT_CAPSET_D3D_WORKAROUND_FLAGS &&
         !memcmp(npt_capset_d3d_data(e), &flags, 4));
   CHECK(npt_capset_d3d_next(list, n, e) == NULL);

   /* A list cut inside the last entry, or inside its header, ends before
    * it. */
   e = npt_capset_d3d_next(list, n - 1, NULL);
   e = npt_capset_d3d_next(list, n - 1, e);
   CHECK(e && npt_capset_d3d_next(list, n - 1, e) == NULL);
   CHECK(npt_capset_d3d_next(list, 7, NULL) == NULL);

   /* An entry which claims more than the list holds is not walked into. */
   struct npt_capset_d3d_entry big = { NPT_CAPSET_D3D_API_D3D11, 1, 0xfffffff0u };
   memcpy(list, &big, sizeof(big));
   CHECK(npt_capset_d3d_next(list, n, NULL) == NULL);

   printf("capset d3d list: %d failures\n", g_fails);
   return g_fails ? 1 : 0;
}
