// SPDX-License-Identifier: GPL-2.0-or-later
// A socket call on one guest thread while another thread closes the same id. A test socket in the
// real handle table closes itself from inside the call; the socket must stay alive until the call
// returns, and a late close must not remove a new socket that reused the id. One case per process:
//   ninja -C out/gpu net-socket-test && ctest --test-dir out/gpu -R net_socket
#include "common/singleton.h"
#include "core/file_sys/fs.h"
#include "core/libraries/network/net.h"
#include "core/libraries/network/net_error.h"
#include "core/libraries/network/sockets.h"

#include <cstdio>
#include <cstdlib>
#include <memory>
#include <string_view>

using namespace Libraries::Net;
using FDTable = Common::Singleton<Core::FileSys::HandleTable>;

#define CHECK(x)                                                                                   \
    do {                                                                                           \
        if (!(x)) {                                                                                \
            std::fprintf(stderr, "CHECK FAILED line %d: %s\n", __LINE__, #x);                      \
            std::fflush(stderr);                                                                   \
            std::_Exit(1);                                                                         \
        }                                                                                          \
    } while (0)

static int in_call = 0;              // a socket method is running
static int destroyed_in_call = 0;    // its socket was destroyed before it returned
static int destroyed = 0;

static OrbisNetId Register(std::shared_ptr<Socket> socket);

struct TestSocket : Socket {
    OrbisNetId id = -1;
    bool reuse_on_close = false;
    int closes = 0;
    TestSocket() : Socket(0, 0, 0) {}
    ~TestSocket() override {
        ++destroyed;
        destroyed_in_call += in_call;
        if (in_call) {
            std::fprintf(stderr, "FAIL: socket destroyed while its call was still running\n");
            std::fflush(stderr);
        }
    }
    // Another thread closes this id while the call runs.
    int CloseFromElsewhere() {
        ++in_call;
        CHECK(sceNetSocketClose(id) == 0);
        const int still_alive = destroyed_in_call == 0;
        --in_call;
        return still_alive ? 1 : -1;
    }
    bool IsValid() const override { return true; }
    int Close() override {
        if (++closes == 1 && reuse_on_close) {
            // A second thread finishes its own close of the same id first, and the id is handed
            // out again before this close removes its handle.
            CHECK(sceNetSocketClose(id) == 0);
            CHECK(Register(std::make_shared<TestSocket>()) == id);
        }
        return 0;
    }
    int SetSocketOptions(int, int, const void*, u32) override { return CloseFromElsewhere(); }
    int GetSocketOptions(int, int, void*, u32*) override { return CloseFromElsewhere(); }
    int Bind(const OrbisNetSockaddr*, u32) override { return CloseFromElsewhere(); }
    int Listen(int) override { return CloseFromElsewhere(); }
    int SendMessage(const OrbisNetMsghdr*, int) override { return CloseFromElsewhere(); }
    int SendPacket(const void*, u32, int, const OrbisNetSockaddr*, u32) override {
        return CloseFromElsewhere();
    }
    SocketPtr Accept(OrbisNetSockaddr*, u32*) override { return nullptr; }
    int ReceiveMessage(OrbisNetMsghdr*, int) override { return CloseFromElsewhere(); }
    int ReceivePacket(void*, u32, int, OrbisNetSockaddr*, u32*) override {
        return CloseFromElsewhere();
    }
    int Connect(const OrbisNetSockaddr*, u32) override { return CloseFromElsewhere(); }
    int GetSocketAddress(OrbisNetSockaddr*, u32*) override { return CloseFromElsewhere(); }
    int GetPeerName(OrbisNetSockaddr*, u32*) override { return CloseFromElsewhere(); }
    int fstat(Libraries::Kernel::OrbisKernelStat*) override { return 0; }
    std::optional<net_socket> Native() override { return std::nullopt; }
};

static OrbisNetId Register(std::shared_ptr<Socket> socket) {
    const int id = FDTable::Instance()->CreateHandle();
    auto* file = FDTable::Instance()->GetFile(id);
    file->is_opened = true;
    file->socket = socket;
    file->m_guest_name = "net-socket-test";
    file->type = Core::FileSys::FileType::Socket;
    if (auto test = std::dynamic_pointer_cast<TestSocket>(socket)) {
        test->id = id;
    }
    return id;
}

template <class Call>
static void ClosedDuringCall(Call call) {
    const auto id = Register(std::make_shared<TestSocket>());
    CHECK(call(id) == 1);          // the socket was alive for the whole call
    CHECK(destroyed_in_call == 0);
    CHECK(destroyed == 1);         // and released once the call returned
    CHECK(!FDTable::Instance()->GetFile(id));
}

static void ReusedBeforeClose() {
    auto first = std::make_shared<TestSocket>();
    first->reuse_on_close = true;
    const auto id = Register(first);
    first.reset();
    CHECK(sceNetSocketClose(id) == 0);
    auto* file = FDTable::Instance()->GetFile(id);
    CHECK(file && file->type == Core::FileSys::FileType::Socket); // the new socket keeps its id
    CHECK(destroyed == 1);
}

int main(int argc, char** argv) {
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
    const std::string_view name = argc == 2 ? argv[1] : "";
    CHECK(sceNetInit() == 0);
    char buf[4]{};
    u32 size = sizeof(buf);
    OrbisNetSockaddr address{};
    if (name == "recv") ClosedDuringCall([&](int s) { return sceNetRecvfrom(s, buf, 4, 0, nullptr, nullptr); });
    else if (name == "send") ClosedDuringCall([&](int s) { return sceNetSendto(s, buf, 4, 0, nullptr, 0); });
    else if (name == "connect") ClosedDuringCall([&](int s) { return sceNetConnect(s, &address, sizeof(address)); });
    else if (name == "getsockopt") ClosedDuringCall([&](int s) { return sceNetGetsockopt(s, 1, 1, buf, &size); });
    else if (name == "reused_before_close") ReusedBeforeClose();
    else CHECK(!"unknown case");
    std::printf("net socket %s passed\n", argv[1]);
    std::fflush(stdout);
    std::_Exit(0);
}
