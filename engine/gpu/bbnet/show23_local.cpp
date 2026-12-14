// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 23 (CUSA35521, version 01.00) local service on this runtime, ported from the
// show23-pc emulator fork (commits bf0a73ef, 523d2739, 6df702d5, 59ec9c34, 9c46fff3).
//
// Off unless the loader is given --show23-local-ca <ca.pem>. Then the title metadata, the
// main executable (size and SHA-256) and the preparation record of the boot image must match
// version 01.00, or the boot stops. The game's own trust record is replaced in memory with the
// local public CA, service names resolve to loopback, sockets are confined to loopback, and
// the NP layer reports the local account for this player.

#include "core/show23.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cctype>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <string>
#include <utility>
#include <vector>

#ifdef _WIN32
#include "show23_player_name.h"
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#else
#include <arpa/inet.h>
#endif

#include <nlohmann/json.hpp>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/x509v3.h>

#include "core/emulator_settings.h"
#include "core/libraries/np/np_manager.h"
#include "core/libraries/system/userservice.h"

namespace {
constexpr const char* Title = "CUSA35521";
constexpr const char* Version = "01.00";
constexpr u64 MainSize = 38785273;
constexpr std::array<u8, 32> MainSha256 = {
    0x78, 0x85, 0x8c, 0x91, 0xee, 0x74, 0xe6, 0x90, 0x56, 0xc8, 0x00, 0x0c, 0xb5, 0x4d, 0x34, 0x51,
    0xb2, 0xd7, 0x38, 0xb9, 0xb9, 0xd3, 0xd8, 0x9c, 0x00, 0x6b, 0x70, 0x4b, 0xe3, 0xec, 0x3a, 0xa1,
};
constexpr const char* MainSha256Hex =
    "78858c91ee74e69056c8000cb54d3451b2d738b9b9d3d89c006b704be3ec3aa1";
// The game's embedded trust record (a PEM block) at this main-image offset; the main eboot sits
// at image offset 0 in a linked boot image (scripts/link_modules.py).
constexpr u64 TrustRecordOffset = 0x1f38703;
constexpr std::string_view Marker = "-----BEGIN CERTIFICATE-----";

std::filesystem::path local_ca;
std::atomic<bool> requested{};
std::atomic<bool> verified{};
std::atomic<uintptr_t> local_main{};

[[noreturn]] void Refuse(const char* reason) {
    std::fprintf(stderr, "MLB The Show 23: %s\n", reason);
    std::printf("MLB The Show 23: %s\n", reason);
    std::fflush(stderr);
    std::fflush(stdout);
    std::quick_exit(EXIT_FAILURE);
}

bool HashFile(const std::filesystem::path& path, u64 expected_size, std::array<u8, 32>& out) {
    std::ifstream file(path, std::ios::binary);
    if (!file) {
        return false;
    }
    std::error_code ec;
    if (std::filesystem::file_size(path, ec) != expected_size || ec) {
        return false;
    }
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> ctx{EVP_MD_CTX_new(), &EVP_MD_CTX_free};
    if (!ctx || EVP_DigestInit_ex(ctx.get(), EVP_sha256(), nullptr) != 1) {
        return false;
    }
    std::vector<char> block(1 << 20);
    u64 total = 0;
    while (file) {
        file.read(block.data(), block.size());
        const auto got = file.gcount();
        if (got > 0) {
            total += static_cast<u64>(got);
            if (EVP_DigestUpdate(ctx.get(), block.data(), static_cast<size_t>(got)) != 1) {
                return false;
            }
        }
    }
    unsigned length = 0;
    return total == expected_size && EVP_DigestFinal_ex(ctx.get(), out.data(), &length) == 1 &&
           length == out.size();
}

#ifdef _WIN32
// The known unresolved script operand in the online scripts of 1.00: a read through a small
// (near-null) pointer at three instructions. The guard checks the faulting offset in the main
// image and the exact instruction bytes, yields zero and continues (as in the emulator fork).
LONG WINAPI ScriptOperandGuard(EXCEPTION_POINTERS* info) {
    const auto* record = info->ExceptionRecord;
    const uintptr_t base = local_main.load();
    if (!base || record->ExceptionCode != EXCEPTION_ACCESS_VIOLATION || !info->ContextRecord ||
        record->NumberParameters < 2 || record->ExceptionInformation[0] != 0 ||
        record->ExceptionInformation[1] >= 0x100000) {
        return EXCEPTION_CONTINUE_SEARCH;
    }
    auto& ctx = *info->ContextRecord;
    const u64 offset = ctx.Rip - base;
    const u8 operand = offset == 0xa3d1fb ? 0x07 : offset == 0xa3d219 ? 0x09
                     : offset == 0xa3d23b ? 0x1f : 0;
    u8 instruction[2]{};
    SIZE_T got{};
    if (!operand ||
        !ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<void*>(ctx.Rip), instruction,
                           sizeof(instruction), &got) ||
        got != sizeof(instruction) || instruction[0] != 0x8b || instruction[1] != operand) {
        return EXCEPTION_CONTINUE_SEARCH;
    }
    if (operand == 0x07) {
        ctx.Rax = 0;
    } else if (operand == 0x09) {
        ctx.Rcx = 0;
    } else {
        ctx.Rbx = 0;
    }
    ctx.Rip += sizeof(instruction);
    static std::atomic<unsigned> reported{};
    if (reported.fetch_add(1) < 8) {
        std::printf("Show 23 local: script operand guard at +0x%llx\n",
                    static_cast<unsigned long long>(offset));
    }
    return EXCEPTION_CONTINUE_EXECUTION;
}
#endif
} // namespace

namespace Show23 {
bool LocalRequested() {
    return requested.load();
}
bool LocalActive() {
    return local_main.load() != 0;
}

static const in_addr& InstanceAddr() {
    static const in_addr address = [] {
        in_addr parsed{};
        const char* text = std::getenv("BB_SHOW23_BIND");
        if (text != nullptr && inet_pton(AF_INET, text, &parsed) == 1 &&
            (ntohl(parsed.s_addr) >> 24) == 127) {
            return parsed;
        }
        parsed.s_addr = htonl(INADDR_LOOPBACK);
        return parsed;
    }();
    return address;
}

u32 InstanceAddress() {
    return InstanceAddr().s_addr;
}

const char* InstanceAddressText() {
    static const std::string text = [] {
        char buffer[INET_ADDRSTRLEN]{};
        inet_ntop(AF_INET, &InstanceAddr(), buffer, sizeof(buffer));
        return std::string{buffer};
    }();
    return text.c_str();
}

bool ResolveLoopback(std::string_view host, u32& address) {
    if (host.ends_with('.')) {
        host.remove_suffix(1);
    }
    if (host.empty() || host.find('\0') != std::string_view::npos) {
        return false;
    }
    std::string name{host};
    std::ranges::transform(name, name.begin(), [](char c) {
        return c >= 'A' && c <= 'Z' ? static_cast<char>(c + ('a' - 'A')) : c;
    });
    if (name == "localhost" || name == "production.mlb.mlbtheshow.net" ||
        name == "production.mlb23.mlbtheshow.net") {
        address = InstanceAddress();
        return true;
    }
    in_addr ip{};
    if (inet_pton(AF_INET, name.c_str(), &ip) == 1 && (ntohl(ip.s_addr) >> 24) == 127) {
        address = ip.s_addr;
        return true;
    }
    return false;
}
} // namespace Show23

extern "C" int show23_local_request(const char* ca_path) {
    std::error_code ec;
    if (!ca_path || !*ca_path || !std::filesystem::is_regular_file(ca_path, ec)) {
        return -1;
    }
    local_ca = std::filesystem::absolute(ca_path, ec);
    if (ec) {
        return -1;
    }
    requested = true;
    // No shadNet account session in local mode: no outside server is contacted.
    EmulatorSettings.SetShadNetSessionDisabled(true);
    return 0;
}

namespace Libraries::Np::NpManager {
void Show23LocalLoginSeen();
}
// show23-online-spike: runtime_services.c user_event returned the LOGIN event to the game.
extern "C" void show23_local_login_seen(void) {
    Libraries::Np::NpManager::Show23LocalLoginSeen();
}

extern "C" int show23_local_requested(void) {
    return requested.load() ? 1 : 0;
}

// Before any library or image is loaded: title metadata, the main executable and the boot
// image's preparation record (written by scripts/prepare.py next to the boot file).
extern "C" void show23_local_verify(const char* app0, const char* boot_file, const char* serial,
                                    const char* app_ver) {
    if (!requested) {
        return;
    }
    if (!app0 || !boot_file || !serial || !app_ver || std::strcmp(serial, Title) != 0 ||
        std::strcmp(app_ver, Version) != 0) {
        Refuse("local mode needs --app0 with CUSA35521 version 01.00");
    }
    const std::filesystem::path game{app0};
    std::array<u8, 32> digest{};
    if (!HashFile(game / "eboot.bin", MainSize, digest) || digest != MainSha256) {
        Refuse("unsupported main executable; the version 1.00 eboot.bin is required");
    }
    const auto analysis_path = std::filesystem::path{boot_file}.parent_path() / "analysis.json";
    std::ifstream analysis_file(analysis_path);
    if (!analysis_file) {
        Refuse("the boot image has no analysis.json from prepare.py beside it");
    }
    const auto analysis = nlohmann::json::parse(analysis_file, nullptr, false);
    if (analysis.is_discarded() || !analysis.is_object() ||
        analysis.value("source_sha256", std::string{}) != MainSha256Hex ||
        analysis.value("source_bytes", u64{0}) != MainSize) {
        Refuse("the boot image was not prepared from the version 1.00 eboot.bin");
    }
    verified = true;
#ifdef _WIN32
    if (const wchar_t* config = _wgetenv(L"BB_CONFIG"); config && *config) {
        if (!Show23::PublishPlayerName(config, std::getenv("BB_USER_NAME"))) {
            std::fputs("Show 23 local: could not update the pairing player name\n", stderr);
        }
    }
#endif
    std::printf("Show 23 local: CUSA35521 01.00 executable verified (size and SHA-256)\n");
}

extern "C" int show23_versus_requested(void);
extern "C" void show23_versus_start(unsigned char* image);
extern "C" int show23_pvp_request(void);
extern "C" int show23_pvp_requested(void);
extern "C" bool show23_pvp_server_enabled(void);
extern "C" const char* show23_pvp_start(unsigned char* image);

// The direct mode's game-code fixes, for --show23-versus (show23_versus.cpp) and for the older
// test switch BB_SHOW23_DIRECT_ACCEPT=1, and for --show23-pvp (show23_pvp.cpp, which then hooks the
// match modules and slot 19). In the retail 1.00 game the hidden direct mode's
// host (guest argument olHost) installs a listener whose accept check always answers no
// (0xb06950: xor eax, eax; ret; used by that listener only), so a joiner's connection requests
// are read and dropped. The fix lets that listener accept. Same point in the load as the
// trust record: image read and relocated, pages not yet protected. With --show23-versus a
// mismatch stops the start; with the test switch the code is left alone.
extern "C" void show23_local_direct_accept(unsigned char* image) {
    const char* value = std::getenv("BB_SHOW23_DIRECT_ACCEPT");
    if (requested && verified && image && !show23_versus_requested() && !show23_pvp_requested() &&
        show23_pvp_server_enabled()) {
        show23_pvp_request();
    }
    const bool pvp = show23_pvp_requested() != 0;
    const bool versus = show23_versus_requested() != 0 || pvp;
    const char* option = pvp ? "--show23-pvp" : "--show23-versus";
    const bool test = value != nullptr && value[0] == '1';
    if (versus && (!requested || !verified || !image)) {
        // Never start the direct mode without the fixes (show23_local_verify normally refuses
        // first; this keeps the option fail-closed if that ever changes).
        Refuse((std::string{option} + ": the executable was not verified; head-to-head not started")
                   .c_str());
    }
    if (!requested || !verified || !image || (!versus && !test)) {
        return;
    }
    const auto mismatch = [versus, option](const char* what) {
        if (versus) {
            static std::string reason;
            reason = std::string{option} + ": " + what +
                     " is not the expected 1.00 code; head-to-head not started";
            Refuse(reason.c_str());
        }
        std::printf("Show 23 local: %s is not the expected code; left alone\n", what);
    };
    // Both listener answers: "may this address connect" (0xb06950) and "accept this connection"
    // (0xb06960). With only the first allowed the host replies to a request with a reset.
    static const unsigned char refuse[] = {0x31, 0xc0, 0xc3};
    static const unsigned char accept[] = {0xb0, 0x01, 0xc3};
    for (const u64 offset : {u64{0xb06950}, u64{0xb06960}}) {
        if (std::memcmp(image + offset, refuse, sizeof(refuse)) != 0) {
            mismatch("direct-mode listener");
            return;
        }
    }
    // The wait for the connected flag (set by 0xac3b50 when the peer connects) reads the flag
    // once and then spins on the stale register: host 0xf65978/0xf65990, joiner 0xf65e72/0xf65e80
    // ("test cl, cl; je self"). Unless the peer connected before that read, the game start hangs
    // on the lineups screen. Both loops are rebuilt to read the flag on every pass.
    struct Edit {
        u64 offset;
        std::array<u8, 18> before;
        std::array<u8, 18> after;
        size_t size;
    };
    static const Edit edits[] = {
        // host: 13 bytes of padding before the loop become "mov cl,[r14+0x294]; test cl,cl; je".
        {0xf65983,
         {0x66, 0x66, 0x66, 0x66, 0x2e, 0x0f, 0x1f, 0x84, 0x00, 0x00, 0x00, 0x00, 0x00},
         {0x41, 0x8a, 0x8e, 0x94, 0x02, 0x00, 0x00, 0x84, 0xc9, 0x74, 0xf5, 0x66, 0x90},
         13},
        // joiner: mov rdx first, then the same three-instruction loop, then 3 bytes of padding.
        {0xf65e72,
         {0x41, 0x8a, 0x8e, 0x94, 0x02, 0x00, 0x00, 0x49, 0x8b, 0x56, 0x08, 0x0f, 0x1f, 0x00, 0x84,
          0xc9, 0x74, 0xfc},
         {0x49, 0x8b, 0x56, 0x08, 0x41, 0x8a, 0x8e, 0x94, 0x02, 0x00, 0x00, 0x84, 0xc9, 0x74, 0xf5,
          0x0f, 0x1f, 0x00},
         18},
        // joiner: the later "wait for both ready flags" branch went to the old loop head.
        {0xf65ea9, {0x74, 0xd5}, {0x74, 0xcb}, 2},
    };
    for (const Edit& edit : edits) {
        if (std::memcmp(image + edit.offset, edit.before.data(), edit.size) != 0) {
            mismatch("direct-mode wait loop");
            return;
        }
    }
    // The latency ping (game message 0x12, handler 0xaa9fd0). The fielding side measures the round
    // trip and the pitcher may not start his delivery until the average is above zero (0x4978da
    // to 0x497908 in the delivery condition 0x497620). The handler tells "my ping came back" from
    // "the other side's ping, send it back" by the slot numbers in the message, and those come
    // from the service's player announcement (0xac4900 sets game+0x24), which direct mode never
    // gets: both copies have slot -1, each takes every ping for its own and stamps it with its own
    // clock, the fielding side subtracts the batting side's clock from its own (about -10 s in the
    // test), the average stays negative and the first pitch never leaves the hand. Nor does a
    // ping ever stop bouncing. The tail of the handler is rebuilt without slot numbers: the
    // batting side returns a ping untouched; the fielding side counts it down and, while rounds
    // are left, stamps it with its clock and sends it again.
    static const std::array<u8, 40> ping_before = {
        0x41, 0x0f, 0xb6, 0x46, 0x0b, 0x83, 0xf8, 0x06, 0xbb, 0xff, 0xff, 0xff, 0xff, 0x0f,
        0x43, 0xc3, 0x41, 0x8b, 0x4c, 0x24, 0x24, 0x39, 0xc8, 0x41, 0x0f, 0xb6, 0x56, 0x0a,
        0x75, 0x77, 0x80, 0xfa, 0x06, 0x0f, 0x42, 0xda, 0x39, 0xcb, 0x75, 0x0e};
    static const std::array<u8, 40> ping_after = {
        0xbb, 0xff, 0xff, 0xff, 0xff,       // mov ebx, -1         send to every peer
        0x45, 0x84, 0xff,                   // test r15b, r15b     fielding side (it measures)?
        0x74, 0x2c,                         // je 0xaaa0e6         no: send the ping back as it is
        0x41, 0x0f, 0xb7, 0x76, 0x08,       // movzx esi, word ptr [r14+8]   rounds left
        0x66, 0x85, 0xf6,                   // test si, si
        0x0f, 0x84, 0xa4, 0x00, 0x00, 0x00, // je 0xaaa16c         none: done
        0x66, 0xff, 0xce,                   // dec si
        0x66, 0x41, 0x89, 0x76, 0x08,       // mov word ptr [r14+8], si
        0x0f, 0x84, 0x96, 0x00, 0x00, 0x00, // je 0xaaa16c         that was the last round
        0x66, 0x90};                        // then the original stamp (0xaaa0d8) and send
    static const std::array<u8, 2> ping_tail_before = {0x89, 0xc3}; // mov ebx, eax (0xaaa0e4)
    static const std::array<u8, 2> ping_tail_after = {0x66, 0x90};
    constexpr u64 ping_offset = 0xaaa0b0;
    constexpr u64 ping_tail_offset = 0xaaa0e4;
    if (std::memcmp(image + ping_offset, ping_before.data(), ping_before.size()) != 0 ||
        std::memcmp(image + ping_tail_offset, ping_tail_before.data(), ping_tail_before.size()) !=
            0) {
        mismatch("latency ping handler");
        return;
    }
    for (const u64 offset : {u64{0xb06950}, u64{0xb06960}}) {
        std::memcpy(image + offset, accept, sizeof(accept));
    }
    for (const Edit& edit : edits) {
        std::memcpy(image + edit.offset, edit.after.data(), edit.size);
    }
    std::memcpy(image + ping_offset, ping_after.data(), ping_after.size());
    std::memcpy(image + ping_tail_offset, ping_tail_after.data(), ping_tail_after.size());
    std::printf("Show 23 local: direct-mode listener accepts, the connection waits re-read their "
                "flag and the latency ping works without slot numbers (%s)\n",
                versus ? option : "test");
    if (pvp) {
        if (const char* why = show23_pvp_start(image)) {
            static std::string reason;
            reason = std::string{"--show23-pvp: "} + why + "; head-to-head not started";
            Refuse(reason.c_str());
        }
    } else if (versus) {
        show23_versus_start(image);
    }
}

// After the image is read and relocated, before its pages are protected. bytes_from_record is
// what the segment holding the record maps from the record onward (0 when none does).
extern "C" void show23_local_install_trust(unsigned char* image, uint64_t bytes_from_record) {
    if (!requested) {
        return;
    }
#ifdef _WIN32
    constexpr size_t max_record = 64 * 1024;
    if (!verified || !image || !bytes_from_record) {
        Refuse("no verified local trust record is available");
    }
    std::ifstream input(local_ca, std::ios::binary | std::ios::ate);
    const std::streamoff length = input ? static_cast<std::streamoff>(input.tellg()) : -1;
    if (length <= 0 || length >= static_cast<std::streamoff>(max_record)) {
        Refuse("missing or invalid local CA file");
    }
    std::string ca(static_cast<size_t>(length), '\0');
    input.seekg(0);
    if (!input.read(ca.data(), length)) {
        Refuse("could not read the local CA");
    }
    std::unique_ptr<BIO, decltype(&BIO_free)> bio{
        BIO_new_mem_buf(ca.data(), static_cast<int>(ca.size())), &BIO_free};
    std::unique_ptr<X509, decltype(&X509_free)> cert{
        bio ? PEM_read_bio_X509(bio.get(), nullptr, nullptr, nullptr) : nullptr, &X509_free};
    if (!ca.starts_with(Marker) || !cert || X509_check_ca(cert.get()) <= 0) {
        Refuse("local trust file must contain a public CA certificate");
    }
    char trailing{};
    while (BIO_read(bio.get(), &trailing, 1) > 0) {
        if (!std::isspace(static_cast<unsigned char>(trailing))) {
            Refuse("unexpected data after the public CA");
        }
    }
    auto* target = image + TrustRecordOffset;
    const size_t limit = static_cast<size_t>(std::min<u64>(bytes_from_record, max_record));
    std::string original;
    while (original.size() < limit) {
        char block[128];
        SIZE_T got{};
        const size_t count = std::min(sizeof(block), limit - original.size());
        if (!ReadProcessMemory(GetCurrentProcess(), target + original.size(), block, count, &got) ||
            got != count) {
            Refuse("verified trust record cannot be read");
        }
        const auto end = std::find(block, block + count, '\0');
        original.append(block, end);
        if (end != block + count) {
            break;
        }
    }
    if (original.size() == limit || !original.starts_with(Marker) || ca.size() > original.size()) {
        Refuse("public CA does not fit the expected trust record");
    }
    ca.resize(original.size() + 1, '\0');
    SIZE_T written{};
    if (!WriteProcessMemory(GetCurrentProcess(), target, ca.data(), ca.size(), &written) ||
        written != ca.size()) {
        Refuse("could not install the local CA into the verified main image");
    }
    local_main = reinterpret_cast<uintptr_t>(image);
    AddVectoredExceptionHandler(1, ScriptOperandGuard);
    // The loader's code patches (red zone, CPU features) run before this; if one moved a
    // guarded instruction into a thunk, the guard cannot recognise it there.
    for (const auto& [offset, operand] : {std::pair<u64, u8>{0xa3d1fb, 0x07},
                                          std::pair<u64, u8>{0xa3d219, 0x09},
                                          std::pair<u64, u8>{0xa3d23b, 0x1f}}) {
        if (image[offset] != 0x8b || image[offset + 1] != operand) {
            std::printf("Show 23 local: warning: guarded instruction at +0x%llx was rewritten by a "
                        "loader patch; the script operand guard will not see it\n",
                        static_cast<unsigned long long>(offset));
        }
    }
    // The runtime's user service never raises a login event. np_manager tells every state
    // callback, whenever it is registered, that the local user is signed in (run 2: a single
    // event queued here was consumed before the game registered its callback).
    std::printf("Show 23 local: local CA installed in the main image (record %zu bytes); "
                "service hosts resolve to %s:%u/%u\n",
                original.size(), Show23::InstanceAddressText(), Show23::LocalGamePort,
                Show23::LocalWebPort);
    std::fflush(stdout);
#else
    (void)image;
    (void)bytes_from_record;
    Refuse("local mode requires Windows");
#endif
}
