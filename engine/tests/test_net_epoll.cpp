// SPDX-License-Identifier: GPL-2.0-or-later
// Drives the sceNetEpoll* functions with real loopback sockets. The linker wraps epoll_wait, so a
// case can change registrations after the native wait returned and before the engine translates the
// result: the window another guest thread hits by chance. One case per process:
//   ninja -C out/gpu net-epoll-test && ctest --test-dir out/gpu -R net_epoll
#include "common/singleton.h"
#include "core/file_sys/fs.h"
#include "core/libraries/network/net.h"
#include "core/libraries/network/net_error.h"
#include "core/libraries/network/sockets.h"

#include <wepoll.h>

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <string_view>
#include <thread>
#include <utility>

using namespace Libraries::Net;
using FDTable = Common::Singleton<Core::FileSys::HandleTable>;

static std::function<void()> after_native_wait; // runs once, on the waiting thread
extern "C" int __real_epoll_wait(HANDLE, epoll_event*, int, int);
extern "C" int __wrap_epoll_wait(HANDLE handle, epoll_event* events, int count, int timeout) {
    const int result = __real_epoll_wait(handle, events, count, timeout);
    if (after_native_wait && result > 0) {
        std::exchange(after_native_wait, nullptr)();
    }
    return result;
}

#define CHECK(x)                                                                                   \
    do {                                                                                           \
        if (!(x)) {                                                                                \
            std::fprintf(stderr, "CHECK FAILED line %d: %s\n", __LINE__, #x);                      \
            std::fflush(stderr);                                                                   \
            std::_Exit(1);                                                                         \
        }                                                                                          \
    } while (0)

constexpr int Timeout = 2000000; // microseconds

static OrbisNetEpollEvent In(u64 data) {
    OrbisNetEpollEvent event{};
    event.events = ORBIS_NET_EPOLLIN;
    event.data.data_u64 = data;
    return event;
}
static int Add(OrbisNetId epoll, OrbisNetId id, u64 data) {
    auto event = In(data);
    return sceNetEpollControl(epoll, ORBIS_NET_EPOLL_CTL_ADD, id, &event);
}
static int Del(OrbisNetId epoll, OrbisNetId id) {
    return sceNetEpollControl(epoll, ORBIS_NET_EPOLL_CTL_DEL, id, nullptr);
}
static OrbisNetId Udp() {
    const auto id = sceNetSocket("epoll-test", AF_INET, SOCK_DGRAM, 0);
    CHECK(id >= 0);
    const SOCKET native = *FDTable::Instance()->GetFile(id)->socket->Native();
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    CHECK(::bind(native, reinterpret_cast<sockaddr*>(&address), sizeof(address)) == 0);
    return id;
}
static void MakeReadable(OrbisNetId id) {
    const SOCKET native = *FDTable::Instance()->GetFile(id)->socket->Native();
    sockaddr_in address{};
    int size = sizeof(address);
    CHECK(::getsockname(native, reinterpret_cast<sockaddr*>(&address), &size) == 0);
    CHECK(::sendto(native, "x", 1, 0, reinterpret_cast<sockaddr*>(&address), size) == 1);
}

static void Delivers() {
    const auto epoll = sceNetEpollCreate("test", 0);
    const auto id = Udp();
    CHECK(Add(epoll, id, 0x1122334455667788) == 0);
    OrbisNetEpollEvent out[4]{};
    CHECK(sceNetEpollWait(epoll, out, 4, 1000) == 0);
    MakeReadable(id);
    CHECK(sceNetEpollWait(epoll, out, 4, Timeout) == 1);
    CHECK(out[0].ident == u64(id) && out[0].data.data_u64 == 0x1122334455667788);
    CHECK(out[0].events & ORBIS_NET_EPOLLIN);
    auto changed = In(7);
    CHECK(sceNetEpollControl(epoll, ORBIS_NET_EPOLL_CTL_MOD, id, &changed) == 0);
    CHECK(sceNetEpollWait(epoll, out, 4, Timeout) == 1 && out[0].data.data_u64 == 7);
    CHECK(Del(epoll, id) == 0);
    CHECK(sceNetEpollWait(epoll, out, 4, 1000) == 0);
}

static void Removed() {
    const auto epoll = sceNetEpollCreate("test", 0);
    const auto first = Udp(), second = Udp();
    CHECK(Add(epoll, first, 1) == 0 && Add(epoll, second, 2) == 0);
    MakeReadable(first);
    MakeReadable(second);
    std::this_thread::sleep_for(std::chrono::milliseconds(100));
    int seen = 0;
    after_native_wait = [&] { seen = 1; CHECK(Del(epoll, first) == 0); };
    OrbisNetEpollEvent out[4]{};
    // The event that stays is packed at the front and keeps the caller's data.
    CHECK(sceNetEpollWait(epoll, out, 4, Timeout) == 1);
    CHECK(seen && out[0].ident == u64(second) && out[0].data.data_u64 == 2);
}

// The old registration's event must not be reported for the new one under the same id.
static void Readded() {
    const auto epoll = sceNetEpollCreate("test", 0);
    const auto id = Udp();
    CHECK(Add(epoll, id, 1) == 0);
    MakeReadable(id);
    int seen = 0;
    after_native_wait = [&] { seen = 1; CHECK(Del(epoll, id) == 0 && Add(epoll, id, 2) == 0); };
    OrbisNetEpollEvent out[4]{};
    CHECK(sceNetEpollWait(epoll, out, 4, Timeout) == 0);
    CHECK(seen);
}

static void ReusedId() {
    const auto epoll = sceNetEpollCreate("test", 0);
    const auto id = Udp();
    CHECK(Add(epoll, id, 1) == 0);
    MakeReadable(id);
    int seen = 0;
    after_native_wait = [&] {
        seen = 1;
        CHECK(Del(epoll, id) == 0 && sceNetSocketClose(id) == 0);
        CHECK(Udp() == id);
        CHECK(Add(epoll, id, 2) == 0);
    };
    OrbisNetEpollEvent out[4]{};
    CHECK(sceNetEpollWait(epoll, out, 4, Timeout) == 0); // the new socket has received nothing
    CHECK(seen);
    MakeReadable(id);
    CHECK(sceNetEpollWait(epoll, out, 4, Timeout) == 1 && out[0].data.data_u64 == 2);
}

// Another thread is between closing the native socket and giving up its id.
static void ClosedNative(OrbisNetEpollFlag op) {
    const auto epoll = sceNetEpollCreate("test", 0);
    const auto id = Udp();
    if (op != ORBIS_NET_EPOLL_CTL_ADD) {
        CHECK(Add(epoll, id, 1) == 0);
    }
    CHECK(FDTable::Instance()->GetFile(id)->socket->Close() == 0);
    if (op != ORBIS_NET_EPOLL_CTL_ADD) { // the native epoll drops a closed socket in its next wait
        OrbisNetEpollEvent out[1]{};
        CHECK(sceNetEpollWait(epoll, out, 1, 100000) == 0);
    }
    auto event = In(2);
    CHECK(sceNetEpollControl(epoll, op, id, op == ORBIS_NET_EPOLL_CTL_DEL ? nullptr : &event) ==
          ORBIS_NET_ERROR_EBADF);
    CHECK(*sceNetErrnoLoc() == ORBIS_NET_EBADF);
    if (op != ORBIS_NET_EPOLL_CTL_MOD) { // a failed add or any delete leaves nothing registered
        CHECK(Del(epoll, id) == ORBIS_NET_ERROR_EBADF);
    }
}

static void Arguments() {
    const auto epoll = sceNetEpollCreate(nullptr, 0);
    CHECK(epoll >= 0);
    OrbisNetEpollEvent out[1]{};
    CHECK(sceNetEpollWait(epoll, out, 0, 0) == ORBIS_NET_ERROR_EINVAL);
    CHECK(sceNetEpollWait(epoll, out, -1, 0) == ORBIS_NET_ERROR_EINVAL);
    CHECK(sceNetEpollWait(epoll, nullptr, 1, 0) == ORBIS_NET_ERROR_EINVAL);
    CHECK(sceNetEpollDestroy(epoll) == 0);
    CHECK(sceNetEpollDestroy(epoll) == ORBIS_NET_ERROR_EBADF);
    CHECK(sceNetEpollWait(epoll, out, 1, 0) == ORBIS_NET_ERROR_EBADF);
}

static void DestroyedDuringWait() {
    const auto epoll = sceNetEpollCreate("test", 0);
    const auto id = Udp();
    CHECK(Add(epoll, id, 1) == 0);
    std::atomic<int> result{1};
    std::thread waiter([&] {
        OrbisNetEpollEvent out[1]{};
        result = sceNetEpollWait(epoll, out, 1, -1);
    });
    std::this_thread::sleep_for(std::chrono::milliseconds(200));
    CHECK(result == 1); // still waiting
    CHECK(sceNetEpollDestroy(epoll) == 0);
    waiter.join();
    CHECK(result < 0);
}

// Epolls and sockets come and go under two waiting threads and a registering one.
static void Churn() {
    std::atomic<bool> stop{};
    std::atomic<int> current{sceNetEpollCreate("churn", 0)};
    const auto steady = sceNetEpollCreate("steady", 0);
    const auto shared = Udp();
    auto wait = [&](auto which) {
        OrbisNetEpollEvent out[8]{};
        while (!stop) {
            const int count = sceNetEpollWait(which(), out, 8, 1000);
            for (int i = 0; i < count; ++i) {
                CHECK(out[i].data.data_u64 == 5 || out[i].data.data_u64 == 6);
            }
        }
    };
    std::thread a(wait, [&] { return int(current); });
    std::thread b(wait, [&] { return int(steady); });
    std::thread c([&] {
        while (!stop) {
            Add(current, shared, 5);
            Del(current, shared);
        }
    });
    const auto end = std::chrono::steady_clock::now() + std::chrono::seconds(3);
    int rounds = 0;
    for (; std::chrono::steady_clock::now() < end; ++rounds) {
        const auto id = Udp();
        CHECK(Add(steady, id, 6) == 0);
        MakeReadable(id);
        CHECK(Del(steady, id) == 0 && sceNetSocketClose(id) == 0);
        CHECK(sceNetEpollDestroy(current) == 0);
        current = sceNetEpollCreate("churn", 0);
    }
    stop = true;
    a.join();
    b.join();
    c.join();
    std::printf("%d rounds\n", rounds);
}

int main(int argc, char** argv) {
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
    const std::string_view name = argc == 2 ? argv[1] : "";
    CHECK(sceNetInit() == 0);
    if (name == "delivers") Delivers();
    else if (name == "removed") Removed();
    else if (name == "readded") Readded();
    else if (name == "reused_id") ReusedId();
    else if (name == "closed_add") ClosedNative(ORBIS_NET_EPOLL_CTL_ADD);
    else if (name == "closed_mod") ClosedNative(ORBIS_NET_EPOLL_CTL_MOD);
    else if (name == "closed_del") ClosedNative(ORBIS_NET_EPOLL_CTL_DEL);
    else if (name == "arguments") Arguments();
    else if (name == "destroyed_during_wait") DestroyedDuringWait();
    else if (name == "churn") Churn();
    else CHECK(!"unknown case");
    std::printf("net epoll %s passed\n", argv[1]);
    std::fflush(stdout);
    std::_Exit(0);
}
