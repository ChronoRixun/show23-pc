// SPDX-License-Identifier: GPL-2.0-or-later
#include "shadnet/client.h"
#include "core/emulator_settings.h"

#include <cassert>
#include <cstdio>
#include <string_view>

extern "C" int show23_local_request(const char* ca_path);

int main(int argc, char** argv) {
    using namespace ShadNet;
    // Validate lengths without allocating or contacting a network service.
    assert(!PacketPayloadSize(0xffffffffu));
    assert(!PacketPayloadSize(0));
    assert(!PacketPayloadSize(SHAD_HEADER_SIZE - 1));
    assert(!PacketPayloadSize(SHAD_MAX_PACKET_SIZE + 1));
    assert(PacketPayloadSize(SHAD_HEADER_SIZE) == 0);
    assert(PacketPayloadSize(SHAD_HEADER_SIZE + 4) == 4);
    assert(PacketPayloadSize(SHAD_MAX_PACKET_SIZE) == SHAD_MAX_PACKET_SIZE - SHAD_HEADER_SIZE);

    // Startup only needs a regular file here. This test never enters the guest or loads a CA.
    assert(argc == 2 || argc == 3);
    assert(!Show23::LocalRequested());
    assert(EmulatorSettings.IsShadNetEnabled()); // BB_ONLINE=1 in the test environment.
    assert(show23_local_request(argv[1]) == 0);
    assert(Show23::LocalRequested());
    assert(EmulatorSettings.IsConnectedToNetwork());
    assert(!EmulatorSettings.IsShadNetEnabled());
    if (argc == 3) {
        assert(Show23::InstanceAddressText() == std::string_view{argv[2]});
        for (const auto host : {"localhost", "PRODUCTION.MLB.MLBTHESHOW.NET.",
                                "production.mlb23.mlbtheshow.net"}) {
            u32 address{};
            if (!Show23::ResolveLoopback(host, address) || address != Show23::InstanceAddress()) {
                std::fprintf(stderr, "%s did not resolve to instance %s\n", host, argv[2]);
                return 1;
            }
        }
        u32 literal{};
        assert(Show23::ResolveLoopback("127.0.0.3", literal));
        assert(literal != Show23::InstanceAddress());
        assert(!Show23::ResolveLoopback("192.168.1.1", literal));
    }
    std::puts("Show 23 shadNet: 7 packet bounds and local-mode isolation passed");
}
