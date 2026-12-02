// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 23 (CUSA35521 1.00) head-to-head from the game's own menus: --show23-pvp.
//
// Only together with --show23-local-ca and the verified 1.00 executable. The player presses Play
// in Play Now -> Online Rated; the copy's local server pairs it through the pairing service and,
// before it tells the game "Opponent Found!", publishes the match as a fixture on its loopback web
// port (GET /__pvp/fixture). This file:
//   - polls that fixture (every 250 ms) and arms it (show23_pvp_rule.h has the decisions);
//   - while a fixture is armed, keeps the game's online match modules off the network: JoinMatch
//     begins without opening its game-control stream, and JoinMatch, Start, UserSettings,
//     AudioUnlockables and SyncUp report "done" instead of waiting for the opponent's messages
//     (vtable entries of those classes, each checked against the 1.00 value);
//   - on the online pregame lineup screen (ol_RankedPlayNowLineup), when the player accepts the
//     lineup, accepts the opponent's side too (its accept first, as if its "ready" had come in,
//     then the player's own): the opponent's "ready" would come over the game connection, which
//     the direct mode only opens at the ball game (TEST SHORTCUT: lineup
//     changes are not exchanged; both copies use the opponent team's default lineup);
//   - when the game sets up the ball game (slot 19 of the game class, 0xf65550) for that match,
//     writes the direct mode (1 host / 2 join), the host's address for a joiner and the connected
//     flag into the game's net config, clears the end-reason word and opens the head-to-head
//     socket rule of show23_versus.cpp for the fixture's peer; the game's own direct mode then
//     connects, announces sides and plays (the four fixes of show23_local.cpp are in);
//   - when the match has ended, switches the direct mode and the socket rule off again.
// A fixture with "control": "stock" (option C2, reports/online/pvp-desk/c2-round1.md) keeps the
// game's own match modules instead: JoinMatch opens its game-control stream to the copy's local
// server as usual, and JoinMatch, Start and the settings exchanges run unmodified. The one change
// is the online UDP leg the server's olGameSession opens (the GameSession arm of 0xb08080 is
// rebuilt as a call to GameSessionArm below): it binds the head-to-head port with DTLS off; the
// host installs the incoming-connection listener (as the direct host does) and does not connect,
// the joiner connects to the host; so the game's own "connected" callback fires and JoinMatch is
// done by itself once the server's two player announcements are in. Slot 19 is then left alone.
// Without an armed fixture every entry passes straight through to the game's own code, so offline
// games, the attract demo and the other online modes behave as without the option.

#include "core/show23.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <utility>

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#endif

#include <nlohmann/json.hpp>

#include "show23_pvp_rule.h"

namespace Show23 {
void VersusFixtureArm(const Show23Versus::Config& config);
void VersusFixtureDisarm();
bool RelayTunnelStart(const std::string& match, const std::string& credential, u32 relay_addr,
                      u16 relay_port, bool host, u16 game_port, u16& tunnel_port, std::string& why);
void RelayTunnelStop();
} // namespace Show23

namespace {
using namespace Show23Pvp;

std::atomic<bool> requested{};
uintptr_t image_base = 0;

std::mutex mutex; // guards state
State state;
std::atomic<bool> suppress_open{}; // inside a bypassed JoinMatch begin
std::array<std::atomic<bool>, 8> said_done{};
std::array<std::atomic<bool>, 8> said_own{}; // stock: the module's own update finished
std::atomic<u64> our_listener{}; // C2: the listener this file put at netmgr +0x30 (host)
std::atomic<u64> our_netmgr{};
// C2: the host's incoming-connection listener. The game's class (0x2416f78) is copied here with its
// RTTI words, except slot 1 (the deleting destructor 0xb06930, which frees through the game's
// allocator), which does nothing: the object lives in this file's memory for the whole process.
// The game's RDP manager keeps a copy of the pointer (+0x8e0) and reads it in its destructor after
// the netmgr's teardown (0xb067f0 / 0xb070d0) has deleted the listener; a guest heap object
// allocated with the game's malloc was unreadable by then (c2-round2.md, run 1).
alignas(16) u64 listener_class[8];   // [0] offset to top, [1] type info, [2..7] the six slots
alignas(16) u64 listener_object[2];  // {vtable, netmgr}

// Image offsets in the prepared CUSA35521 1.00 ELF (reports/online/pvp-desk/in-game-s3.md).
constexpr u64 GameManager = 0x2f933b8;     // global: the game manager
constexpr u64 NetConfigVtable = 0x2416280; // [manager+0x1b8]: the net config
constexpr u64 Slot19 = 0xf65550;           // game class slot 19: set up the ball game
constexpr u64 Slot19Entries[] = {0x2445e48, 0x2448738, 0x24584e0, 0x2494b58};
constexpr u64 NetmgrOpenEntry = 0x2416f50; // netmgr vtable 0x2416f20 + 0x30
constexpr u64 NetmgrOpen = 0xb06690;       // opens the game-control stream to the descriptor
constexpr u64 JoinMatchBeginEntry = 0x241a058;
constexpr u64 JoinMatchBegin = 0xb764c0;
// Script command PGL_AcceptLineup of the pregame lineup screen (command table 0x242d9f0:
// name, function, 0): marks a side ready at screen +0x128 (away) / +0x129 (home) and, once both
// are, goes on to the next screen.
constexpr u64 AcceptLineupEntry = 0x242d9f8;
constexpr u64 AcceptLineup = 0xd441a0;
constexpr u64 HomeText = 0x1fedf76; // "HOME", what the command compares its argument with
constexpr u64 AwayText = 0x1feb4e7; // "AWAY", the other side's argument
// C2: the GameSession arm of the game-control receiver 0xb08080 (netmgr in r13, the message in
// r14), 0xb080e2..0xb0814f: clear the control timer (+0x248), make the RDP manager (0xb08e30) with
// port 0, connect to the message's endpoint with its u32 (0x16f61a0), keep the connection at
// netmgr +0x48 with its event sink, then jmp 0xb0846b. Rebuilt as "call GameSessionArm(netmgr,
// message); jmp 0xb0846b"; GameSessionArm does the same unless the stock fixture is armed.
constexpr u64 GameSessionArmAt = 0xb080e2;
constexpr size_t GameSessionArmSize = 0x6d;
constexpr u64 GameSessionArmHash = 0x6381c0570bc45f76; // FNV-1a 64 of the 1.00 bytes
constexpr u64 GameSessionArmExit = 0xb0846b;
constexpr u64 MakeRdpManager = 0xb08e30;   // (netmgr, address {vtable 0x2463f18, u16 port})
constexpr u64 RdpConnect = 0x16f61a0;      // (rdp manager, endpoint, u32) -> connection
constexpr u64 AddressVtable = 0x2463f18;
constexpr u64 DefaultSink = 0x2619150;
// The netmgr's incoming-connection listener (what the direct host puts at netmgr +0x30 before it
// makes its RDP manager, 0xf658cc..0xf658e4): {vtable, netmgr}; slot 2/3 "may connect"/"accept"
// (0xb06950/0xb06960, made to answer yes by show23_local_direct_accept), slot 4 0xb06970 keeps the
// connection at netmgr +0x48 and calls the netmgr's connected callback (+0x268).
constexpr u64 ListenerVtable = 0x2416f78;
constexpr u64 OnlineRoot = 0x2f933a8;      // [root+0x18]: the primary netmgr

struct Module {
    const char* name;
    u64 entry;    // vtable slot 3 (update) of the class
    u64 original; // the 1.00 function there
};
constexpr Module Modules[] = {
    {"JoinMatch", 0x241a060, 0xb76700},       {"Start", 0x241ad30, 0xb76240},
    {"UserSettings", 0x241b028, 0xb75560},    {"AudioUnlockables", 0x241ad98, 0xb75290},
    {"SyncUp", 0x241a338, 0xb72720},
};
constexpr size_t ModuleCount = sizeof(Modules) / sizeof(Modules[0]);

// Every hook takes and passes on all six integer argument registers of the game's calling
// convention, whatever the original uses.
#define PVP_ARGS void *a1, void *a2, void *a3, void *a4, void *a5, void *a6
#define PVP_PASS a1, a2, a3, a4, a5, a6
using UpdateFn = s32 PS4_SYSV_ABI (*)(PVP_ARGS);
using BeginFn = u64 PS4_SYSV_ABI (*)(PVP_ARGS);
using OpenFn = u64 PS4_SYSV_ABI (*)(PVP_ARGS);
using Slot19Fn = u64 PS4_SYSV_ABI (*)(PVP_ARGS);
using CommandFn = u64 PS4_SYSV_ABI (*)(PVP_ARGS);
using MakeRdpFn = void PS4_SYSV_ABI (*)(void* netmgr, void* address);
using ConnectFn = u64 PS4_SYSV_ABI (*)(u64 rdp, void* endpoint, u32 value);
void PS4_SYSV_ABI ListenerDelete(void*) {}

double Now() {
    static const auto start = std::chrono::steady_clock::now();
    return std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
}

void Say(const std::string& text) {
    std::printf("Show 23 pvp: %s\n", text.c_str());
    std::fflush(stdout);
}

// Arms the head-to-head socket rule for the fixture's match: directly to the other copy (a direct
// fixture), or (a relay fixture) to this copy's own relay tunnel, which is started here. The
// address the game is to use for its peer goes to `peer_text`.
void ArmLeg(const Fixture& f, std::string& peer_text) {
    if (!f.relay) {
        peer_text = Show23Versus::AddressText(f.peer_addr);
        Show23::VersusFixtureArm(VersusConfig(f));
        return;
    }
    peer_text = Show23Versus::AddressText(Show23Versus::VirtualPeer);
    u16 tunnel_port = 0;
    std::string why;
    if (!Show23::RelayTunnelStart(f.match_id.substr(0, 8), f.credential, f.relay_addr,
                                  f.relay_port, f.role == Role::Host, Show23Versus::GamePort,
                                  tunnel_port, why)) {
        Say("match " + f.match_id.substr(0, 8) + ": no relay tunnel (" + why +
            "); the head-to-head socket reaches nothing");
        tunnel_port = 9; // locked to a port nothing answers on
    }
    Show23::VersusFixtureArm(RelayVersusConfig(f, ntohl(Show23::InstanceAddress()), tunnel_port));
}

std::string PeerText(const Fixture& f) {
    return f.relay ? "relay " + Show23Versus::AddressText(f.relay_addr) + ":" +
                         std::to_string(f.relay_port)
                   : "peer " + Show23Versus::AddressText(f.peer_addr) + ":" + std::to_string(f.port);
}

#ifdef _WIN32
bool ReadGuest(uintptr_t address, void* out, size_t size) {
    SIZE_T got{};
    return address > 0x10000 &&
           ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<const void*>(address), out, size,
                             &got) &&
           got == size;
}

bool WriteGuest(uintptr_t address, const void* data, size_t size) {
    SIZE_T wrote{};
    return address > 0x10000 &&
           WriteProcessMemory(GetCurrentProcess(), reinterpret_cast<void*>(address), data, size,
                              &wrote) &&
           wrote == size;
}

// The game manager and its net config, or false when either is not there (yet).
bool NetConfig(uintptr_t& manager, uintptr_t& config) {
    u64 m{}, c{}, vtable{};
    if (!ReadGuest(image_base + GameManager, &m, sizeof(m)) || m < 0x10000 ||
        !ReadGuest(m + 0x1b8, &c, sizeof(c)) || c < 0x10000 ||
        !ReadGuest(c, &vtable, sizeof(vtable)) || vtable != image_base + NetConfigVtable) {
        return false;
    }
    manager = m;
    config = c;
    return true;
}
#endif

template <size_t I>
s32 PS4_SYSV_ABI ModuleUpdate(PVP_ARGS) {
    bool done;
    {
        std::scoped_lock guard{mutex};
        done = ModuleDone(state);
    }
    if (done) {
        if (!said_done[I].exchange(true)) {
            Say(std::string{"module "} + Modules[I].name + " reports done (fixture; no game-control "
                                                             "stream)");
        }
        return 1;
    }
    const s32 result = reinterpret_cast<UpdateFn>(image_base + Modules[I].original)(PVP_PASS);
    if (result != 0) {
        bool stock;
        {
            std::scoped_lock guard{mutex};
            stock = state.fixture.control == Control::Stock &&
                    (state.phase == Phase::Stock || state.phase == Phase::Leg ||
                     state.phase == Phase::Applied);
        }
        if (stock && !said_own[I].exchange(true)) {
            Say(std::string{"module "} + Modules[I].name + " finished by itself: " +
                (result == 1 ? std::string{"done"}
                             : result == 2 ? std::string{"FAILED"} : std::to_string(result)) +
                " (stock match modules)");
        }
    }
    return result;
}

template <size_t... I>
constexpr std::array<UpdateFn, sizeof...(I)> MakeUpdates(std::index_sequence<I...>) {
    return {&ModuleUpdate<I>...};
}
const auto Updates = MakeUpdates(std::make_index_sequence<ModuleCount>{});

u64 PS4_SYSV_ABI JoinMatchBeginThunk(PVP_ARGS) {
    JoinAction action;
    std::string match;
    {
        std::scoped_lock guard{mutex};
        action = OnJoinMatchBegin(state);
        match = state.fixture.match_id;
    }
    if (action != JoinAction::Pass) {
        for (auto& flag : said_done) {
            flag = false;
        }
        for (auto& flag : said_own) {
            flag = false;
        }
    }
    if (action == JoinAction::Stock) {
        Say("JoinMatch for match " + match.substr(0, 8) +
            ": stock match modules; the game-control stream goes to the local server (C2)");
    }
    if (action != JoinAction::Bypass) {
        return reinterpret_cast<BeginFn>(image_base + JoinMatchBegin)(PVP_PASS);
    }
    Say("JoinMatch for match " + match.substr(0, 8) +
        ": the game-control stream is not opened (the direct mode takes over at the ball game)");
    suppress_open = true;
    const u64 result = reinterpret_cast<BeginFn>(image_base + JoinMatchBegin)(PVP_PASS);
    suppress_open = false;
    return result;
}

u64 PS4_SYSV_ABI AcceptLineupThunk(PVP_ARGS) {
    void* const screen = a1;
    void* const args = a4; // the command's arguments: a pointer to the side text
    bool bypassed, stock;
    {
        std::scoped_lock guard{mutex};
        bypassed = state.phase == Phase::Bypassed;
        stock = state.phase == Phase::Leg;
    }
    const auto accept = reinterpret_cast<CommandFn>(image_base + AcceptLineup);
    if (stock) {
        // C2: the game's own accept (its opponent's ready is the opponent's business).
        const u64 result = accept(PVP_PASS);
#ifdef _WIN32
        u8 flags[2]{};
        if (screen != nullptr) {
            ReadGuest(reinterpret_cast<uintptr_t>(screen) + 0x128, flags, sizeof(flags));
        }
        Say("pregame lineup accepted (stock match): ready flags away " + std::to_string(flags[0]) +
            ", home " + std::to_string(flags[1]));
#endif
        return result;
    }
#ifdef _WIN32
    if (bypassed && screen != nullptr && args != nullptr) {
        u64 text_at{};
        char side[8]{};
        if (ReadGuest(reinterpret_cast<uintptr_t>(args), &text_at, sizeof(text_at)) &&
            ReadGuest(text_at, side, sizeof(side) - 1)) {
            const bool home =
                std::strcmp(side, reinterpret_cast<const char*>(image_base + HomeText)) == 0;
            // Ready flags: +0x128 away, +0x129 home.
            const uintptr_t own_flag = reinterpret_cast<uintptr_t>(screen) + 0x128 + (home ? 1 : 0);
            const uintptr_t other_flag = reinterpret_cast<uintptr_t>(screen) + 0x128 + (home ? 0 : 1);
            const u8 clear = 0, ready = 1;
            // The order of a normal online match, where each side's "ready" is its own event
            // (PGL_HOME_READY / PGL_AWAY_READY, which the online lineup script waits for) and only
            // the second one finds both flags set (PreGameGoToNextScreen):
            //   1. the opponent's side accepts (its event fires; own flag still clear);
            //   2. own side accepts with the opponent's flag cleared again (own event fires);
            //   3. the opponent's flag is set again and own side accepts once more: both are
            //      ready, so the game goes on to the next screen.
            u64 other_args[2] = {image_base + (home ? AwayText : HomeText), 0};
            WriteGuest(own_flag, &clear, sizeof(clear));
            WriteGuest(other_flag, &clear, sizeof(clear));
            accept(a1, a2, a3, other_args, a5, a6);
            WriteGuest(other_flag, &clear, sizeof(clear));
            accept(PVP_PASS);
            WriteGuest(other_flag, &ready, sizeof(ready));
            Say(std::string{"pregame lineup accepted on the "} + (home ? "home" : "away") +
                " side; the opponent's side is accepted too (no game connection before the "
                "ball game)");
        }
    }
#endif
    return accept(PVP_PASS);
}

u64 PS4_SYSV_ABI NetmgrOpenThunk(PVP_ARGS) {
    if (suppress_open.load()) {
#ifdef _WIN32
        // What the game's open does first: the end-reason word is cleared for the new match.
        uintptr_t manager{}, config{};
        const u32 zero = 0;
        if (NetConfig(manager, config)) {
            WriteGuest(manager + 0x1b0, &zero, sizeof(zero));
        }
#endif
        return 0;
    }
    return reinterpret_cast<OpenFn>(image_base + NetmgrOpen)(PVP_PASS);
}

#ifdef _WIN32
// C2: the rebuilt GameSession arm of the game-control receiver 0xb08080 (GameSessionArmAt). Without
// the stock fixture it does what the game's arm does. For the stock fixture's match the online
// leg becomes the head-to-head one: the RDP manager binds the head-to-head port (the socket rule
// of show23_versus.cpp is armed first, so the bind goes to the copy's own address), its DTLS
// flags (+0x8b0, 3 while a game-control stream exists, 0x16f4c70 reads bit 1) are cleared before
// any connection is made; the host installs the direct host's incoming-connection listener and
// waits, the joiner connects to the endpoint the server gave (the host's head-to-head socket).
void PS4_SYSV_ABI GameSessionArm(void* netmgr_arg, void* message_arg) {
    const uintptr_t netmgr = reinterpret_cast<uintptr_t>(netmgr_arg);
    const uintptr_t message = reinterpret_cast<uintptr_t>(message_arg);
    bool leg;
    Fixture f;
    {
        std::scoped_lock guard{mutex};
        leg = OnGameSession(state);
        f = state.fixture;
    }
    *reinterpret_cast<u64*>(netmgr + 0x248) = 0; // the 15 s control timer
    struct Address {
        u64 vtable;
        u16 port; // network byte order
        u8 rest[6];
    } address{image_base + AddressVtable, 0, {}};
    bool listener_new = false;
    std::string peer_text;
    if (leg) {
        address.port = htons(Show23Versus::GamePort);
        ArmLeg(f, peer_text);
        if (f.role == Role::Host) {
            u64& listener = *reinterpret_cast<u64*>(netmgr + 0x30);
            const u64 ours = reinterpret_cast<u64>(listener_object);
            if (listener == 0 || listener == ours) {
                listener_object[0] = reinterpret_cast<u64>(&listener_class[2]);
                listener_object[1] = netmgr;
                listener_new = listener == 0;
                listener = ours;
                our_listener = ours;
                our_netmgr = netmgr;
            }
        }
    }
    reinterpret_cast<MakeRdpFn>(image_base + MakeRdpManager)(netmgr_arg, &address);
    const u64 rdp = *reinterpret_cast<u64*>(netmgr + 0x40);
    int flags_before = -1;
    if (leg && rdp != 0) {
        flags_before = *reinterpret_cast<u8*>(rdp + 0x8b0);
        *reinterpret_cast<u8*>(rdp + 0x8b0) = 0;
    }
    if (leg && f.role == Role::Host) {
        Say("match " + f.match_id.substr(0, 8) + ": olGameSession; host leg on UDP " +
            std::to_string(Show23Versus::GamePort) + ", DTLS flags " + std::to_string(flags_before) +
            " -> 0, incoming-connection listener " +
            (listener_new ? "installed" : "already there") + ", waiting for " + peer_text +
            (f.relay ? " via the relay" : "") + " (no outgoing connection)");
        return;
    }
    const u32 value = *reinterpret_cast<u32*>(message + 0x40);
    const u64 connection = reinterpret_cast<ConnectFn>(image_base + RdpConnect)(
        rdp, reinterpret_cast<void*>(message + 8), value);
    *reinterpret_cast<u64*>(netmgr + 0x48) = connection;
    if (connection != 0) {
        const u64 sink = *reinterpret_cast<u64*>(netmgr + 0x38);
        *reinterpret_cast<u64*>(connection + 0x160) = sink != 0 ? sink : image_base + DefaultSink;
        __atomic_fetch_add(reinterpret_cast<u32*>(connection + 8), 1u, __ATOMIC_SEQ_CST);
    }
    if (leg) {
        const auto* where = reinterpret_cast<const u8*>(message + 0x18);
        char text[96];
        std::snprintf(text, sizeof(text), "%u.%u.%u.%u port %u, value %u", where[0], where[1],
                      where[2], where[3],
                      static_cast<unsigned>(ntohs(*reinterpret_cast<const u16*>(message + 0x38))),
                      value);
        Say("match " + f.match_id.substr(0, 8) + ": olGameSession; joiner leg on UDP " +
            std::to_string(Show23Versus::GamePort) + ", DTLS flags " + std::to_string(flags_before) +
            " -> 0, connecting to the server's endpoint (" + text + "): connection " +
            (connection != 0 ? "made" : "NOT made"));
    }
}

// C2: what the leg and the match modules' shared flags show, printed when they change. Returns
// whether the game still has its game-control stream (netmgr +0x58) or the leg's connection
// (+0x48); true when unreadable.
bool WatchLeg(std::string& said) {
    u64 root{}, netmgr{}, connection{}, rdp{}, stream{}, listener{}, manager{};
    u8 flags[3]{};
    u32 end = 0;
    if (!ReadGuest(image_base + OnlineRoot, &root, sizeof(root)) ||
        !ReadGuest(root + 0x18, &netmgr, sizeof(netmgr)) ||
        !ReadGuest(netmgr + 0x30, &listener, sizeof(listener)) ||
        !ReadGuest(netmgr + 0x40, &rdp, sizeof(rdp)) ||
        !ReadGuest(netmgr + 0x48, &connection, sizeof(connection)) ||
        !ReadGuest(netmgr + 0x58, &stream, sizeof(stream)) ||
        !ReadGuest(image_base + GameManager, &manager, sizeof(manager)) ||
        !ReadGuest(manager + 0x178, flags, sizeof(flags)) ||
        !ReadGuest(manager + 0x1b0, &end, sizeof(end))) {
        return true;
    }
    const std::string now = std::string{"game-control stream "} + (stream != 0 ? "up" : "none") +
                            ", rdp manager " + (rdp != 0 ? "up" : "none") + ", connection " +
                            (connection != 0 ? "up" : "none") + ", listener " +
                            (listener == 0 ? "none" : listener == our_listener ? "ours" : "other") +
                            ", ready flags " + std::to_string(flags[0]) + "/" +
                            std::to_string(flags[1]) + ", exchange count " +
                            std::to_string(flags[2]) + ", end reason " + std::to_string(end);
    if (now != said) {
        said = now;
        Say("leg: " + now);
    }
    return stream != 0 || connection != 0;
}

// C2: the match is over for the runtime: socket rule off, and the listener this file installed
// taken out of the netmgr again (left allocated: the game's RDP manager may still hold a copy of
// the pointer at +0x8e0; 16 bytes per match), so a later online match that is not a stock fixture
// makes its RDP manager as the game would.
void TearDownLeg(const std::string& match, const std::string& why) {
    Show23::VersusFixtureDisarm();
    Show23::RelayTunnelStop();
    const u64 listener = our_listener.exchange(0);
    const u64 netmgr = our_netmgr.exchange(0);
    std::string listener_text = "no listener of ours";
    if (listener != 0 && netmgr != 0) {
        u64 now{};
        if (ReadGuest(netmgr + 0x30, &now, sizeof(now)) && now == listener) {
            const u64 zero = 0;
            WriteGuest(netmgr + 0x30, &zero, sizeof(zero));
            listener_text = "listener taken out of the netmgr";
        } else {
            listener_text = "the netmgr no longer holds our listener";
        }
    }
    Say("match " + match.substr(0, 8) + " over (" + why + "): head-to-head socket rule off, " +
        listener_text);
}
#endif

u64 PS4_SYSV_ABI Slot19Thunk(PVP_ARGS) {
    Fixture f;
    Slot19Action action;
    {
        std::scoped_lock guard{mutex};
        action = OnSlot19(state);
        f = state.fixture;
    }
    if (action == Slot19Action::Stock) {
        Say("match " + f.match_id.substr(0, 8) +
            ": the ball game is set up in the game's own online mode over the head-to-head leg "
            "(nothing written)");
    }
#ifdef _WIN32
    if (action == Slot19Action::Direct) {
        uintptr_t manager{}, config{};
        u32 before = 0;
        if (!NetConfig(manager, config)) {
            Say("match " + f.match_id.substr(0, 8) +
                ": the game's net config is not there; the ball game starts without the direct "
                "mode");
            std::scoped_lock guard{mutex};
            state.last_done = f.match_id;
            state.phase = Phase::Idle;
        } else {
            ReadGuest(manager + 0x1b0, &before, sizeof(before));
            const u32 zero = 0, mode = DirectMode(f.role);
            const u8 flag = 0;
            std::string peer;
            ArmLeg(f, peer);
            if (f.role == Role::Join) {
                std::array<char, 128> text{};
                std::memcpy(text.data(), peer.data(), std::min(peer.size(), text.size() - 1));
                WriteGuest(config + 0x10, text.data(), text.size());
            }
            WriteGuest(manager + 0x1b0, &zero, sizeof(zero));
            WriteGuest(config + 0x294, &flag, sizeof(flag));
            WriteGuest(config + 0x90, &mode, sizeof(mode));
            Say(std::string{"fixture armed role "} + RoleText(f.role) + ", match " +
                f.match_id.substr(0, 8) + ", " + PeerText(f) + " (end reason was " +
                std::to_string(before) + ", now 0)");
        }
    }
#endif
    return reinterpret_cast<Slot19Fn>(image_base + Slot19)(PVP_PASS);
}

#ifdef _WIN32
// One GET to the copy's own local server; the body of a 200 answer, or empty.
std::string FetchLocalPvp(const std::string& path) {
    const SOCKET s = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) {
        return {};
    }
    DWORD timeout = 1000;
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&timeout), sizeof(timeout));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, reinterpret_cast<const char*>(&timeout), sizeof(timeout));
    sockaddr_in to{};
    to.sin_family = AF_INET;
    to.sin_addr.s_addr = Show23::InstanceAddress();
    to.sin_port = htons(Show23::LocalWebPort);
    std::string body;
    if (::connect(s, reinterpret_cast<const sockaddr*>(&to), sizeof(to)) == 0) {
        const std::string request = "GET " + path +
                                    " HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n";
        if (::send(s, request.data(), static_cast<int>(request.size()), 0) ==
            static_cast<int>(request.size())) {
            std::string reply;
            char buffer[2048];
            for (;;) {
                const int got = ::recv(s, buffer, sizeof(buffer), 0);
                if (got <= 0) {
                    break;
                }
                reply.append(buffer, static_cast<size_t>(got));
                const size_t head_end = reply.find("\r\n\r\n");
                if (head_end != std::string::npos) {
                    const size_t at = reply.find("Content-Length:");
                    if (at != std::string::npos && at < head_end) {
                        const size_t length = std::strtoul(reply.c_str() + at + 15, nullptr, 10);
                        if (reply.size() >= head_end + 4 + length) {
                            if (reply.compare(0, 12, "HTTP/1.1 200") == 0) {
                                body = reply.substr(head_end + 4, length);
                            }
                            break;
                        }
                    }
                }
                if (reply.size() > 16384) {
                    break;
                }
            }
        }
    }
    closesocket(s);
    return body;
}

bool ParseFixture(const std::string& body, Fixture& out, std::string& why) {
    const auto j = nlohmann::json::parse(body, nullptr, false);
    if (j.is_discarded() || !j.is_object() || !j.contains("fixture")) {
        why = "not a fixture answer";
        return false;
    }
    const auto& f = j["fixture"];
    if (f.is_null()) {
        why.clear();
        return false;
    }
    if (f.is_object() && f.contains("relay")) {
        const auto& r = f["relay"];
        if (!f.value("match_id", nlohmann::json{}).is_string() ||
            !f.value("role", nlohmann::json{}).is_string() ||
            !f.value("expires_in", nlohmann::json{}).is_number() || !r.is_object() ||
            !r.value("host", nlohmann::json{}).is_string() ||
            !r.value("port", nlohmann::json{}).is_number_integer() ||
            !r.value("credential", nlohmann::json{}).is_string() ||
            (f.contains("control") && !f["control"].is_string())) {
            why = "relay fixture fields missing or of the wrong type";
            return false;
        }
        return CheckRelayFixture(f["match_id"].get<std::string>(), f["role"].get<std::string>(),
                                 r["host"].get<std::string>(), r["port"].get<long long>(),
                                 r["credential"].get<std::string>(), f["expires_in"].get<double>(),
                                 out, why,
                                 f.contains("control") ? f["control"].get<std::string>() : "bypass");
    }
    if (!f.is_object() || !f.value("match_id", nlohmann::json{}).is_string() ||
        !f.value("role", nlohmann::json{}).is_string() ||
        !f.value("peer", nlohmann::json{}).is_string() ||
        !f.value("port", nlohmann::json{}).is_number_integer() ||
        !f.value("expires_in", nlohmann::json{}).is_number() ||
        (f.contains("control") && !f["control"].is_string())) {
        why = "fixture fields missing or of the wrong type";
        return false;
    }
    return CheckFixture(f["match_id"].get<std::string>(), f["role"].get<std::string>(),
                        f["peer"].get<std::string>(), f["port"].get<long long>(),
                        f["expires_in"].get<double>(), out, why,
                        f.contains("control") ? f["control"].get<std::string>() : "bypass");
}

void Poller() {
    // The game's own network start-up initialises Winsock too; this keeps the poll independent of
    // when that happens (WSAStartup is counted).
    WSADATA wsa{};
    WSAStartup(MAKEWORD(2, 2), &wsa);
    std::string said_why, said_leg, said_end;
    double next_end_check = 0;
    for (;;) {
        std::this_thread::sleep_for(std::chrono::milliseconds(250));
        std::string have;
        Phase phase;
        bool direct;
        {
            std::scoped_lock guard{mutex};
            phase = state.phase;
            direct = state.direct;
            if (phase == Phase::Armed || phase == Phase::Bypassed || phase == Phase::Stock ||
                phase == Phase::Leg) {
                have = state.fixture.match_id;
            }
        }
        if (phase == Phase::Leg || (phase == Phase::Applied && !direct)) {
            const bool up = WatchLeg(said_leg);
            bool over;
            std::string match;
            {
                std::scoped_lock guard{mutex};
                over = OnLegCheck(state, up, Now());
                match = state.fixture.match_id;
            }
            if (over) {
                TearDownLeg(match, "the game closed its game-control stream and the leg");
                said_leg.clear();
                continue;
            }
        } else {
            said_leg.clear();
        }
        if (phase != Phase::Applied) {
            const std::string body = FetchLocalPvp("/__pvp/fixture?have=" + have);
            Fixture fetched;
            std::string why;
            const bool has = !body.empty() && ParseFixture(body, fetched, why);
            if (!why.empty() && why != said_why) {
                Say("fixture refused: " + why);
            }
            said_why = why;
            PollAction action;
            Fixture f;
            {
                std::scoped_lock guard{mutex};
                action = body.empty() && (phase == Phase::Armed || phase == Phase::Bypassed ||
                                          phase == Phase::Stock)
                             ? PollAction::None // server not reachable this time: keep it
                             : OnPoll(state, has, fetched, Now());
                f = state.fixture;
            }
            switch (action) {
            case PollAction::Armed:
                Say(std::string{"fixture received: match "} + f.match_id.substr(0, 8) + ", role " +
                    RoleText(f.role) + ", " + PeerText(f) + ", control " + ControlText(f.control) +
                    " (waiting for the game's JoinMatch)");
                break;
            case PollAction::Withdrawn:
                Say("fixture for match " + f.match_id.substr(0, 8) + " withdrawn by the server");
                break;
            case PollAction::Expired:
                Say("fixture for match " + f.match_id.substr(0, 8) + " expired unused");
                break;
            case PollAction::None:
                break;
            }
            continue;
        }
        if (Now() < next_end_check) {
            continue;
        }
        next_end_check = Now() + 1.0;
        uintptr_t manager{}, config{};
        u32 code = 0;
        if (!NetConfig(manager, config) || !ReadGuest(manager + 0x1b0, &code, sizeof(code))) {
            continue;
        }
        bool off;
        std::string match;
        {
            std::scoped_lock guard{mutex};
            const bool first = state.ended_at < 0 && code != 0;
            off = OnEndCheck(state, code, Now());
            match = state.fixture.match_id;
            if (first && state.direct) {
                Say("match " + match.substr(0, 8) + " ended (end reason " + std::to_string(code) +
                    "); the direct mode goes off in " + std::to_string(int(EndGrace)) + " s");
            } else if (!state.direct && code != 0 && said_end != match) {
                said_end = match;
                Say("match " + match.substr(0, 8) + " ended (end reason " + std::to_string(code) +
                    "); the leg comes down once the game has closed its game-control stream");
            }
        }
        if (off) {
            const u32 zero = 0;
            const u8 flag = 0;
            if (direct) {
                WriteGuest(config + 0x90, &zero, sizeof(zero));
                WriteGuest(config + 0x294, &flag, sizeof(flag));
                Show23::VersusFixtureDisarm();
                Show23::RelayTunnelStop();
                Say("match " + match.substr(0, 8) +
                    ": direct mode off, head-to-head socket rule off (end reason " +
                    std::to_string(code) + ")");
            } else {
                TearDownLeg(match, "end reason " + std::to_string(code));
            }
        }
    }
}
#endif

bool CheckEntry(unsigned char* image, u64 entry, u64 expected) {
    u64 now{};
    std::memcpy(&now, image + entry, sizeof(now));
    return now == reinterpret_cast<u64>(image) + expected;
}

void SetEntry(unsigned char* image, u64 entry, const void* function) {
    const u64 value = reinterpret_cast<u64>(function);
    std::memcpy(image + entry, &value, sizeof(value));
}
} // namespace

// Normal Play has no PvP flag. Only an enabled local server opts the verified image in.
extern "C" bool show23_pvp_server_enabled(void) {
#ifdef _WIN32
    WSADATA wsa{};
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        return false;
    }
    const bool enabled = FetchLocalPvp("/__pvp/status") == "enabled\n";
    WSACleanup();
    return enabled;
#else
    return false;
#endif
}

extern "C" int show23_pvp_request(void) {
    if (requested.exchange(true)) {
        return -1;
    }
    return 0;
}

extern "C" int show23_pvp_requested(void) {
    return requested.load() ? 1 : 0;
}

// After the direct-mode fixes went in (show23_local_direct_accept), at the same point of the load:
// image read and relocated, its pages not yet protected. 0: started; otherwise the reason.
extern "C" const char* show23_pvp_start(unsigned char* image) {
    if (!requested || image == nullptr) {
        return "not requested";
    }
    for (const u64 entry : Slot19Entries) {
        if (!CheckEntry(image, entry, Slot19)) {
            return "a game class's slot 19 is not the expected 1.00 entry";
        }
    }
    if (!CheckEntry(image, NetmgrOpenEntry, NetmgrOpen)) {
        return "the netmgr's stream open is not the expected 1.00 entry";
    }
    if (!CheckEntry(image, JoinMatchBeginEntry, JoinMatchBegin)) {
        return "JoinMatch's begin is not the expected 1.00 entry";
    }
    if (!CheckEntry(image, AcceptLineupEntry, AcceptLineup) ||
        std::memcmp(image + HomeText, "HOME", 5) != 0 ||
        std::memcmp(image + AwayText, "AWAY", 5) != 0) {
        return "the pregame lineup's accept command is not the expected 1.00 entry";
    }
    for (const Module& m : Modules) {
        if (!CheckEntry(image, m.entry, m.original)) {
            return "a match module's update is not the expected 1.00 entry";
        }
    }
#ifdef _WIN32
    // C2: the GameSession arm of the game-control receiver and the listener class it borrows.
    u64 hash = 0xcbf29ce484222325ull;
    for (size_t i = 0; i < GameSessionArmSize; ++i) {
        hash = (hash ^ image[GameSessionArmAt + i]) * 0x100000001b3ull;
    }
    if (hash != GameSessionArmHash) {
        return "the game-control receiver's GameSession arm is not the expected 1.00 code";
    }
    if (!CheckEntry(image, ListenerVtable + 0x10, 0xb06950) ||
        !CheckEntry(image, ListenerVtable + 0x18, 0xb06960) ||
        !CheckEntry(image, ListenerVtable + 0x20, 0xb06970)) {
        return "the netmgr's connection listener is not the expected 1.00 class";
    }
    std::memcpy(listener_class, image + ListenerVtable - 0x10, sizeof(listener_class));
    listener_class[3] = reinterpret_cast<u64>(&ListenerDelete);
#endif
    image_base = reinterpret_cast<uintptr_t>(image);
    for (const u64 entry : Slot19Entries) {
        SetEntry(image, entry, reinterpret_cast<const void*>(&Slot19Thunk));
    }
    SetEntry(image, NetmgrOpenEntry, reinterpret_cast<const void*>(&NetmgrOpenThunk));
    SetEntry(image, JoinMatchBeginEntry, reinterpret_cast<const void*>(&JoinMatchBeginThunk));
    SetEntry(image, AcceptLineupEntry, reinterpret_cast<const void*>(&AcceptLineupThunk));
    for (size_t i = 0; i < ModuleCount; ++i) {
        SetEntry(image, Modules[i].entry, reinterpret_cast<const void*>(Updates[i]));
    }
#ifdef _WIN32
    {
        // "mov rdi, r13; mov rsi, r14; movabs rax, GameSessionArm; call rax; jmp 0xb0846b", the
        // rest of the old arm int3.
        unsigned char* at = image + GameSessionArmAt;
        std::memset(at, 0xcc, GameSessionArmSize);
        static const u8 head[] = {0x4c, 0x89, 0xef, 0x4c, 0x89, 0xf6, 0x48, 0xb8};
        std::memcpy(at, head, sizeof(head));
        const u64 target = reinterpret_cast<u64>(&GameSessionArm);
        std::memcpy(at + 8, &target, sizeof(target));
        at[16] = 0xff; // call rax
        at[17] = 0xd0;
        at[18] = 0xe9; // jmp rel32
        const s32 rel = static_cast<s32>(GameSessionArmExit - (GameSessionArmAt + 23));
        std::memcpy(at + 19, &rel, sizeof(rel));
    }
    std::thread(Poller).detach();
#endif
    std::printf("Show 23 pvp: head-to-head from the game's menus is on: fixtures from "
                "http://%s:%u/__pvp/fixture; slot 19, JoinMatch, %zu match modules, the pregame lineup "
                "and the game-control GameSession arm hooked\n",
                Show23::InstanceAddressText(), static_cast<unsigned>(Show23::LocalWebPort),
                ModuleCount);
    std::fflush(stdout);
    return nullptr;
}
