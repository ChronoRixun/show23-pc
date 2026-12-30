// SPDX-FileCopyrightText: Copyright 2024-2026 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>
#include <common/assert.h>
#include "common/error.h"
#include "core/libraries/kernel/file_system.h"
#include "core/libraries/kernel/kernel.h"
#include "net.h"
#ifndef _WIN32
#include <sys/stat.h>
#endif
#include "core/show23.h"
#include "net_error.h"
#include "sockets.h"

namespace Libraries::Net {

#ifdef _WIN32
#define ERROR_CASE(errname)                                                                        \
    case (WSA##errname):                                                                           \
        *Libraries::Kernel::__Error() = ORBIS_NET_##errname;                                       \
        return -1;
#else
#define ERROR_CASE(errname)                                                                        \
    case (errname):                                                                                \
        *Libraries::Kernel::__Error() = ORBIS_NET_##errname;                                       \
        return -1;
#endif

static int ConvertReturnErrorCode(int retval) {
    if (retval < 0) {
#ifdef _WIN32
        switch (WSAGetLastError()) {
#else
        switch (errno) {
#endif
#ifndef _WIN32 // These errorcodes don't exist in WinSock
            ERROR_CASE(EPERM)
            ERROR_CASE(ENOENT)
            // ERROR_CASE(ESRCH)
            // ERROR_CASE(EIO)
            // ERROR_CASE(ENXIO)
            // ERROR_CASE(E2BIG)
            // ERROR_CASE(ENOEXEC)
            // ERROR_CASE(EDEADLK)
            ERROR_CASE(ENOMEM)
            // ERROR_CASE(ECHILD)
            // ERROR_CASE(EBUSY)
            ERROR_CASE(EEXIST)
            // ERROR_CASE(EXDEV)
            ERROR_CASE(ENODEV)
            // ERROR_CASE(ENOTDIR)
            // ERROR_CASE(EISDIR)
            ERROR_CASE(ENFILE)
            // ERROR_CASE(ENOTTY)
            // ERROR_CASE(ETXTBSY)
            // ERROR_CASE(EFBIG)
            ERROR_CASE(ENOSPC)
            // ERROR_CASE(ESPIPE)
            // ERROR_CASE(EROFS)
            // ERROR_CASE(EMLINK)
            ERROR_CASE(EPIPE)
            // ERROR_CASE(EDOM)
            // ERROR_CASE(ERANGE)
            // ERROR_CASE(ENOLCK)
            // ERROR_CASE(ENOSYS)
            // ERROR_CASE(EIDRM)
            // ERROR_CASE(EOVERFLOW)
            // ERROR_CASE(EILSEQ)
            // ERROR_CASE(ENOTSUP)
            ERROR_CASE(ECANCELED)
            // ERROR_CASE(EBADMSG)
            ERROR_CASE(ENODATA)
            // ERROR_CASE(ENOSR)
            // ERROR_CASE(ENOSTR)
            // ERROR_CASE(ETIME)
#endif
            ERROR_CASE(EINTR)
            ERROR_CASE(EBADF)
            ERROR_CASE(EACCES)
            ERROR_CASE(EFAULT)
            ERROR_CASE(EINVAL)
            ERROR_CASE(EMFILE)
            ERROR_CASE(EWOULDBLOCK)
            ERROR_CASE(EINPROGRESS)
            ERROR_CASE(EALREADY)
            ERROR_CASE(ENOTSOCK)
            ERROR_CASE(EDESTADDRREQ)
            ERROR_CASE(EMSGSIZE)
            ERROR_CASE(EPROTOTYPE)
            ERROR_CASE(ENOPROTOOPT)
            ERROR_CASE(EPROTONOSUPPORT)
#if defined(__APPLE__) || defined(_WIN32)
            ERROR_CASE(EOPNOTSUPP)
#endif
            ERROR_CASE(EAFNOSUPPORT)
            ERROR_CASE(EADDRINUSE)
            ERROR_CASE(EADDRNOTAVAIL)
            ERROR_CASE(ENETDOWN)
            ERROR_CASE(ENETUNREACH)
            ERROR_CASE(ENETRESET)
            ERROR_CASE(ECONNABORTED)
            ERROR_CASE(ECONNRESET)
            ERROR_CASE(ENOBUFS)
            ERROR_CASE(EISCONN)
            ERROR_CASE(ENOTCONN)
            ERROR_CASE(ETIMEDOUT)
            ERROR_CASE(ECONNREFUSED)
            ERROR_CASE(ELOOP)
            ERROR_CASE(ENAMETOOLONG)
            ERROR_CASE(EHOSTUNREACH)
            ERROR_CASE(ENOTEMPTY)
        }
        *Libraries::Kernel::__Error() = ORBIS_NET_EINTERNAL;
        return -1;
    }
    // if it is 0 or positive return it as it is
    return retval;
}

static int ConvertLevels(int level) {
    switch (level) {
    case ORBIS_NET_SOL_SOCKET:
        return SOL_SOCKET;
    case ORBIS_NET_IPPROTO_IP:
        return IPPROTO_IP;
    case ORBIS_NET_IPPROTO_TCP:
        return IPPROTO_TCP;
    case ORBIS_NET_IPPROTO_IPV6:
        return IPPROTO_IPV6;
    }
    return -1;
}

static void convertOrbisNetSockaddrToPosix(const OrbisNetSockaddr* src, sockaddr* dst) {
    if (src == nullptr || dst == nullptr)
        return;
    memset(dst, 0, sizeof(sockaddr));
    const OrbisNetSockaddrIn* src_in = (const OrbisNetSockaddrIn*)src;
    sockaddr_in* dst_in = (sockaddr_in*)dst;
    dst_in->sin_family = src_in->sin_family;
    dst_in->sin_port = src_in->sin_port;
    memcpy(&dst_in->sin_addr, &src_in->sin_addr, 4);
}

static void convertPosixSockaddrToOrbis(sockaddr* src, OrbisNetSockaddr* dst) {
    if (src == nullptr || dst == nullptr)
        return;
    memset(dst, 0, sizeof(OrbisNetSockaddr));
    OrbisNetSockaddrIn* dst_in = (OrbisNetSockaddrIn*)dst;
    sockaddr_in* src_in = (sockaddr_in*)src;
    dst_in->sin_family = static_cast<unsigned char>(src_in->sin_family);
    dst_in->sin_port = src_in->sin_port;
    memcpy(&dst_in->sin_addr, &src_in->sin_addr, 4);
}

// show23-online-spike: in the Show 23 local service every socket stays on IPv4 loopback
// (ported from the emulator fork's host_net.cpp, commits 523d2739 and 9c46fff3).
static bool Show23Loopback(const sockaddr* addr) {
    return addr != nullptr && addr->sa_family == AF_INET &&
           (ntohl(reinterpret_cast<const sockaddr_in*>(addr)->sin_addr.s_addr) >> 24) == 127;
}

static bool Show23LoopbackPeer(net_socket s) {
    sockaddr_storage peer{};
    socklen_t len = sizeof(peer);
    return getpeername(s, reinterpret_cast<sockaddr*>(&peer), &len) == 0 &&
           Show23Loopback(reinterpret_cast<const sockaddr*>(&peer));
}

static int Show23Unreachable() {
    *Libraries::Kernel::__Error() = ORBIS_NET_ENETUNREACH;
    return -1;
}

// Head-to-head test: BB_SHOW23_NETLOG=1 notes datagram traffic (the first 300 calls, then every
// 500th) on stderr.
static void Show23NetNote(const char* op, net_socket s, int socket_type, const sockaddr* peer,
                          int len, int result, const void* = nullptr) {
    static const bool enabled = [] {
        const char* value = std::getenv("BB_SHOW23_NETLOG");
        return value != nullptr && value[0] == '1';
    }();
    if (!enabled || socket_type == ORBIS_NET_SOCK_STREAM ||
        socket_type == ORBIS_NET_SOCK_STREAM_P2P) {
        return;
    }
    static std::atomic<int> count{0};
    const int n = ++count;
    if (n > 300 && n % 500 != 0) {
        return;
    }
#ifdef _WIN32
    const int error = result < 0 ? WSAGetLastError() : 0;
#else
    const int error = result < 0 ? errno : 0;
#endif
    char text[INET_ADDRSTRLEN] = "-";
    int port = 0;
    if (peer != nullptr && peer->sa_family == AF_INET) {
        const auto* in = reinterpret_cast<const sockaddr_in*>(peer);
        inet_ntop(AF_INET, &in->sin_addr, text, sizeof(text));
        port = ntohs(in->sin_port);
    }
    std::fprintf(stderr, "Show23 net: %s socket %llu peer %s:%d len %d result %d error %d (#%d)\n",
                 op, static_cast<unsigned long long>(s), text, port, len, result, error, n);
#ifdef _WIN32
    WSASetLastError(error);
#endif
}

// Winsock can bind an unconnected datagram socket to the wildcard address implicitly.
static bool Show23LocalDatagramEndpoint(net_socket s) {
    int type{};
    socklen_t opt_len = sizeof(type);
    if (getsockopt(s, SOL_SOCKET, SO_TYPE, reinterpret_cast<char*>(&type), &opt_len) != 0) {
        return false;
    }
    if (type != SOCK_DGRAM) {
        return true;
    }
    sockaddr_in endpoint{};
    socklen_t len = sizeof(endpoint);
    const auto* raw = reinterpret_cast<const sockaddr*>(&endpoint);
    if (getsockname(s, reinterpret_cast<sockaddr*>(&endpoint), &len) == 0 && endpoint.sin_port) {
        return Show23Loopback(raw);
    }
    endpoint = {};
    endpoint.sin_family = AF_INET;
    endpoint.sin_addr.s_addr = Show23::InstanceAddress();
    if (::bind(s, raw, sizeof(endpoint)) == 0) {
        return true;
    }
    len = sizeof(endpoint);
    return getsockname(s, reinterpret_cast<sockaddr*>(&endpoint), &len) == 0 &&
           Show23Loopback(raw);
}

bool PosixSocket::IsValid() const {
#ifdef _WIN32
    return sock != INVALID_SOCKET;
#else
    return sock != -1;
#endif
}

int PosixSocket::Close() {
    std::scoped_lock lock{m_mutex};
#ifdef _WIN32
    auto out = closesocket(sock);
#else
    auto out = ::close(sock);
#endif
    return ConvertReturnErrorCode(out);
}

int PosixSocket::Bind(const OrbisNetSockaddr* addr, u32 addrlen) {
    std::scoped_lock lock{m_mutex};
    sockaddr addr2;
    convertOrbisNetSockaddrToPosix(addr, &addr2);
    if (Show23::VersusActive() && addr2.sa_family == AF_INET &&
        (socket_type == ORBIS_NET_SOCK_DGRAM)) {
        // --show23-versus: the direct mode's UDP socket (the game binds port 3450) is the only
        // one allowed to reach the peer; show23_versus.cpp says where it binds.
        auto* in = reinterpret_cast<sockaddr_in*>(&addr2);
        u32 native_addr{};
        u16 native_port{};
        const int versus = Show23::VersusBind(in->sin_addr.s_addr, in->sin_port, native_addr,
                                              native_port);
        if (versus < 0) {
            return Show23Unreachable();
        }
        if (versus > 0) {
            in->sin_addr.s_addr = native_addr;
            in->sin_port = native_port;
            const int result = ::bind(sock, &addr2, sizeof(sockaddr_in));
            show23_versus = result == 0;
#ifdef _WIN32
            if (result == 0) {
                // A datagram sent before the peer's socket exists (one copy sets up its leg
                // seconds before the other) would make the next receive fail with WSAECONNRESET
                // (the port-unreachable answer); the head-to-head socket ignores those instead.
                BOOL report = FALSE;
                DWORD returned = 0;
                WSAIoctl(sock, _WSAIOW(IOC_VENDOR, 12) /* SIO_UDP_CONNRESET */, &report,
                         sizeof(report), nullptr, 0, &returned, nullptr, nullptr);
            }
#endif
            if (result != 0) {
#ifdef _WIN32
                const int error = WSAGetLastError();
#else
                const int error = errno;
#endif
                std::printf("Show 23 versus: head-to-head bind failed (error %d)\n", error);
                std::fflush(stdout);
#ifdef _WIN32
                WSASetLastError(error);
#else
                errno = error;
#endif
            }
            return ConvertReturnErrorCode(result);
        }
    }
    if (Show23::LocalRequested() && !Show23Loopback(&addr2)) {
        auto* in = reinterpret_cast<sockaddr_in*>(&addr2);
        if (addr2.sa_family != AF_INET || in->sin_addr.s_addr != htonl(INADDR_ANY)) {
            return Show23Unreachable();
        }
        in->sin_addr.s_addr = Show23::InstanceAddress(); // wildcard binds become loopback binds
    } else if (Show23::LocalRequested() &&
               reinterpret_cast<sockaddr_in*>(&addr2)->sin_addr.s_addr == htonl(INADDR_LOOPBACK)) {
        // A second copy on one PC keeps its own address for the game's fixed ports.
        reinterpret_cast<sockaddr_in*>(&addr2)->sin_addr.s_addr = Show23::InstanceAddress();
    }
    return ConvertReturnErrorCode(::bind(sock, &addr2, sizeof(sockaddr_in)));
}

int PosixSocket::Listen(int backlog) {
    std::scoped_lock lock{m_mutex};
    if (Show23::LocalRequested()) {
        sockaddr_storage bound{};
        socklen_t len = sizeof(bound);
        if (getsockname(sock, reinterpret_cast<sockaddr*>(&bound), &len) != 0 ||
            !Show23Loopback(reinterpret_cast<const sockaddr*>(&bound))) {
            return Show23Unreachable();
        }
    }
    return ConvertReturnErrorCode(::listen(sock, backlog));
}

static int convertOrbisFlagsToPosix(int sock_type, int sce_flags) {
    int posix_flags = 0;

    if (sce_flags & ORBIS_NET_MSG_PEEK)
        posix_flags |= MSG_PEEK;
#ifndef _WIN32
    if (sce_flags & ORBIS_NET_MSG_DONTWAIT)
        posix_flags |= MSG_DONTWAIT;
#endif
    // MSG_WAITALL is only valid for stream sockets
    if ((sce_flags & ORBIS_NET_MSG_WAITALL) &&
        ((sock_type == ORBIS_NET_SOCK_STREAM) || (sock_type == ORBIS_NET_SOCK_STREAM_P2P)))
        posix_flags |= MSG_WAITALL;

    return posix_flags;
}

// On Windows, MSG_DONTWAIT is not handled natively by recv/send.
// This function uses select() with zero timeout to simulate non-blocking behavior.
static int socket_is_ready(net_socket sock, bool is_read = true) {
    fd_set fds{};
    FD_ZERO(&fds);
    FD_SET(sock, &fds);
    timeval timeout{0, 0};
    // A Windows SOCKET is pointer-sized and select() ignores nfds there.
#ifdef _WIN32
    const int nfds = 0;
#else
    const int nfds = sock + 1;
#endif
    int res = select(nfds, is_read ? &fds : nullptr, is_read ? nullptr : &fds, nullptr, &timeout);
    if (res == 0) {
        *Libraries::Kernel::__Error() = ORBIS_NET_EWOULDBLOCK;
        return -1;
    } else if (res < 0) {
        return ConvertReturnErrorCode(res);
    }
    return res;
}

// --show23-versus, the head-to-head socket's sends: only to the peer (show23_versus.cpp).
// `to` is the guest's destination; `wire` gets the real one.
static bool Show23VersusTo(const sockaddr* to, const void* data, int len, sockaddr_in& wire) {
    if (to == nullptr || to->sa_family != AF_INET) {
        Show23::VersusRefused("a send without an IPv4 destination");
        return false;
    }
    const auto* in = reinterpret_cast<const sockaddr_in*>(to);
    u32 address{};
    u16 port{};
    if (!Show23::VersusOutbound(in->sin_addr.s_addr, in->sin_port, data, len, address, port)) {
        return false;
    }
    wire = {};
    wire.sin_family = AF_INET;
    wire.sin_addr.s_addr = address;
    wire.sin_port = port;
    return true;
}

static int Show23SetWouldBlock() {
#ifdef _WIN32
    WSASetLastError(WSAEWOULDBLOCK);
#else
    errno = EWOULDBLOCK;
#endif
    return -1;
}

// --show23-versus, the head-to-head socket's receives: reads datagrams until one from the peer
// arrives; the others are dropped (counted) before the game sees them. Returns what recvfrom
// returns (errors left in the socket error for ConvertReturnErrorCode); `from` is the sender
// as the game should see it.
static int Show23VersusReceive(net_socket sock, int socket_type, char* buf, int len,
                               int posix_flags, bool dont_wait, sockaddr_in& from) {
    for (;;) {
        sockaddr_in source{};
        socklen_t source_len = sizeof(source);
        int res = ::recvfrom(sock, buf, len, posix_flags, reinterpret_cast<sockaddr*>(&source),
                             &source_len);
#ifdef _WIN32
        const bool too_long = res < 0 && WSAGetLastError() == WSAEMSGSIZE;
#else
        const bool too_long = false;
#endif
        if (res < 0 && !too_long) {
            return res;
        }
        const int got = too_long ? len : res;
        u32 address = source.sin_addr.s_addr;
        u16 port = source.sin_port;
        if (source.sin_family == AF_INET && Show23::VersusInbound(address, port, buf, got)) {
            from = source;
            from.sin_addr.s_addr = address;
            from.sin_port = port;
#ifdef _WIN32
            if (too_long) {
                WSASetLastError(WSAEMSGSIZE);
            }
#endif
            return res;
        }
        Show23NetNote("dropped", sock, socket_type, reinterpret_cast<const sockaddr*>(&source),
                      len, got, buf);
        if (posix_flags & MSG_PEEK) {
            char discard[1];
            ::recvfrom(sock, discard, sizeof(discard), 0, nullptr, nullptr);
        }
        if (dont_wait && socket_is_ready(sock, true) <= 0) {
            return Show23SetWouldBlock();
        }
    }
}

int PosixSocket::SendMessage(const OrbisNetMsghdr* msg, int flags) {
    std::scoped_lock lock{m_mutex};
    sockaddr_in versus_to{};
    if (show23_versus) {
        if (socket_type != ORBIS_NET_SOCK_DGRAM || msg == nullptr) {
            Show23::VersusRefused("a non-datagram send");
            return Show23Unreachable();
        }
        sockaddr to{};
        if (msg->msg_name != nullptr) {
            convertOrbisNetSockaddrToPosix(static_cast<const OrbisNetSockaddr*>(msg->msg_name), &to);
        }
        std::vector<char> packet;
        for (int i = 0; i < msg->msg_iovlen; ++i) {
            const char* base = static_cast<const char*>(msg->msg_iov[i].iov_base);
            packet.insert(packet.end(), base, base + msg->msg_iov[i].iov_len);
        }
        if (!Show23VersusTo(msg->msg_name != nullptr ? &to : nullptr, packet.data(),
                            static_cast<int>(packet.size()), versus_to)) {
            return Show23Unreachable();
        }
    } else if (Show23::LocalRequested()) {
        sockaddr to{};
        if (msg != nullptr && msg->msg_name != nullptr) {
            convertOrbisNetSockaddrToPosix(static_cast<const OrbisNetSockaddr*>(msg->msg_name), &to);
        }
        if (!(msg != nullptr && msg->msg_name != nullptr ? Show23Loopback(&to)
                                                         : Show23LoopbackPeer(sock)) ||
            !Show23LocalDatagramEndpoint(sock)) {
            return Show23Unreachable();
        }
    }

#ifdef _WIN32
    int totalSent = 0;
    bool waitAll = (flags & ORBIS_NET_MSG_WAITALL) != 0;
    bool dontWait = (flags & ORBIS_NET_MSG_DONTWAIT) != 0;

    // stream socket with multiple buffers
    bool use_wsamsg =
        (socket_type == ORBIS_NET_SOCK_STREAM || socket_type == ORBIS_NET_SOCK_STREAM_P2P) &&
        msg->msg_iovlen > 1;

    if (socket_type != ORBIS_NET_SOCK_STREAM && socket_type != ORBIS_NET_SOCK_STREAM_P2P) {
        // A datagram is one packet: gather the buffers and send them to the named peer. The
        // loop below sends each buffer on its own and ignores msg_name.
        if (dontWait) {
            int ready = socket_is_ready(sock, false);
            if (ready <= 0)
                return ready;
        }
        std::vector<char> packet;
        for (int i = 0; i < msg->msg_iovlen; ++i) {
            const char* base = static_cast<const char*>(msg->msg_iov[i].iov_base);
            packet.insert(packet.end(), base, base + msg->msg_iov[i].iov_len);
        }
        int sent;
        sockaddr addr{};
        if (show23_versus) {
            std::memcpy(&addr, &versus_to, sizeof(versus_to)); // the peer's real address
        } else if (msg->msg_name != nullptr) {
            convertOrbisNetSockaddrToPosix(static_cast<const OrbisNetSockaddr*>(msg->msg_name),
                                           &addr);
        }
        const bool named = show23_versus || msg->msg_name != nullptr;
        if (named) {
            sent = ::sendto(sock, packet.data(), static_cast<int>(packet.size()), 0, &addr,
                            sizeof(sockaddr_in));
        } else {
            sent = ::send(sock, packet.data(), static_cast<int>(packet.size()), 0);
        }
        if (show23_versus && sent == static_cast<int>(packet.size())) {
            Show23::VersusSent();
        }
        Show23NetNote("sendmsg", sock, socket_type, named ? &addr : nullptr,
                      static_cast<int>(packet.size()), sent, packet.data());
        return ConvertReturnErrorCode(sent);
    }

    for (int i = 0; i < msg->msg_iovlen; ++i) {
        char* buf = (char*)msg->msg_iov[i].iov_base;
        size_t remaining = msg->msg_iov[i].iov_len;

        while (remaining > 0) {
            if (dontWait) {
                int ready = socket_is_ready(sock, false);
                if (ready <= 0)
                    return ready;
            }

            int sent = 0;
            if (use_wsamsg) {
                // only call WSASendMsg if we have multiple buffers
                LPFN_WSASENDMSG wsasendmsg = nullptr;
                GUID guid = WSAID_WSASENDMSG;
                DWORD bytes = 0;
                if (WSAIoctl(sock, SIO_GET_EXTENSION_FUNCTION_POINTER, &guid, sizeof(guid),
                             &wsasendmsg, sizeof(wsasendmsg), &bytes, nullptr, nullptr) != 0) {
                    // fallback to send()
                    sent = ::send(sock, buf, remaining, 0);
                    if (sent == SOCKET_ERROR)
                        return ConvertReturnErrorCode(sent);
                } else {
                    DWORD bytesSent = 0;
                    int res = wsasendmsg(
                        sock, reinterpret_cast<LPWSAMSG>(const_cast<OrbisNetMsghdr*>(msg)), 0,
                        &bytesSent, nullptr, nullptr);
                    if (res == SOCKET_ERROR)
                        return ConvertReturnErrorCode(res);
                    sent = bytesSent;
                }
            } else {
                sent = ::send(sock, buf, remaining, 0);
                if (sent == SOCKET_ERROR)
                    return ConvertReturnErrorCode(sent);
            }

            totalSent += sent;
            remaining -= sent;
            buf += sent;

            if (!waitAll)
                break;
        }
    }

    return totalSent;

#else
    int native_flags = convertOrbisFlagsToPosix(socket_type, flags);
    int res = sendmsg(sock, reinterpret_cast<const msghdr*>(msg), native_flags);
    return ConvertReturnErrorCode(res);
#endif
}

int PosixSocket::SendPacket(const void* msg, u32 len, int flags, const OrbisNetSockaddr* to,
                            u32 tolen) {
    std::scoped_lock lock{m_mutex};
    int res = 0;
#ifdef _WIN32
    if (flags & ORBIS_NET_MSG_DONTWAIT) {
        res = socket_is_ready(sock, false);
        if (res <= 0)
            return res;
    }
#endif
    const auto posix_flags = convertOrbisFlagsToPosix(socket_type, flags);
    sockaddr_in versus_to{};
    if (show23_versus) {
        sockaddr dest{};
        if (to != nullptr) {
            convertOrbisNetSockaddrToPosix(to, &dest);
        }
        if (!Show23VersusTo(to != nullptr ? &dest : nullptr, msg, static_cast<int>(len),
                            versus_to)) {
            return Show23Unreachable();
        }
    } else if (Show23::LocalRequested()) {
        sockaddr dest{};
        convertOrbisNetSockaddrToPosix(to, &dest);
        if (!(to != nullptr ? Show23Loopback(&dest) : Show23LoopbackPeer(sock)) ||
            !Show23LocalDatagramEndpoint(sock)) {
            return Show23Unreachable();
        }
    }
    // The head-to-head socket always names its destination: the peer's real address.
    const bool named = show23_versus || to != nullptr;
    const auto destination = [&](sockaddr& addr) {
        if (show23_versus) {
            std::memcpy(&addr, &versus_to, sizeof(versus_to));
        } else if (to != nullptr) {
            convertOrbisNetSockaddrToPosix(to, &addr);
        }
    };
    const int destination_len = show23_versus ? static_cast<int>(sizeof(sockaddr_in))
                                              : static_cast<int>(tolen);
    if (!named) {
        res = send(sock, (const char*)msg, len, posix_flags);
        Show23NetNote("send", sock, socket_type, nullptr, static_cast<int>(len), res, msg);
    } else {
        sockaddr addr{};
        destination(addr);
        res = sendto(sock, (const char*)msg, len, posix_flags, &addr, destination_len);
        Show23NetNote("sendto", sock, socket_type, &addr, static_cast<int>(len), res, msg);
    }
    if (show23_versus && res == static_cast<int>(len)) {
        Show23::VersusSent();
    }
    return ConvertReturnErrorCode(res);
}

int PosixSocket::ReceiveMessage(OrbisNetMsghdr* msg, int flags) {
    std::scoped_lock lock{receive_mutex};

#ifdef _WIN32
    int totalReceived = 0;
    bool waitAll = (flags & ORBIS_NET_MSG_WAITALL) != 0;
    bool dontWait = (flags & ORBIS_NET_MSG_DONTWAIT) != 0;

    // stream socket with multiple buffers
    bool use_wsarecvmsg =
        (socket_type == ORBIS_NET_SOCK_STREAM || socket_type == ORBIS_NET_SOCK_STREAM_P2P) &&
        msg->msg_iovlen > 1;

    if (socket_type != ORBIS_NET_SOCK_STREAM && socket_type != ORBIS_NET_SOCK_STREAM_P2P) {
        // A datagram is one packet: read it whole, spread it over the buffers and report the
        // sender. The loop below reads one packet per buffer and leaves msg_name unset.
        if (dontWait) {
            int ready = socket_is_ready(sock, true);
            if (ready <= 0)
                return ready;
        }
        size_t room = 0;
        for (int i = 0; i < msg->msg_iovlen; ++i) {
            room += msg->msg_iov[i].iov_len;
        }
        std::vector<char> packet(room ? room : 1);
        sockaddr addr{};
        socklen_t addrlen = sizeof(addr);
        int received;
        if (show23_versus) {
            sockaddr_in from{};
            received = Show23VersusReceive(sock, socket_type, packet.data(),
                                           static_cast<int>(packet.size()), 0, dontWait, from);
            std::memcpy(&addr, &from, sizeof(from));
        } else {
            received = ::recvfrom(sock, packet.data(), static_cast<int>(packet.size()), 0, &addr,
                                  &addrlen);
        }
        Show23NetNote("recvmsg", sock, socket_type, received >= 0 ? &addr : nullptr,
                      static_cast<int>(packet.size()), received, packet.data());
        if (received == SOCKET_ERROR) {
            if (WSAGetLastError() != WSAEMSGSIZE)
                return ConvertReturnErrorCode(received);
            received = static_cast<int>(packet.size()); // the packet was longer than the buffers
        }
        size_t offset = 0;
        for (int i = 0; i < msg->msg_iovlen && offset < static_cast<size_t>(received); ++i) {
            const size_t part =
                std::min<size_t>(msg->msg_iov[i].iov_len, static_cast<size_t>(received) - offset);
            std::memcpy(msg->msg_iov[i].iov_base, packet.data() + offset, part);
            offset += part;
        }
        if (msg->msg_name != nullptr && msg->msg_namelen >= sizeof(OrbisNetSockaddrIn)) {
            convertPosixSockaddrToOrbis(&addr, static_cast<OrbisNetSockaddr*>(msg->msg_name));
            msg->msg_namelen = sizeof(OrbisNetSockaddrIn);
        }
        return received;
    }

    for (int i = 0; i < msg->msg_iovlen; ++i) {
        char* buf = (char*)msg->msg_iov[i].iov_base;
        size_t remaining = msg->msg_iov[i].iov_len;

        while (remaining > 0) {
            // emulate DONTWAIT
            if (dontWait) {
                int ready = socket_is_ready(sock, true);
                if (ready <= 0)
                    return ready; // returns ORBIS_NET_ERROR_EWOULDBLOCK or error
            }

            int received = 0;
            if (use_wsarecvmsg) {
                // only call WSARecvMsg if multiple buffers + stream
                LPFN_WSARECVMSG wsarecvmsg = nullptr;
                GUID guid = WSAID_WSARECVMSG;
                DWORD bytes = 0;
                if (WSAIoctl(sock, SIO_GET_EXTENSION_FUNCTION_POINTER, &guid, sizeof(guid),
                             &wsarecvmsg, sizeof(wsarecvmsg), &bytes, nullptr, nullptr) != 0) {
                    // fallback to recv()
                    received = ::recv(sock, buf, remaining, 0);
                    if (received == SOCKET_ERROR)
                        return ConvertReturnErrorCode(received);
                } else {
                    DWORD bytesReceived = 0;
                    int res = wsarecvmsg(sock, reinterpret_cast<LPWSAMSG>(msg), &bytesReceived,
                                         nullptr, nullptr);
                    if (res == SOCKET_ERROR)
                        return ConvertReturnErrorCode(res);
                    received = bytesReceived;
                }
            } else {
                // fallback to recv() for UDP or single-buffer
                received = ::recv(sock, buf, remaining, 0);
                if (received == SOCKET_ERROR)
                    return ConvertReturnErrorCode(received);
            }

            totalReceived += received;
            remaining -= received;
            buf += received;

            // stop after first receive if WAITALL is not set
            if (!waitAll)
                break;
        }
    }

    return totalReceived;

#else
    int native_flags = convertOrbisFlagsToPosix(socket_type, flags);
    int res = recvmsg(sock, reinterpret_cast<msghdr*>(msg), native_flags);
    return ConvertReturnErrorCode(res);
#endif
}

int PosixSocket::ReceivePacket(void* buf, u32 len, int flags, OrbisNetSockaddr* from,
                               u32* fromlen) {
    std::scoped_lock lock{receive_mutex};
    int res = 0;
#ifdef _WIN32
    if (flags & ORBIS_NET_MSG_DONTWAIT) {
        res = socket_is_ready(sock);
        if (res <= 0)
            return res;
    }
#endif
    const auto posix_flags = convertOrbisFlagsToPosix(socket_type, flags);
    if (show23_versus) {
        sockaddr_in source{};
        res = Show23VersusReceive(sock, socket_type, static_cast<char*>(buf), static_cast<int>(len),
                                  posix_flags, (flags & ORBIS_NET_MSG_DONTWAIT) != 0, source);
        Show23NetNote(from != nullptr ? "recvfrom" : "recv", sock, socket_type,
                      res >= 0 ? reinterpret_cast<const sockaddr*>(&source) : nullptr,
                      static_cast<int>(len), res, buf);
        if (res > 0 && from != nullptr) {
            convertPosixSockaddrToOrbis(reinterpret_cast<sockaddr*>(&source), from);
            if (fromlen != nullptr) {
                *fromlen = sizeof(OrbisNetSockaddrIn);
            }
        }
        return ConvertReturnErrorCode(res);
    }
    if (Show23::LocalRequested() && !Show23LocalDatagramEndpoint(sock)) {
        return Show23Unreachable();
    }
    if (from == nullptr) {
        res = recv(sock, (char*)buf, len, posix_flags);
        Show23NetNote("recv", sock, socket_type, nullptr, static_cast<int>(len), res, buf);
    } else {
        sockaddr addr{};
        socklen_t addrlen = sizeof(addr);
        res = recvfrom(sock, (char*)buf, len, posix_flags, &addr,
                       (fromlen && *fromlen <= sizeof(addr) ? (socklen_t*)fromlen : &addrlen));
        Show23NetNote("recvfrom", sock, socket_type, res >= 0 ? &addr : nullptr,
                      static_cast<int>(len), res, buf);
        if (res > 0)
            convertPosixSockaddrToOrbis(&addr, from);
    }

    return ConvertReturnErrorCode(res);
}

SocketPtr PosixSocket::Accept(OrbisNetSockaddr* addr, u32* addrlen) {
    std::scoped_lock lock{m_mutex};
    sockaddr addr2;
    socklen_t len = sizeof(addr2);
    net_socket new_socket = ::accept(sock, &addr2, &len);
#ifdef _WIN32
    if (new_socket != INVALID_SOCKET) {
#else
    if (new_socket >= 0) {
#endif
        if (Show23::LocalRequested() && !Show23LoopbackPeer(new_socket)) {
#ifdef _WIN32
            closesocket(new_socket);
#else
            ::close(new_socket);
#endif
            Show23Unreachable();
            return nullptr;
        }
        if (addr && addrlen) {
            convertPosixSockaddrToOrbis(&addr2, addr);
            *addrlen = sizeof(OrbisNetSockaddrIn);
        }
        return std::make_shared<PosixSocket>(new_socket);
    }
    ConvertReturnErrorCode(new_socket);
    return nullptr;
}

int PosixSocket::Connect(const OrbisNetSockaddr* addr, u32 namelen) {
    std::scoped_lock lock{m_mutex};
    sockaddr addr2;
    convertOrbisNetSockaddrToPosix(addr, &addr2);
    if (show23_versus) {
        // The game's direct mode names the peer on every send; a connected head-to-head
        // socket would bypass the per-datagram check.
        Show23::VersusRefused("connect");
        return Show23Unreachable();
    }
    if (Show23::LocalRequested() && !Show23Loopback(&addr2)) {
        LOG_INFO(Lib_Net, "Show 23 local: connect outside loopback refused");
        return Show23Unreachable();
    }
    int result = ::connect(sock, &addr2, sizeof(sockaddr_in));
#ifdef _WIN32
    // Winsock returns EWOULDBLOCK where real hardware returns EINPROGRESS
    // Step in here on errors to address this.
    if (result == -1) {
        if (WSAGetLastError() == WSAEWOULDBLOCK) {
            WSASetLastError(WSAEINPROGRESS);
        }
    }
#endif
    LOG_DEBUG(Lib_Net, "raw connect result = {}, errno = {}", result,
              result == -1 ? Common::GetLastErrorMsg() : "none");
    return ConvertReturnErrorCode(result);
}

int PosixSocket::GetSocketAddress(OrbisNetSockaddr* name, u32* namelen) {
    std::scoped_lock lock{m_mutex};
    sockaddr addr;
    convertOrbisNetSockaddrToPosix(name, &addr);
    if (name != nullptr) {
        *namelen = sizeof(sockaddr_in);
    }
    int res = getsockname(sock, &addr, (socklen_t*)namelen);
    if (res >= 0 && show23_versus && addr.sa_family == AF_INET) {
        // The game bound its fixed port; --show23-versus-port may have moved it on the wire.
        reinterpret_cast<sockaddr_in*>(&addr)->sin_port = htons(3450);
    }
    if (res >= 0) {
        convertPosixSockaddrToOrbis(&addr, name);
        *namelen = sizeof(OrbisNetSockaddrIn);
    }
    return ConvertReturnErrorCode(res);
}

#define CASE_SETSOCKOPT(opt)                                                                       \
    case ORBIS_NET_##opt:                                                                          \
        return ConvertReturnErrorCode(                                                             \
            setsockopt(sock, native_level, opt, (const char*)optval, optlen))

#define CASE_SETSOCKOPT_VALUE(opt, value)                                                          \
    case opt:                                                                                      \
        if (optlen != sizeof(*value)) {                                                            \
            *Libraries::Kernel::__Error() = ORBIS_NET_EFAULT;                                      \
            return -1;                                                                             \
        }                                                                                          \
        memcpy(value, optval, optlen);                                                             \
        return 0

int PosixSocket::SetSocketOptions(int level, int optname, const void* optval, u32 optlen) {
    std::scoped_lock lock{m_mutex};
    s32 native_level = ConvertLevels(level);
    ::linger native_linger;
    if (native_level == SOL_SOCKET) {
        switch (optname) {
            CASE_SETSOCKOPT(SO_REUSEADDR);
            CASE_SETSOCKOPT(SO_KEEPALIVE);
            CASE_SETSOCKOPT(SO_BROADCAST);
            CASE_SETSOCKOPT(SO_SNDBUF);
            CASE_SETSOCKOPT(SO_RCVBUF);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_SO_CONNECTTIMEO, &sockopt_so_connecttimeo);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_SO_REUSEPORT, &sockopt_so_reuseport);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_SO_USECRYPTO, &sockopt_so_usecrypto);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_SO_USESIGNATURE, &sockopt_so_usesignature);
        case ORBIS_NET_SO_SNDTIMEO:
        case ORBIS_NET_SO_RCVTIMEO: {
            if (optlen != sizeof(int)) {
                *Libraries::Kernel::__Error() = ORBIS_NET_ERROR_EFAULT;
                return -1;
            }
            std::vector<char> val;
            const auto optname_nat = (optname == ORBIS_NET_SO_SNDTIMEO) ? SO_SNDTIMEO : SO_RCVTIMEO;
            int timeout_us = *(const int*)optval;
#ifdef _WIN32
            DWORD timeout = timeout_us / 1000;
#else
            timeval timeout{.tv_sec = timeout_us / 1000000, .tv_usec = timeout_us % 1000000};
#endif
            val.insert(val.end(), (char*)&timeout, (char*)&timeout + sizeof(timeout));
            optlen = sizeof(timeout);
            return ConvertReturnErrorCode(
                setsockopt(sock, native_level, optname_nat, val.data(), optlen));
        }
        case ORBIS_NET_SO_ONESBCAST: {

            if (optlen != sizeof(sockopt_so_onesbcast)) {
                *Libraries::Kernel::__Error() = ORBIS_NET_ERROR_EFAULT;
                return -1;
            }
            memcpy(&sockopt_so_onesbcast, optval, optlen);
            return ConvertReturnErrorCode(
                setsockopt(sock, native_level, SO_BROADCAST, (const char*)optval, optlen));
        }
        case ORBIS_NET_SO_TYPE:
        case ORBIS_NET_SO_ERROR: {
            *Libraries::Kernel::__Error() = ORBIS_NET_ENOPROTOOPT;
            return -1;
        }
        case ORBIS_NET_SO_LINGER: {
            if (socket_type != ORBIS_NET_SOCK_STREAM) {
                *Libraries::Kernel::__Error() = ORBIS_NET_EPROCUNAVAIL;
                return -1;
            }
            if (optlen < sizeof(OrbisNetLinger)) {
                LOG_ERROR(Lib_Net, "size missmatched! optlen = {} OrbisNetLinger={}", optlen,
                          sizeof(OrbisNetLinger));
                *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
                return -1;
            }

            const void* native_val = &native_linger;
            u32 native_len = sizeof(native_linger);
            native_linger.l_onoff = reinterpret_cast<const OrbisNetLinger*>(optval)->l_onoff;
            native_linger.l_linger = reinterpret_cast<const OrbisNetLinger*>(optval)->l_linger;
            return ConvertReturnErrorCode(
                setsockopt(sock, native_level, SO_LINGER, (const char*)native_val, native_len));
        }

        case ORBIS_NET_SO_NAME:
            *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
            return -1; // don't support set for name
        case ORBIS_NET_SO_NBIO: {
            if (optlen < sizeof(sockopt_so_nbio)) {
                *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
                return -1;
            } else {
                memcpy(&sockopt_so_nbio, optval, sizeof(sockopt_so_nbio));
            }
#ifdef _WIN32
            static_assert(sizeof(u_long) == sizeof(sockopt_so_nbio),
                          "type used for ioctlsocket value does not have the expected size");
            return ConvertReturnErrorCode(ioctlsocket(sock, FIONBIO, (u_long*)&sockopt_so_nbio));
#else
            return ConvertReturnErrorCode(ioctl(sock, FIONBIO, &sockopt_so_nbio));
#endif
        }
        case ORBIS_NET_SO_ACCEPTTIMEO:
            LOG_ERROR(Lib_Net, "Unhandled option ORBIS_NET_SO_ACCEPTTIMEO");
            return ORBIS_OK;
        }
    } else if (native_level == IPPROTO_IP) {
        switch (optname) {
            // CASE_SETSOCKOPT(IP_HDRINCL);
            CASE_SETSOCKOPT(IP_TOS);
            CASE_SETSOCKOPT(IP_TTL);
            CASE_SETSOCKOPT(IP_MULTICAST_IF);
            CASE_SETSOCKOPT(IP_MULTICAST_TTL);
            CASE_SETSOCKOPT(IP_MULTICAST_LOOP);
            CASE_SETSOCKOPT(IP_ADD_MEMBERSHIP);
            CASE_SETSOCKOPT(IP_DROP_MEMBERSHIP);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_IP_TTLCHK, &sockopt_ip_ttlchk);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_IP_MAXTTL, &sockopt_ip_maxttl);
        case ORBIS_NET_IP_HDRINCL: {
            if (socket_type != ORBIS_NET_SOCK_RAW) {
                *Libraries::Kernel::__Error() = ORBIS_NET_EPROCUNAVAIL;
                return -1;
            }
            return ConvertReturnErrorCode(
                setsockopt(sock, native_level, optname, (const char*)optval, optlen));
        }
        }
    } else if (native_level == IPPROTO_TCP) {
        switch (optname) {
            CASE_SETSOCKOPT(TCP_NODELAY);
            CASE_SETSOCKOPT(TCP_MAXSEG);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_TCP_MSS_TO_ADVERTISE, &sockopt_tcp_mss_to_advertise);
        }
    }

    UNREACHABLE_MSG("Unknown level ={} optname ={}", level, optname);
    return 0;
}

#define CASE_GETSOCKOPT(opt)                                                                       \
    case ORBIS_NET_##opt: {                                                                        \
        socklen_t optlen_temp = *optlen;                                                           \
        auto retval = ConvertReturnErrorCode(                                                      \
            getsockopt(sock, native_level, opt, (char*)optval, &optlen_temp));                     \
        *optlen = optlen_temp;                                                                     \
        return retval;                                                                             \
    }
#define CASE_GETSOCKOPT_VALUE(opt, value)                                                          \
    case opt:                                                                                      \
        if (*optlen < sizeof(value)) {                                                             \
            *optlen = sizeof(value);                                                               \
            *Libraries::Kernel::__Error() = ORBIS_NET_EFAULT;                                      \
            return -1;                                                                             \
        }                                                                                          \
        *optlen = sizeof(value);                                                                   \
        *(decltype(value)*)optval = value;                                                         \
        return 0;

int PosixSocket::GetSocketOptions(int level, int optname, void* optval, u32* optlen) {
    std::scoped_lock lock{m_mutex};
    s32 native_level = ConvertLevels(level);
    if (native_level == SOL_SOCKET) {
        switch (optname) {
            CASE_GETSOCKOPT(SO_REUSEADDR);
            CASE_GETSOCKOPT(SO_KEEPALIVE);
            CASE_GETSOCKOPT(SO_BROADCAST);
            CASE_GETSOCKOPT(SO_LINGER);
            CASE_GETSOCKOPT(SO_SNDBUF);
            CASE_GETSOCKOPT(SO_RCVBUF);
            CASE_GETSOCKOPT(SO_SNDTIMEO);
            CASE_GETSOCKOPT(SO_RCVTIMEO);
            CASE_GETSOCKOPT(SO_ERROR);
            CASE_GETSOCKOPT(SO_TYPE);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_NBIO, sockopt_so_nbio);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_CONNECTTIMEO, sockopt_so_connecttimeo);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_REUSEPORT, sockopt_so_reuseport);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_ONESBCAST, sockopt_so_onesbcast);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_USECRYPTO, sockopt_so_usecrypto);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_USESIGNATURE, sockopt_so_usesignature);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_NAME,
                                  (char)0); // writes an empty string to the output buffer
        case ORBIS_NET_SO_ERROR_EX: {
            socklen_t optlen_temp = *optlen;
            auto retval = ConvertReturnErrorCode(
                getsockopt(sock, level, SO_ERROR, (char*)optval, &optlen_temp));
            *optlen = optlen_temp;
            if (retval < 0) {
                s32 r = *Libraries::Kernel::__Error();
                *Libraries::Kernel::__Error() = 0;
                return r;
            }
            return retval;
        }
        }
    } else if (native_level == IPPROTO_IP) {
        switch (optname) {
            CASE_GETSOCKOPT(IP_HDRINCL);
            CASE_GETSOCKOPT(IP_TOS);
            CASE_GETSOCKOPT(IP_TTL);
            CASE_GETSOCKOPT(IP_MULTICAST_IF);
            CASE_GETSOCKOPT(IP_MULTICAST_TTL);
            CASE_GETSOCKOPT(IP_MULTICAST_LOOP);
            CASE_GETSOCKOPT(IP_ADD_MEMBERSHIP);
            CASE_GETSOCKOPT(IP_DROP_MEMBERSHIP);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_IP_TTLCHK, sockopt_ip_ttlchk);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_IP_MAXTTL, sockopt_ip_maxttl);
        }
    } else if (native_level == IPPROTO_TCP) {
        switch (optname) {
            CASE_GETSOCKOPT(TCP_NODELAY);
            CASE_GETSOCKOPT(TCP_MAXSEG);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_TCP_MSS_TO_ADVERTISE, sockopt_tcp_mss_to_advertise);
        }
    }
    UNREACHABLE_MSG("Unknown level ={} optname ={}", level, optname);
    return 0;
}

int PosixSocket::GetPeerName(OrbisNetSockaddr* name, u32* namelen) {
    std::scoped_lock lock{m_mutex};

    sockaddr addr;
    convertOrbisNetSockaddrToPosix(name, &addr);
    if (name != nullptr) {
        *namelen = sizeof(sockaddr_in);
    }
    int res = ::getpeername(sock, &addr, (socklen_t*)namelen);
    if (res >= 0) {
        convertPosixSockaddrToOrbis(&addr, name);
        *namelen = sizeof(OrbisNetSockaddrIn);
    }
    return ConvertReturnErrorCode(res);
}

int PosixSocket::fstat(Libraries::Kernel::OrbisKernelStat* sb) {
#ifdef _WIN32
    LOG_ERROR(Lib_Net, "(STUBBED) called");
    sb->st_mode = 0000777u | 0140000u;
    return 0;
#else
    struct stat st{};
    int result = ::fstat(sock, &st);
    sb->st_mode = 0000777u | 0140000u;
    sb->st_size = st.st_size;
    sb->st_blocks = st.st_blocks;
    sb->st_blksize = st.st_blksize;
    // sb->st_flags = st.st_flags;
    return ConvertReturnErrorCode(result);
#endif
}

} // namespace Libraries::Net