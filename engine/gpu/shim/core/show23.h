// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 23 (CUSA35521, version 01.00) local service. Everything here is inert unless
// the loader was started with --show23-local-ca and the title and main executable verified;
// other titles (Show 24 included) keep their behaviour.
#pragma once

#include <string_view>
#include "common/types.h"

namespace Show23 {
inline constexpr const char* LocalOnlineId = "ScoutLocal";
inline constexpr u64 LocalAccountId = 0x0123456789abcdefULL;
inline constexpr const char* LocalAuthCode = "ScoutLocalAuthCode0001";
inline constexpr s32 LocalIssuerId = 256;
inline constexpr u16 LocalGamePort = 10000;
inline constexpr u16 LocalWebPort = 10080;

// --show23-local-ca was given (set before any library registers).
bool LocalRequested();
// The title and executable passed verification and the local CA is installed in the image.
bool LocalActive();
// NP account for this process. BB_LOCAL_ACCOUNT_ID accepts a positive decimal account ID below
// 2^63. Legacy launcher friend IDs resolve to their positive 31-bit value. Without a valid
// override, keep LocalAccountId.
u64 AccountId();
// Loopback names for the game's service hosts; false for anything else.
bool ResolveLoopback(std::string_view host, u32& address_nbo);
// Head-to-head test, two copies on one PC: this copy's own loopback address in network byte
// order. 127.0.0.1 unless BB_SHOW23_BIND names another 127.x.y.z address. The game's direct
// mode binds the same UDP port in host and joiner, so each copy needs its own address.
u32 InstanceAddress();
// The same address as text ("127.0.0.1").
const char* InstanceAddressText();

// Head-to-head (--show23-versus, bbnet/show23_versus.cpp). Everything below is inert unless the
// option was given; addresses and ports are in network byte order.
bool VersusActive();
// A datagram bind of the guest to (addr, port). 0: not the head-to-head socket, the local-mode
// rules apply; 1: it is, bind (native_addr, native_port) instead; -1: refuse the bind.
int VersusBind(u32 guest_addr, u16 guest_port, u32& native_addr, u16& native_port);
// A datagram arrived on the head-to-head socket. True: give it to the game, with (addr, port)
// changed to what the game should see; false: dropped and counted.
bool VersusInbound(u32& addr, u16& port, const void* data, int size);
// The game sends a datagram on the head-to-head socket to (addr, port). True: send it to
// (wire_addr, wire_port); false: refused and counted.
bool VersusOutbound(u32 addr, u16 port, const void* data, int size, u32& wire_addr,
                    u16& wire_port);
// A datagram that VersusOutbound allowed has left (or was queued by the delay switch).
void VersusSent();
// A refused operation on the head-to-head socket (connect, send without an address).
void VersusRefused(const char* what);
// Join: the host's address literal, exactly as given, resolves to itself. Nothing else.
bool VersusResolvePeer(std::string_view host, u32& address);
} // namespace Show23
