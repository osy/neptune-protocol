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
