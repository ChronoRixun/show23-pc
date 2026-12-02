// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 23 head-to-head (--show23-versus): the address rule for the one UDP socket the
// game's direct mode uses, as pure functions (no sockets, no globals) so that a self-test can
// check them (tests/test_show23_versus.cpp). show23_versus.cpp applies them to the real socket.
//
// Addresses and ports here are in host byte order.
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>

namespace Show23Versus {

// The game's direct mode binds this UDP port in both roles and sends to <peer>:3450
// (0xb08e30 called at 0xf658f2 host / 0xf65d76 joiner; reports/online/pvp-probe-prep.md).
inline constexpr uint16_t GamePort = 3450;
// Printed by --show23-capabilities; raise it when the option or the result file changes.
// 2: --show23-pvp (head-to-head from the game's own online menus) is available.
// 3: --show23-pvp takes relay fixtures: the game's datagrams go through the pairing service's relay
//    (relay protocol 3, show23_relay.cpp) and no address of the other copy is needed.
inline constexpr int Protocol = 3;

enum class Role : uint8_t { Host, Join };

struct Endpoint {
    uint32_t addr = 0;
    uint16_t port = 0;
    bool operator==(const Endpoint& other) const {
        return addr == other.addr && port == other.port;
    }
    bool operator!=(const Endpoint& other) const {
        return !(*this == other);
    }
};

// Through the pairing service's relay (--show23-pvp with a relay fixture, show23_relay.cpp) the
// game never learns the other copy's address: it talks to this made-up loopback address, which no
// socket binds, and the head-to-head socket's datagrams really go to this copy's own relay tunnel.
inline constexpr uint32_t VirtualPeer = 0x7f4d4d4d; // 127.77.77.77

struct Config {
    Role role = Role::Host;
    bool peer_given = false;  // host:<addr> or join:<addr>
    uint32_t peer_addr = 0;   // relay: the tunnel's address
    uint16_t peer_port = 0;   // 0: host learns it from the first valid request; relay: the tunnel's
    uint16_t local_port = GamePort;
    uint32_t virtual_peer = 0; // relay: what the game is told the peer is (VirtualPeer); 0: direct
};

// What a host has locked onto (a joiner is locked to its configured host from the start).
struct Lock {
    bool locked = false;
    Endpoint peer;
    uint32_t shown_addr = 0; // relay: the address the game knows the peer by; 0: the peer's own
};

inline bool IsLoopback(uint32_t addr) {
    return (addr >> 24) == 127;
}

// A single unicast IPv4 host: not 0/8, not multicast (224/4), not reserved (240/4, including
// the limited broadcast address).
inline bool IsUnicast(uint32_t addr) {
    const uint32_t top = addr >> 24;
    return top != 0 && top < 224;
}

// Strict dotted quad, four decimal parts 0..255 without signs, spaces or leading zeros.
inline bool ParseAddress(std::string_view text, uint32_t& out) {
    uint32_t value = 0;
    int parts = 0;
    size_t at = 0;
    while (parts < 4) {
        size_t end = at;
        while (end < text.size() && text[end] >= '0' && text[end] <= '9') {
            ++end;
        }
        const size_t digits = end - at;
        if (digits == 0 || digits > 3 || (digits > 1 && text[at] == '0')) {
            return false;
        }
        uint32_t part = 0;
        for (size_t i = at; i < end; ++i) {
            part = part * 10 + static_cast<uint32_t>(text[i] - '0');
        }
        if (part > 255) {
            return false;
        }
        value = (value << 8) | part;
        ++parts;
        if (parts < 4) {
            if (end >= text.size() || text[end] != '.') {
                return false;
            }
            at = end + 1;
        } else if (end != text.size()) {
            return false;
        }
    }
    out = value;
    return true;
}

// 1024..65535, decimal, no leading zeros.
inline bool ParsePort(std::string_view text, uint16_t& out) {
    if (text.empty() || text.size() > 5 || text[0] == '0') {
        return false;
    }
    uint32_t value = 0;
    for (const char c : text) {
        if (c < '0' || c > '9') {
            return false;
        }
        value = value * 10 + static_cast<uint32_t>(c - '0');
    }
    if (value < 1024 || value > 65535) {
        return false;
    }
    out = static_cast<uint16_t>(value);
    return true;
}

// "host", "host:<a.b.c.d>[:<port>]", "join:<a.b.c.d>[:<port>]". The local port is set apart
// (--show23-versus-port); call Finish once both are known.
inline bool ParseSpec(std::string_view spec, Config& out, std::string& error) {
    Config c;
    std::string_view rest;
    if (spec == "host") {
        c.role = Role::Host;
        out = c;
        return true;
    }
    if (spec.substr(0, 5) == "host:") {
        c.role = Role::Host;
        rest = spec.substr(5);
    } else if (spec.substr(0, 5) == "join:") {
        c.role = Role::Join;
        rest = spec.substr(5);
    } else if (spec == "join") {
        error = "join needs the host's address: --show23-versus join:<a.b.c.d>";
        return false;
    } else {
        error = "expected host, host:<a.b.c.d> or join:<a.b.c.d>";
        return false;
    }
    if (rest.empty()) {
        error = c.role == Role::Join ? "join needs the host's address: --show23-versus join:<a.b.c.d>"
                                     : "host: needs the peer's address (or use plain host)";
        return false;
    }
    const size_t colon = rest.find(':');
    const std::string_view address = rest.substr(0, colon);
    if (!ParseAddress(address, c.peer_addr)) {
        error = "the peer must be a numeric IPv4 address a.b.c.d (names are not resolved)";
        return false;
    }
    if (!IsUnicast(c.peer_addr)) {
        error = "the peer address must be a single unicast host (not 0.x, multicast or broadcast)";
        return false;
    }
    if (colon != std::string_view::npos && !ParsePort(rest.substr(colon + 1), c.peer_port)) {
        error = "the peer port must be a number from 1024 to 65535";
        return false;
    }
    c.peer_given = true;
    out = c;
    return true;
}

// A joiner without an explicit peer port sends to the host on its own port.
inline void Finish(Config& c, uint16_t local_port) {
    c.local_port = local_port;
    if (c.role == Role::Join && c.peer_port == 0) {
        c.peer_port = local_port;
    }
}

inline Lock InitialLock(const Config& c) {
    Lock l;
    // A joiner knows its host; with the relay both sides talk only to their own tunnel.
    if (c.role == Role::Join || c.virtual_peer != 0) {
        l.locked = true;
        l.peer = {c.peer_addr, c.peer_port};
        l.shown_addr = c.virtual_peer;
    }
    return l;
}

// The direct-mode transport's connection request as seen in every run: 13 bytes
// "01 00 01 <id> <id>" (INFERRED to be the request from its first byte and the exchange around
// it in the traffic logs; reports/online/pvp-desk/two-copy-run-1.md). Kept narrow on purpose.
inline bool IsConnectRequest(const uint8_t* data, size_t size) {
    return data != nullptr && size >= 5 && size <= 32 && data[0] == 0x01 && data[1] == 0x00 &&
           data[2] == 0x01;
}

// The answer to it, "02 00 01 <id>" (8 bytes in the logs): a connection was made.
inline bool IsConnectAccept(const uint8_t* data, size_t size) {
    return data != nullptr && size >= 3 && size <= 32 && data[0] == 0x02 && data[1] == 0x00;
}

enum class In { Accept, AcceptAndLock, Drop };

// A datagram arrived on the head-to-head socket from `from`.
inline In Inbound(const Config& c, const Lock& l, Endpoint from, const uint8_t* data,
                  size_t size) {
    if (l.locked) {
        return from == l.peer ? In::Accept : In::Drop;
    }
    if (c.role != Role::Host || from.port == 0 || !IsUnicast(from.addr)) {
        return In::Drop;
    }
    if (c.peer_given && from.addr != c.peer_addr) {
        return In::Drop;
    }
    if (c.peer_port != 0 && from.port != c.peer_port) {
        return In::Drop;
    }
    return IsConnectRequest(data, size) ? In::AcceptAndLock : In::Drop;
}

// The game sends to `guest_to` (the peer as the game knows it: the address it was given or
// was shown, port 3450). True with the real destination in `wire`; false: refused.
inline bool Outbound(const Lock& l, Endpoint guest_to, Endpoint& wire) {
    const bool known = guest_to.addr == l.peer.addr || (l.shown_addr != 0 && guest_to.addr == l.shown_addr);
    if (!l.locked || !known || (guest_to.port != GamePort && guest_to.port != l.peer.port)) {
        return false;
    }
    wire = l.peer;
    return true;
}

// What the game is told about the sender of an accepted datagram: the peer on the game's own
// port, so that its connection table matches whatever port the wire uses.
inline Endpoint GuestView(const Lock& l, Endpoint from) {
    return {l.shown_addr != 0 ? l.shown_addr : from.addr, GamePort};
}

enum class Bind {
    Instance, // the copy's own loopback address (127.0.0.1 or BB_SHOW23_BIND): the peer is on 127/8
    Route,    // the local address Windows would use to reach the peer (no other interface)
    Wildcard  // 0.0.0.0: a host that does not know its peer yet
};

inline Bind BindFor(const Config& c) {
    if (!c.peer_given) {
        return Bind::Wildcard;
    }
    return IsLoopback(c.peer_addr) ? Bind::Instance : Bind::Route;
}

inline std::string AddressText(uint32_t addr) {
    return std::to_string(addr >> 24) + "." + std::to_string((addr >> 16) & 0xff) + "." +
           std::to_string((addr >> 8) & 0xff) + "." + std::to_string(addr & 0xff);
}

inline std::string EndpointText(Endpoint e) {
    return AddressText(e.addr) + ":" + std::to_string(e.port);
}

} // namespace Show23Versus
