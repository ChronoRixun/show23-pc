// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 23 (CUSA35521 1.00) head-to-head: --show23-versus host[:<peer>] | join:<host>.
//
// Only together with --show23-local-ca and the verified 1.00 executable. The runtime starts the
// game in its hidden direct mode (guest argument olHost or olConnect=<host>), applies the
// direct-mode game-code fixes (show23_local_direct_accept; it refuses to start when the code is
// not the expected one) and opens exactly one hole in the local mode's loopback-only rule: the
// direct-mode UDP socket may exchange datagrams with the one peer, nothing else. The address
// rule itself is in show23_versus_rule.h. TCP, name resolution and HTTP are not changed.

#include "core/show23.h"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <mutex>
#include <string>
#include <thread>

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#else
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

#include <nlohmann/json.hpp>

#include "show23_versus_rule.h"

namespace {
using namespace Show23Versus;

std::atomic<bool> requested{};
std::atomic<bool> finished_options{};
// --show23-pvp (show23_pvp.cpp): the rule below is armed for one match at a time (a fixture),
// inert otherwise. config and lock then come from the fixture.
std::atomic<bool> fixture_active{};
Config config;
std::string spec_text;
std::string result_path;
u16 local_port = GamePort;
bool port_given = false;

std::mutex mutex; // guards everything below
Lock lock;
bool connection_established = false;
bool bound = false;
std::string bound_text;
u64 packets_in = 0, packets_out = 0, dropped_foreign = 0, refused_out = 0;
uintptr_t image_base = 0;
int end_code = -1;          // last value read; -1: never readable
int end_code_nonzero = 0;   // last non-zero value seen
std::atomic<bool> final_written{};

const char* RoleText() {
    return config.role == Role::Host ? "host" : "join";
}

std::string PeerText() {
    if (lock.locked) {
        return EndpointText(lock.peer);
    }
    if (config.peer_given) {
        return AddressText(config.peer_addr) +
               (config.peer_port ? ":" + std::to_string(config.peer_port) : std::string{});
    }
    return "any";
}

// The game-end reason (dword [[0x2f933b8]+0x1b0], read by probes/pvp-probe/pvp.py; names at
// 0x2416118). 0 while a game runs or none was played.
const char* EndName(int code) {
    switch (code) {
    case 0: return "none";
    case 1: return "FINISHED";
    case 2: return "QUIT_ON";
    case 3: return "QUIT";
    case 4: return "DISCONNECTED_ON";
    case 5: return "DIVERGENCE";
    case 6: return "FORFEIT_ON";
    default: return "unknown";
    }
}

void ReadEndReason() {
#ifdef _WIN32
    if (!image_base) {
        return;
    }
    u64 manager{};
    u32 code{};
    SIZE_T got{};
    if (!ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<const void*>(image_base + 0x2f933b8),
                           &manager, sizeof(manager), &got) ||
        got != sizeof(manager) || manager < 0x10000) {
        return;
    }
    if (!ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<const void*>(manager + 0x1b0), &code,
                           sizeof(code), &got) ||
        got != sizeof(code)) {
        return;
    }
    std::scoped_lock guard{mutex};
    end_code = static_cast<int>(code);
    if (code != 0) {
        end_code_nonzero = static_cast<int>(code);
    }
#endif
}

std::string NowText() {
    const std::time_t now = std::time(nullptr);
    std::tm tm{};
#ifdef _WIN32
    gmtime_s(&tm, &now);
#else
    gmtime_r(&now, &tm);
#endif
    char text[32];
    std::strftime(text, sizeof(text), "%Y-%m-%dT%H:%M:%SZ", &tm);
    return text;
}

// The result file for a launcher, replaced whole each time (write beside it, then rename).
void WriteResult(const char* state, bool final) {
    if (result_path.empty()) {
        return;
    }
    nlohmann::json j;
    {
        std::scoped_lock guard{mutex};
        j["versus_protocol"] = Protocol;
        j["role"] = RoleText();
        j["peer"] = PeerText();
        j["peer_locked"] = lock.locked;
        j["local_port"] = local_port;
        j["bound"] = bound ? bound_text : std::string{};
        j["connection_established"] = connection_established;
        j["packets_in"] = packets_in;
        j["packets_out"] = packets_out;
        j["dropped_foreign"] = dropped_foreign;
        j["refused_out"] = refused_out;
        const int code = end_code_nonzero != 0 ? end_code_nonzero : end_code;
        j["end_reason"] = code < 0 ? "unknown" : EndName(code);
        j["end_reason_code"] = code < 0 ? nlohmann::json(nullptr) : nlohmann::json(code);
        j["state"] = state;
        j["final"] = final;
        j["updated"] = NowText();
    }
    const std::string text = j.dump(1) + "\n";
    const std::string temp = result_path + ".tmp";
    {
        std::ofstream out(temp, std::ios::binary | std::ios::trunc);
        if (!out) {
            return;
        }
        out << text;
        if (!out.flush()) {
            return;
        }
    }
#ifdef _WIN32
    MoveFileExA(temp.c_str(), result_path.c_str(), MOVEFILE_REPLACE_EXISTING);
#else
    std::rename(temp.c_str(), result_path.c_str());
#endif
}

void WriteFinal(const char* state) {
    if (!requested || final_written.exchange(true)) {
        return;
    }
    ReadEndReason();
    WriteResult(state, true);
}

void AtExit() {
    WriteFinal("exited");
}

// Once a second: end reason and result file; once a minute: dropped datagrams, if any.
void Reporter() {
    auto next_minute = std::chrono::steady_clock::now() + std::chrono::seconds(60);
    for (;;) {
        std::this_thread::sleep_for(std::chrono::seconds(1));
        if (final_written) {
            return;
        }
        ReadEndReason();
        WriteResult("running", false);
        if (std::chrono::steady_clock::now() >= next_minute) {
            next_minute += std::chrono::seconds(60);
            u64 dropped, refused;
            {
                std::scoped_lock guard{mutex};
                dropped = dropped_foreign;
                refused = refused_out;
            }
            if (dropped != 0 || refused != 0) {
                std::printf("Show 23 versus: dropped %llu datagrams from other addresses, refused "
                            "%llu sends\n",
                            static_cast<unsigned long long>(dropped),
                            static_cast<unsigned long long>(refused));
                std::fflush(stdout);
            }
        }
    }
}

void SetError(char* error, size_t size, const std::string& text) {
    if (error != nullptr && size != 0) {
        std::snprintf(error, size, "%s", text.c_str());
    }
}

// The local address the system would send from to reach `peer` (no packet is sent).
bool RouteAddress(u32 peer, u16 port, u32& local_nbo) {
#ifdef _WIN32
    const SOCKET s = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (s == INVALID_SOCKET) {
        return false;
    }
#else
    const int s = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (s < 0) {
        return false;
    }
#endif
    sockaddr_in to{};
    to.sin_family = AF_INET;
    to.sin_addr.s_addr = htonl(peer);
    to.sin_port = htons(port ? port : GamePort);
    sockaddr_in mine{};
    socklen_t length = sizeof(mine);
    const bool ok = ::connect(s, reinterpret_cast<const sockaddr*>(&to), sizeof(to)) == 0 &&
                    ::getsockname(s, reinterpret_cast<sockaddr*>(&mine), &length) == 0 &&
                    mine.sin_addr.s_addr != htonl(INADDR_ANY);
#ifdef _WIN32
    closesocket(s);
#else
    ::close(s);
#endif
    if (ok) {
        local_nbo = mine.sin_addr.s_addr;
    }
    return ok;
}
} // namespace

extern "C" int show23_versus_request(const char* spec, char* error, size_t error_size) {
    if (requested) {
        SetError(error, error_size, "given twice");
        return -1;
    }
    std::string why;
    Config parsed;
    if (spec == nullptr || !ParseSpec(spec, parsed, why)) {
        SetError(error, error_size, why.empty() ? "missing value" : why);
        return -1;
    }
    config = parsed;
    spec_text = spec;
    requested = true;
    return 0;
}

extern "C" int show23_versus_set_port(const char* text, char* error, size_t error_size) {
    if (port_given) {
        SetError(error, error_size, "given twice");
        return -1;
    }
    if (text == nullptr || !ParsePort(text, local_port)) {
        SetError(error, error_size, "the port must be a number from 1024 to 65535");
        return -1;
    }
    port_given = true;
    return 0;
}

extern "C" int show23_versus_set_result(const char* path, char* error, size_t error_size) {
    if (!result_path.empty()) {
        SetError(error, error_size, "given twice");
        return -1;
    }
    if (path == nullptr || path[0] == '\0') {
        SetError(error, error_size, "missing file name");
        return -1;
    }
    std::error_code ec;
    const std::filesystem::path file{path};
    if (std::filesystem::is_directory(file, ec)) {
        SetError(error, error_size, "is a folder");
        return -1;
    }
    std::ofstream probe(path, std::ios::binary | std::ios::app);
    if (!probe) {
        SetError(error, error_size, "cannot be written");
        return -1;
    }
    result_path = path;
    return 0;
}

// After all options: the port options make sense only with the head-to-head option, and it
// only with the local service.
extern "C" int show23_versus_finish_options(int local_requested, char* error, size_t error_size) {
    if (!requested) {
        if (port_given || !result_path.empty()) {
            SetError(error, error_size,
                     "--show23-versus-port and --show23-versus-result need --show23-versus");
            return -1;
        }
        return 0;
    }
    if (!local_requested) {
        SetError(error, error_size,
                 "--show23-versus needs --show23-local-ca (the local service and the verified "
                 "CUSA35521 1.00 executable)");
        return -1;
    }
    Show23Versus::Finish(config, local_port);
    lock = InitialLock(config);
    finished_options = true;
    WriteResult("starting", false);
    return 0;
}

extern "C" int show23_match_running(void) {
    return Show23::VersusActive() ? 1 : 0;
}

extern "C" int show23_versus_requested(void) {
    return requested.load() ? 1 : 0;
}

extern "C" int show23_versus_protocol(void) {
    return Protocol;
}

// The game's own argument for its direct mode (reports/online/pvp-probe-prep.md 2.1).
extern "C" const char* show23_versus_guest_arg(void) {
    static std::string argument;
    if (!requested) {
        return nullptr;
    }
    argument = config.role == Role::Host ? "olHost" : "olConnect=" + AddressText(config.peer_addr);
    return argument.c_str();
}

// The game-code fixes are in and the image is at `image`: say what this copy will do and start
// the reporter.
extern "C" void show23_versus_start(unsigned char* image) {
    if (!requested || !finished_options) {
        return;
    }
    {
        std::scoped_lock guard{mutex};
        image_base = reinterpret_cast<uintptr_t>(image);
    }
    std::string peer;
    if (config.role == Role::Join) {
        peer = EndpointText({config.peer_addr, config.peer_port});
    } else if (config.peer_given) {
        peer = AddressText(config.peer_addr) +
               (config.peer_port ? ":" + std::to_string(config.peer_port)
                                 : std::string{" (its port is taken from its first request)"});
    } else {
        peer = "the first address that sends a valid request, then locked";
    }
    std::printf("Show 23 versus: mode direct, role %s, peer %s, port %u UDP (protocol %d)\n",
                RoleText(), peer.c_str(), static_cast<unsigned>(local_port), Protocol);
    std::fflush(stdout);
    std::atexit(AtExit);
    std::thread(Reporter).detach();
}

// Before the process ends on a path that skips atexit (the window's close button).
extern "C" void show23_versus_exit(const char* state) {
    WriteFinal(state != nullptr ? state : "exited");
}

namespace Show23 {
bool VersusActive() {
    return ((requested.load() && finished_options.load()) || fixture_active.load()) &&
           LocalRequested();
}

// --show23-pvp: the head-to-head socket rule for one match (host:<peer> or join:<peer>:<port>),
// set just before the game sets up the ball game, so before it binds the direct-mode socket.
void VersusFixtureArm(const Show23Versus::Config& fixture) {
    {
        std::scoped_lock guard{mutex};
        config = fixture;
        local_port = fixture.local_port;
        lock = InitialLock(config);
        connection_established = false;
        bound = false;
        bound_text.clear();
    }
    fixture_active = true;
}

// The match is over: the rule is inert again until the next fixture.
void VersusFixtureDisarm() {
    fixture_active = false;
    std::scoped_lock guard{mutex};
    lock = {};
    bound = false;
}

int VersusBind(u32 guest_addr, u16 guest_port, u32& native_addr, u16& native_port) {
    if (!VersusActive() || ntohs(guest_port) != GamePort) {
        return 0;
    }
    // Only a wildcard or loopback bind by the game is the direct-mode socket.
    const u32 asked = ntohl(guest_addr);
    if (asked != INADDR_ANY && !IsLoopback(asked)) {
        return 0;
    }
    u32 address{};
    const char* why = "";
    switch (BindFor(config)) {
    case Bind::Instance:
        address = InstanceAddress();
        why = "the peer is on this PC's loopback";
        break;
    case Bind::Route:
        if (!RouteAddress(config.peer_addr, config.peer_port, address)) {
            std::printf("Show 23 versus: no local address reaches %s; head-to-head socket not "
                        "bound\n",
                        AddressText(config.peer_addr).c_str());
            std::fflush(stdout);
            return -1;
        }
        why = "the local address that routes to the peer";
        break;
    case Bind::Wildcard:
        address = htonl(INADDR_ANY);
        why = "host without a peer address; only the first valid requester is let in";
        break;
    }
    native_addr = address;
    native_port = htons(local_port);
    std::string text = AddressText(ntohl(address)) + ":" + std::to_string(local_port);
    {
        std::scoped_lock guard{mutex};
        bound = true;
        bound_text = text;
    }
    std::printf("Show 23 versus: head-to-head UDP socket binds %s (%s)\n", text.c_str(), why);
    std::fflush(stdout);
    return 1;
}

bool VersusInbound(u32& addr, u16& port, const void* data, int size) {
    const Endpoint from{ntohl(addr), ntohs(port)};
    const auto* bytes = static_cast<const uint8_t*>(data);
    const size_t length = size > 0 ? static_cast<size_t>(size) : 0;
    bool locked_now = false;
    {
        std::scoped_lock guard{mutex};
        switch (Inbound(config, lock, from, bytes, length)) {
        case In::Drop:
            ++dropped_foreign;
            return false;
        case In::AcceptAndLock:
            lock.locked = true;
            lock.peer = from;
            locked_now = true;
            break;
        case In::Accept:
            break;
        }
        ++packets_in;
        if (IsConnectAccept(bytes, length)) {
            connection_established = true;
        }
    }
    if (locked_now) {
        std::printf("Show 23 versus: host locked to peer %s\n", EndpointText(from).c_str());
        std::fflush(stdout);
    }
    const Endpoint shown = GuestView(lock, from);
    addr = htonl(shown.addr);
    port = htons(shown.port);
    return true;
}

bool VersusOutbound(u32 addr, u16 port, const void* data, int size, u32& wire_addr,
                    u16& wire_port) {
    Endpoint wire;
    std::scoped_lock guard{mutex};
    if (!Outbound(lock, {ntohl(addr), ntohs(port)}, wire)) {
        ++refused_out;
        return false;
    }
    if (IsConnectAccept(static_cast<const uint8_t*>(data), size > 0 ? size_t(size) : 0)) {
        connection_established = true;
    }
    wire_addr = htonl(wire.addr);
    wire_port = htons(wire.port);
    return true;
}

void VersusSent() {
    std::scoped_lock guard{mutex};
    ++packets_out;
}

void VersusRefused(const char* what) {
    static std::atomic<int> said{};
    {
        std::scoped_lock guard{mutex};
        ++refused_out;
    }
    if (said.fetch_add(1) < 4) {
        std::printf("Show 23 versus: refused %s on the head-to-head socket\n", what);
        std::fflush(stdout);
    }
}

bool VersusResolvePeer(std::string_view host, u32& address) {
    if (!VersusActive() || config.role != Role::Join) {
        return false;
    }
    u32 parsed{};
    if (!ParseAddress(host, parsed) ||
        (parsed != config.peer_addr && (config.virtual_peer == 0 || parsed != config.virtual_peer))) {
        return false;
    }
    address = htonl(parsed);
    return true;
}
} // namespace Show23
