/*
 * Copyright 2026 Turing Software LLC
 * SPDX-License-Identifier: Apache-2.0
 *
 * The event commands of the transport are cast directly on both ends, so
 * their layout is the wire: a D3D11 fence signal is the command header and
 * one value, with no padding the compiler chooses, under a method id of its
 * own.
 */

#include <stddef.h>
#include <stdio.h>

#include "npt_protocol_host.h"
#include "npt_protocol_transport.h"

_Static_assert(sizeof(struct npt_command_header) == 24, "command header");

_Static_assert(offsetof(struct npt_cmd_fence11_signal, value) == 24,
               "fence11_signal: the value follows the header");
_Static_assert(sizeof(struct npt_cmd_fence11_signal) == 32,
               "fence11_signal: no implicit padding");
_Static_assert(sizeof(struct npt_cmd_fence11_signal_reply) ==
                  sizeof(struct npt_reply_header),
               "fence11_signal: the reply is a header");

_Static_assert(NPT_TRANSPORT_EVENT_FENCE11_SIGNAL == 4u &&
                  NPT_TRANSPORT_EVENT_FENCE11_SIGNAL !=
                     NPT_TRANSPORT_EVENT_GATE_WAIT,
               "fence11_signal: a method of its own");

int
main(void)
{
   printf("transport event layout: fence11_signal %zu bytes\n",
          sizeof(struct npt_cmd_fence11_signal));
   return 0;
}
