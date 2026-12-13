/*
 * Copyright 2026 Turing Software LLC
 * SPDX-License-Identifier: Apache-2.0
 *
 * Test stub implementation of the Neptune command stream interface.
 *
 * This file provides the types and functions that the generated protocol
 * headers expect from the consuming project's "npt_cs.h".  For compile
 * testing only -- all functions are stubs.
 */

#ifndef NPT_CS_H
#define NPT_CS_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <inttypes.h>
#include <wchar.h>

/* ------------------------------------------------------------------ */
/* Compiler helpers                                                    */
/* ------------------------------------------------------------------ */

#ifndef unlikely
# if defined(__GNUC__) || defined(__clang__)
#  define unlikely(x) __builtin_expect(!!(x), 0)
# else
#  define unlikely(x) (x)
# endif
#endif
#ifndef likely
# if defined(__GNUC__) || defined(__clang__)
#  define likely(x) __builtin_expect(!!(x), 1)
# else
#  define likely(x) (x)
# endif
#endif

/* ------------------------------------------------------------------ */
/* D3D/Windows type compatibility                                      */
/* ------------------------------------------------------------------ */

/*
 * On non-Windows, type definitions (HRESULT, GUID, RECT, POINT, enums,
 * structs, etc.) are provided by the generated npt_protocol_directx_types.h
 * header, which must be included before any protocol headers.
 *
 * On Windows, the real SDK types are used instead.
 */
#ifdef _WIN32
#include <windows.h>
#include <guiddef.h>
#endif

/* HRESULT values */
#define NPT_S_OK          ((HRESULT)0)
#define NPT_S_FALSE       ((HRESULT)1)
#define NPT_E_NOTIMPL     ((HRESULT)0x80004001)
#define NPT_E_NOINTERFACE ((HRESULT)0x80004002)
#define NPT_E_FAIL        ((HRESULT)0x80004005)
#define NPT_E_INVALIDARG  ((HRESULT)0x80070057)
#define NPT_E_OUTOFMEMORY ((HRESULT)0x8007000E)

#define NPT_SUCCEEDED(hr) ((HRESULT)(hr) >= 0)
#define NPT_FAILED(hr)    ((HRESULT)(hr) < 0)

/* ------------------------------------------------------------------ */
/* Object/handle types                                                 */
/* ------------------------------------------------------------------ */

typedef uint64_t npt_object_id;
typedef int npt_object_type;
#define NPT_OBJECT_TYPE_UNKNOWN ((npt_object_type)0)

/* ------------------------------------------------------------------ */
/* COM vtable access                                                   */
/* ------------------------------------------------------------------ */

static inline void **
npt_com_vtable(void *obj)
{
   return *(void ***)obj;
}

#define NPT_IUNKNOWN_VTBL_QUERY_INTERFACE 0
#define NPT_IUNKNOWN_VTBL_ADDREF          1
#define NPT_IUNKNOWN_VTBL_RELEASE         2

#define NPT_COM_VTBL_FUNC(type, vtable, idx)   \
   (((union { void *p; type f; }){ .p = (vtable)[(idx)] }).f)

/* ------------------------------------------------------------------ */
/* Logging                                                             */
/* ------------------------------------------------------------------ */

/* Host addresses travel through these hooks; a test that sets the
 * offset sees the guest codec apply them. */
extern uint64_t npt_test_host_address_offset;
static inline uint64_t
npt_guest_host_address_to_wire(uint64_t guest)
{
   return guest ? guest + npt_test_host_address_offset : 0;
}
static inline uint64_t
npt_guest_host_address_from_wire(uint64_t wire)
{
   return wire ? wire - npt_test_host_address_offset : 0;
}

/* Counted, not printed: tests assert that an error path logs. */
extern int npt_test_log_count;
#define npt_log(...) ((void)npt_test_log_count++)

/* ------------------------------------------------------------------ */
/* Encoder                                                             */
/* ------------------------------------------------------------------ */

struct npt_cs_encoder {
   uint8_t *cur;
   const uint8_t *end;
   /* Like the host's: a write that does not fit cuts the stream there,
    * and nothing after it is written. */
   bool truncated;
};

static inline void
npt_cs_encoder_write(struct npt_cs_encoder *enc,
                     size_t size,
                     const void *val,
                     size_t val_size)
{
   assert(val_size <= size);
   if (unlikely(enc->truncated))
      return;
   if (unlikely(size > (size_t)(enc->end - enc->cur))) {
      enc->truncated = true;
      return;
   }
   if (enc->cur != val)
      memcpy(enc->cur, val, val_size);
   enc->cur += size;
}

static inline void
npt_cs_encoder_set_fatal(const struct npt_cs_encoder *enc)
{
   (void)enc;
}

static inline bool
npt_cs_encoder_acquire(struct npt_cs_encoder *enc)
{
   (void)enc;
   return true;
}

static inline void
npt_cs_encoder_release(struct npt_cs_encoder *enc)
{
   (void)enc;
}

static inline bool
npt_cs_encoder_get_truncated(const struct npt_cs_encoder *enc)
{
   return enc->truncated;
}

/* ------------------------------------------------------------------ */
/* Decoder                                                             */
/* ------------------------------------------------------------------ */

struct npt_cs_temp_alloc {
   struct npt_cs_temp_alloc *next;
   /* data follows */
};

struct npt_cs_decoder {
   const uint8_t *cur;
   const uint8_t *end;
   struct npt_cs_temp_alloc *temp_head;
   bool fatal;
};

static inline void
npt_cs_decoder_read(struct npt_cs_decoder *dec,
                    size_t size,
                    void *val,
                    size_t val_size)
{
   assert(val_size <= size);
   if (unlikely(size > (size_t)(dec->end - dec->cur))) {
      /* As the host's and the guest's: a read past the end of the stream
       * is a malformed one. */
      dec->fatal = true;
      memset(val, 0, val_size);
      return;
   }
   if (dec->cur != val)
      memcpy(val, dec->cur, val_size);
   dec->cur += size;
}

static inline void
npt_cs_decoder_peek(const struct npt_cs_decoder *dec,
                    size_t size,
                    void *val,
                    size_t val_size)
{
   assert(val_size <= size);
   if (unlikely(size > (size_t)(dec->end - dec->cur))) {
      memset(val, 0, val_size);
      return;
   }
   if (dec->cur != val)
      memcpy(val, dec->cur, val_size);
}

static inline void
npt_cs_decoder_set_fatal(const struct npt_cs_decoder *dec)
{
   ((struct npt_cs_decoder *)dec)->fatal = true;
}

static inline bool
npt_cs_decoder_get_fatal(const struct npt_cs_decoder *dec)
{
   return dec->fatal;
}

static inline bool
npt_cs_decoder_take_handle_miss(struct npt_cs_decoder *dec)
{
   (void)dec;
   return false;
}

static inline void
npt_cs_decoder_note_handle_miss(struct npt_cs_decoder *dec)
{
   (void)dec;
}

static inline void *
npt_cs_decoder_alloc_temp(struct npt_cs_decoder *dec, size_t size)
{
   struct npt_cs_temp_alloc *node = (struct npt_cs_temp_alloc *)
       malloc(sizeof(struct npt_cs_temp_alloc) + size);
   if (!node) return NULL;
   node->next = dec->temp_head;
   dec->temp_head = node;
   void *ptr = (void *)(node + 1);
   /* The consumer's pool hands back memory the previous command left
    * behind, not zeros; poison it so a decoder that relies on zeroing
    * fails here too. */
   memset(ptr, 0xA5, size);
   return ptr;
}

static inline void *
npt_cs_decoder_alloc_temp_array(struct npt_cs_decoder *dec,
                                size_t element_size,
                                size_t count)
{
   if (count && element_size > SIZE_MAX / count)
      return NULL;
   return npt_cs_decoder_alloc_temp(dec, element_size * count);
}

static inline void
npt_cs_decoder_reset_temp_pool(struct npt_cs_decoder *dec)
{
   struct npt_cs_temp_alloc *node = dec->temp_head;
   while (node) {
      struct npt_cs_temp_alloc *next = node->next;
      free(node);
      node = next;
   }
   dec->temp_head = NULL;
}

/* ------------------------------------------------------------------ */
/* Ring submission (guest-side)                                        */
/* ------------------------------------------------------------------ */

struct npt_ring;
struct npt_ring_submit_command {
   void *cmd_data;
   size_t cmd_size;
   size_t reply_size;
   struct npt_cs_encoder enc;
   struct npt_cs_decoder dec;
   bool staged;
};

static inline struct npt_cs_encoder *
npt_ring_submit_command_init(struct npt_ring *ring,
                             struct npt_ring_submit_command *submit,
                             void *cmd_data, size_t cmd_size,
                             size_t reply_size)
{
   (void)ring;
   submit->cmd_data = cmd_data;
   submit->cmd_size = cmd_size;
   submit->reply_size = reply_size;
   submit->enc.cur = (uint8_t *)cmd_data;
   submit->enc.end = (uint8_t *)cmd_data + cmd_size;
   submit->enc.truncated = false;
   submit->staged = false;
   return &submit->enc;
}

/* Counted: tests assert that a call does or does not go to the host. */
extern int npt_test_submit_count;

static inline void
npt_ring_submit_command(struct npt_ring *ring,
                        struct npt_ring_submit_command *submit)
{
   (void)ring; (void)submit;
   npt_test_submit_count++;
}

/* The reply a synchronous call gets: what a test sets here, cut at the
 * window the call reserved, else nothing. */
extern const uint8_t *npt_test_reply_data;
extern size_t npt_test_reply_size;

static inline struct npt_cs_decoder *
npt_ring_get_command_reply(struct npt_ring *ring,
                           struct npt_ring_submit_command *submit)
{
   (void)ring;
   if (!submit->reply_size)
      return NULL;
   size_t size = npt_test_reply_size < submit->reply_size
                    ? npt_test_reply_size : submit->reply_size;
   submit->dec.cur = npt_test_reply_data;
   submit->dec.end = npt_test_reply_data ? npt_test_reply_data + size : NULL;
   submit->dec.temp_head = NULL;
   submit->dec.fatal = false;
   return &submit->dec;
}

static inline void
npt_ring_free_command_reply(struct npt_ring *ring,
                            struct npt_ring_submit_command *submit)
{
   (void)ring; (void)submit;
}

/* ------------------------------------------------------------------ */
/* Object/handle management                                            */
/* ------------------------------------------------------------------ */

struct npt_dispatch_context;

static inline void *
npt_cs_handle_lookup(struct npt_dispatch_context *ctx,
                     npt_object_id id,
                     npt_object_type type)
{
   (void)ctx; (void)id; (void)type;
   return NULL;
}

static inline void *
npt_cs_handle_lookup_wait(struct npt_dispatch_context *ctx,
                          npt_object_id id,
                          npt_object_type type)
{
   return npt_cs_handle_lookup(ctx, id, type);
}

static inline void
npt_cs_handle_note_miss(struct npt_dispatch_context *ctx)
{
   (void)ctx;
}

/* The roundtrip tests send arbitrary handle values; every one passes. */
static inline bool
npt_cs_cpu_descriptors_valid(struct npt_dispatch_context *ctx, uint64_t ptr,
                             uint32_t heap_type, uint64_t count)
{
   (void)ctx, (void)ptr, (void)heap_type, (void)count;
   return true;
}

static inline void
npt_cs_cpu_descriptor_refused(struct npt_dispatch_context *ctx,
                              const char *call, bool owes_reply)
{
   (void)ctx, (void)call, (void)owes_reply;
}

static inline void
npt_cs_handle_register_guest_id(struct npt_dispatch_context *ctx,
                                npt_object_id guest_id,
                                void *obj,
                                npt_object_type type)
{
   (void)ctx; (void)guest_id; (void)obj; (void)type;
}

static inline void
npt_cs_handle_register_failed_guest_id(struct npt_dispatch_context *ctx,
                                       uint64_t guest_id)
{
   (void)ctx; (void)guest_id;
}

/* Defined in test_roundtrip_manual.c: records each id it is given. */
void
npt_cs_handle_release_guest_id(struct npt_dispatch_context *ctx,
                               npt_object_id id);

/* Defined in test_roundtrip_manual.c, after npt_protocol_defs.h has
 * declared struct npt_wire_object_ref: answers every slot as a fresh
 * registration (ref = {guest_id, guest_id, type}, zero for NULL). */
struct npt_wire_object_ref;
void
npt_cs_handle_register_canonical_guest_id(struct npt_dispatch_context *ctx,
                                          npt_object_id guest_id,
                                          void *obj,
                                          npt_object_type type,
                                          struct npt_wire_object_ref *ref);

/* Test harness stub for the guest-side id allocator (the generated
 * encoders call it).  Monotonic counter is fine for test purposes; no
 * coordination with a real runtime. */
static inline uint64_t
npt_com_allocate_next_id(void)
{
   static uint64_t next = 1;
   return next++;
}

static inline void *
npt_win32_handle_replace(struct npt_dispatch_context *ctx,
                         npt_object_id id)
{
   (void)ctx; (void)id;
   return NULL;
}

/* Event HANDLEs (handle="event" in the overlay) use a distinct replace hook
 * that maps an unregistered id to NULL rather than the identity fallback. */
static inline void *
npt_event_handle_replace(struct npt_dispatch_context *ctx,
                         npt_object_id id)
{
   (void)ctx; (void)id;
   return NULL;
}

static inline npt_object_id
npt_object_get_id(const void *handle)
{
   return (npt_object_id)(uintptr_t)handle;
}

static inline void *
npt_object_from_id(npt_object_id id)
{
   return (void *)(uintptr_t)id;
}

static inline npt_object_id
npt_win32_handle_get_id(const void *handle)
{
   return (npt_object_id)(uintptr_t)handle;
}

static inline void *
npt_win32_handle_from_id(npt_object_id id)
{
   return (void *)(uintptr_t)id;
}

#endif /* NPT_CS_H */
