/*
 * Copyright 2026 Turing Software LLC
 * SPDX-License-Identifier: Apache-2.0
 *
 * Test stand-in for the consumer's COM object model (Mesa's npt_com.h):
 * just enough for a generated client family (npt_protocol_client_*.c) to
 * build and link in the tests, so they can call its default thunks.  The
 * wrappers it makes are never used as COM objects: a thunk that goes to
 * the host gets the tests' ring (npt_cs.h), with no reply set.
 */

#ifndef NPT_TEST_COM_H
#define NPT_TEST_COM_H

#include <stdint.h>
#include <stdlib.h>

#include "npt_cs.h"

struct npt_device;
struct npt_ring;

struct npt_com_base {
   const void **lpVtbl;
   const struct npt_com_family *family;
   uint32_t tier;
};

static inline void *
npt_alloc(size_t size)
{
   return calloc(1, size);
}

static inline void
npt_com_base_init(struct npt_com_base *com, const void **vtbl,
                  struct npt_device *dev, uint64_t host_id)
{
   (void)dev; (void)host_id;
   com->lpVtbl = vtbl;
}

static inline npt_object_id
npt_com_self_id(void *self)
{
   (void)self;
   return 0xDEAD;
}

static inline struct npt_ring *
npt_com_self_ring(void *self)
{
   (void)self;
   return NULL;
}

static inline ULONG
npt_com_default_addref(void *self)
{
   (void)self;
   return 1;
}

static inline ULONG
npt_com_default_release(void *self)
{
   (void)self;
   return 0;
}

static inline HRESULT
npt_com_query_interface_family(void *self, const GUID *riid, void **out)
{
   (void)self; (void)riid;
   if (out)
      *out = NULL;
   return (HRESULT)0x80004002 /* E_NOINTERFACE */;
}

#endif /* NPT_TEST_COM_H */
