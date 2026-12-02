// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 23 head-to-head from the game's own menus (--show23-pvp): the fixture the local
// server publishes and the decisions the runtime takes on it, as pure functions (no sockets, no
// guest memory, no clock) so that a self-test can check them (tests/test_show23_versus.cpp).
// show23_pvp.cpp applies them to the running game.
//
// One fixture is one head-to-head match: Play Now -> Online Rated -> Play, the local server pairs
// the player through the pairing service and publishes {match_id, role, peer, port, expires_in}
// on GET /__pvp/fixture (loopback only). Its life in the runtime:
//
//   Idle --(a fresh fixture is fetched)--> Armed
//   Armed --(the game begins its JoinMatch module)--> Bypassed  (the game-control stream is not
//            opened; JoinMatch, Start and the settings exchanges report "done")
//   Bypassed --(the game sets up the ball game: slot 19, 0xf65550)--> Applied  (direct-mode role,
//            peer and the head-to-head socket rule are set, then the game's own code runs)
//   Applied --(the end reason turns non-zero, then a grace time)--> Idle  (mode 0, rule off)
//   Armed/Bypassed --(the server withdraws it, or it expires)--> Idle
//
// A fixture with control "stock" (option C2, reports/online/pvp-desk/c2-round1.md) keeps the
// game's own match modules: they run unmodified and the local server answers the game-control
// stream; only the online UDP leg is changed:
//   Armed --(JoinMatch begins; its stream is opened as usual)--> Stock
//   Stock --(the server's olGameSession arrives)--> Leg  (the leg binds the head-to-head port with
//            DTLS off; the host installs the incoming-connection listener and does not connect,
//            the joiner connects to the host; the head-to-head socket rule is armed)
//   Leg --(slot 19)--> Applied  (the ball game runs in the game's stock online mode over that leg;
//            nothing is written)
//   Stock --(the server withdraws it, or it expires)--> Idle
//
// Only a Bypassed or Leg fixture is applied at slot 19, so the idle attract demo (which also runs
// slot 19 but never a JoinMatch) can never consume one.
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>

#include "show23_relay_rule.h"
#include "show23_versus_rule.h"

namespace Show23Pvp {

using Show23Versus::Role;

// The longest match id accepted (the pairing service's game ids are 32 hex digits).
inline constexpr size_t MaxMatchId = 64;
// A fixture is kept at most this long without reaching slot 19.
inline constexpr double MaxLifetime = 900.0;
// After the end reason turns non-zero the game still shows its own end screens over the
// head-to-head connection; the direct mode is switched off this much later.
inline constexpr double EndGrace = 20.0;

// What the game's match modules do for a fixture: bypass (S3: no game-control stream, the
// modules report done, direct mode at slot 19) or stock (C2: the modules run unmodified).
enum class Control : uint8_t { Bypass, Stock };

struct Fixture {
    std::string match_id;
    Role role = Role::Host;
    Control control = Control::Bypass;
    uint32_t peer_addr = 0; // host byte order (direct fixture: the other copy)
    uint16_t port = Show23Versus::GamePort;
    double expires_in = 0;  // seconds from the fetch
    // Relay fixture (S5, c2-s5.md): the game's datagrams go through the pairing service's relay;
    // no address of the other copy is known here.
    bool relay = false;
    uint32_t relay_addr = 0; // host byte order
    uint16_t relay_port = 0;
    std::string credential;  // the relay credential (never logged)
};

inline bool MatchIdOk(std::string_view id) {
    if (id.empty() || id.size() > MaxMatchId) {
        return false;
    }
    for (const char c : id) {
        const bool ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
        if (!ok) {
            return false;
        }
    }
    return true;
}

// The fixture's fields as the server sent them (already taken out of the JSON). Only a
// loopback peer is accepted in this stage: the address travels in the pairing settings as a
// TEST-ONLY STOPGAP until the relay tunnel replaces it.
inline bool CheckFixture(std::string_view match_id, std::string_view role, std::string_view peer,
                         long long port, double expires_in, Fixture& out, std::string& why,
                         std::string_view control = "bypass") {
    Fixture f;
    if (control == "bypass") {
        f.control = Control::Bypass;
    } else if (control == "stock") {
        f.control = Control::Stock;
    } else {
        why = "control must be bypass or stock";
        return false;
    }
    if (!MatchIdOk(match_id)) {
        why = "match_id must be 1 to 64 hex digits";
        return false;
    }
    f.match_id = std::string{match_id};
    if (role == "host") {
        f.role = Role::Host;
    } else if (role == "join") {
        f.role = Role::Join;
    } else {
        why = "role must be host or join";
        return false;
    }
    if (!Show23Versus::ParseAddress(peer, f.peer_addr) || !Show23Versus::IsLoopback(f.peer_addr) ||
        !Show23Versus::IsUnicast(f.peer_addr)) {
        why = "peer must be a 127.x.y.z address in this stage";
        return false;
    }
    if (port < 1024 || port > 65535) {
        why = "port must be 1024 to 65535";
        return false;
    }
    f.port = static_cast<uint16_t>(port);
    if (!(expires_in > 0) || expires_in > MaxLifetime) {
        why = "expires_in must be above 0 and at most 900 seconds";
        return false;
    }
    f.expires_in = expires_in;
    out = f;
    return true;
}

// A relay on this PC (127.x.y.z) or elsewhere (S6: a LAN or public address). For a relay
// elsewhere the tunnel keeps the game's side on the copy's own loopback address and talks to the
// relay from a second socket bound to the local address that routes to it (show23_relay.cpp).
// Any single unicast IPv4 host except the made-up peer the game is shown.
inline bool RelayHostOk(uint32_t addr) {
    return Show23Versus::IsUnicast(addr) && addr != Show23Versus::VirtualPeer;
}

// The tunnel needs its own socket toward the relay when the relay is not on loopback.
inline bool RelayNeedsOwnLeg(uint32_t addr) {
    return !Show23Versus::IsLoopback(addr);
}

// A relay fixture (S5): {match_id, role, control, relay {host, port, credential}, expires_in}.
// The relay host is a dotted IPv4 literal (the local server resolves a name first); see
// RelayHostOk.
inline bool CheckRelayFixture(std::string_view match_id, std::string_view role,
                              std::string_view host, long long port, std::string_view credential,
                              double expires_in, Fixture& out, std::string& why,
                              std::string_view control = "bypass") {
    Fixture f;
    if (!CheckFixture(match_id, role, "127.0.0.1", Show23Versus::GamePort, expires_in, f, why,
                      control)) {
        return false;
    }
    f.peer_addr = 0;
    if (!Show23Versus::ParseAddress(host, f.relay_addr) || !RelayHostOk(f.relay_addr)) {
        why = "the relay must be a single unicast IPv4 address (not 0.x, multicast, broadcast or "
              "the virtual peer)";
        return false;
    }
    if (port < 1 || port > 65535) {
        why = "the relay port must be 1 to 65535";
        return false;
    }
    Show23Relay::Credential parsed;
    if (!Show23Relay::ParseCredential(credential, parsed, why)) {
        return false;
    }
    if ((parsed.role == 1) != (f.role == Role::Host)) {
        why = "the relay credential is for the other role";
        return false;
    }
    f.relay = true;
    f.relay_port = static_cast<uint16_t>(port);
    f.credential = std::string{credential};
    out = f;
    return true;
}

// The head-to-head socket's rule through the relay: locked to the copy's own tunnel
// (`instance_addr`:`tunnel_port`, host byte order), the peer shown to the game as VirtualPeer.
inline Show23Versus::Config RelayVersusConfig(const Fixture& f, uint32_t instance_addr,
                                              uint16_t tunnel_port) {
    Show23Versus::Config c;
    c.role = f.role;
    c.peer_given = true;
    c.peer_addr = instance_addr;
    c.peer_port = tunnel_port;
    c.virtual_peer = Show23Versus::VirtualPeer;
    Show23Versus::Finish(c, Show23Versus::GamePort);
    return c;
}

// The direct-mode address rule for this fixture (the same rule as --show23-versus
// host:<peer> / join:<peer>:<port>).
inline Show23Versus::Config VersusConfig(const Fixture& f) {
    Show23Versus::Config c;
    c.role = f.role;
    c.peer_given = true;
    c.peer_addr = f.peer_addr;
    c.peer_port = f.role == Role::Join ? f.port : 0;
    Show23Versus::Finish(c, Show23Versus::GamePort);
    return c;
}

// The game's net config (game manager +0x1b8): +0x90 the direct mode (1 host, 2 join).
inline uint32_t DirectMode(Role role) {
    return role == Role::Host ? 1u : 2u;
}

enum class Phase : uint8_t { Idle, Armed, Bypassed, Stock, Leg, Applied };

struct State {
    Phase phase = Phase::Idle;
    Fixture fixture;
    double deadline = 0;     // Armed/Bypassed: when the fixture expires (caller's clock)
    std::string last_done;   // the last match id that was applied, withdrawn or expired
    double ended_at = -1;    // Applied: when the end reason turned non-zero; -1 not yet
    bool direct = false;     // Applied: the direct mode was written at slot 19 (bypass)
    double gone_since = -1;  // Leg / stock Applied: since when neither the game-control stream
                             // nor the leg's connection exists; -1 while one does
};

enum class PollAction { None, Armed, Withdrawn, Expired };

// A poll of the server: `has` false when it publishes no fixture (or the answer was unusable).
// A fixture is armed once; the same match id is never armed again.
inline PollAction OnPoll(State& s, bool has, const Fixture& fetched, double now) {
    switch (s.phase) {
    case Phase::Applied:
    case Phase::Leg:
        return PollAction::None; // the match is on; the server's view does not change it
    case Phase::Armed:
    case Phase::Bypassed:
    case Phase::Stock:
        if (now >= s.deadline) {
            s.last_done = s.fixture.match_id;
            s.phase = Phase::Idle;
            return PollAction::Expired;
        }
        if (!has || fetched.match_id != s.fixture.match_id) {
            s.last_done = s.fixture.match_id;
            s.phase = Phase::Idle;
            return PollAction::Withdrawn;
        }
        return PollAction::None;
    case Phase::Idle:
        if (!has || fetched.match_id == s.last_done) {
            return PollAction::None;
        }
        s.fixture = fetched;
        s.deadline = now + fetched.expires_in;
        s.ended_at = -1;
        s.gone_since = -1;
        s.direct = false;
        s.phase = Phase::Armed;
        return PollAction::Armed;
    }
    return PollAction::None;
}

// The game begins a JoinMatch module (slot 2 of its class).
enum class JoinAction {
    Pass,   // not the fixture's match: the game's own code, untouched
    Bypass, // the game-control stream is not opened; the network modules report "done"
    Stock   // the game's own code; the fixture waits for the server's olGameSession
};
inline JoinAction OnJoinMatchBegin(State& s) {
    if (s.phase != Phase::Armed) {
        return JoinAction::Pass;
    }
    if (s.fixture.control == Control::Stock) {
        s.phase = Phase::Stock;
        return JoinAction::Stock;
    }
    s.phase = Phase::Bypassed;
    return JoinAction::Bypass;
}

// The game-control stream delivered olGameSession (0xb08080). True: this is the stock fixture's
// match; make the UDP leg the head-to-head one (fixture role). False: the game's own code.
inline bool OnGameSession(State& s) {
    if (s.phase != Phase::Stock) {
        return false;
    }
    s.phase = Phase::Leg;
    return true;
}

// A module update (JoinMatch, Start, UserSettings, AudioUnlockables, SyncUp) asks whether to
// report "done" instead of running its network wait.
inline bool ModuleDone(const State& s) {
    return s.phase == Phase::Bypassed;
}

// Slot 19 of the game class (0xf65550) is about to run.
enum class Slot19Action {
    Pass,   // untouched (attract demo, offline games, a fixture that never went through JoinMatch)
    Direct, // bypass fixture: write the direct mode, role and peer now, then the game's code
    Stock   // stock fixture with its leg up: the game's code only (its stock online ball game)
};
inline Slot19Action OnSlot19(State& s) {
    if (s.phase != Phase::Bypassed && s.phase != Phase::Leg) {
        return Slot19Action::Pass;
    }
    s.direct = s.phase == Phase::Bypassed;
    s.phase = Phase::Applied;
    s.ended_at = -1;
    return s.direct ? Slot19Action::Direct : Slot19Action::Stock;
}

// Once a second while Applied, with the game's end-reason word (cleared to 0 when the fixture
// was applied). True: switch the direct mode off now (the match ended EndGrace seconds ago).
// Only for a bypassed (direct-mode) match: a stock match's leg stays up after the end reason is set
// (the FINAL screens, the post-game) until the game closes its game-control stream, so it ends by
// OnLegCheck instead (c2-round2.md, run 3: the stream closed about 2 minutes after FINISHED).
inline bool OnEndCheck(State& s, uint32_t end_code, double now) {
    if (s.phase != Phase::Applied || !s.direct) {
        return false;
    }
    if (end_code == 0) {
        return false;
    }
    if (s.ended_at < 0) {
        s.ended_at = now;
        return false;
    }
    if (now - s.ended_at < EndGrace) {
        return false;
    }
    s.last_done = s.fixture.match_id;
    s.phase = Phase::Idle;
    return true;
}

// A stock match (Leg, or Applied without the direct mode) is over for the runtime once the game
// has neither its game-control stream nor the leg's connection any more (the game tears both down
// at the end of a match, on a quit, a disconnect or an error dialog) for this long.
inline constexpr double LegGoneGrace = 10.0;

// Once a second for a stock match: whether the stream or the connection exists. True: the match is
// over; take the head-to-head leg down (socket rule off, listener out) and go idle.
inline bool OnLegCheck(State& s, bool link_up, double now) {
    const bool stock = s.phase == Phase::Leg || (s.phase == Phase::Applied && !s.direct);
    if (!stock) {
        return false;
    }
    if (link_up) {
        s.gone_since = -1;
        return false;
    }
    if (s.gone_since < 0) {
        s.gone_since = now;
        return false;
    }
    if (now - s.gone_since < LegGoneGrace) {
        return false;
    }
    s.last_done = s.fixture.match_id;
    s.phase = Phase::Idle;
    s.gone_since = -1;
    return true;
}

inline const char* RoleText(Role role) {
    return role == Role::Host ? "host" : "join";
}

inline const char* ControlText(Control control) {
    return control == Control::Stock ? "stock" : "bypass";
}

} // namespace Show23Pvp
