// SPDX-License-Identifier: GPL-2.0-or-later
#include "core/show23.h"

#include <charconv>
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace Show23 {
u64 AccountId() {
    static const u64 id = []() -> u64 {
        const char* text = std::getenv("BB_LOCAL_ACCOUNT_ID");
        if (!text) {
            return LocalAccountId;
        }
        const char* end = text + std::strlen(text);
        u64 value{};
        const auto [ptr, error] = std::from_chars(text, end, value, 10);
        if (error == std::errc{} && ptr == end && value >= 1 && value <= 0x7fffffffffffffffULL) {
            // Older launchers combine the shared high word with a positive 31-bit friend ID.
            // Match the server's ID without changing unrelated explicit account overrides.
            constexpr u64 friend_base = LocalAccountId & ~0xffffffffULL;
            if (value > friend_base && value <= (friend_base | 0x7fffffffULL)) {
                return static_cast<u64>(value & 0x7fffffffULL);
            }
            return value;
        }
        std::fprintf(stderr, "BB_LOCAL_ACCOUNT_ID ignored: use a positive decimal number below 2^63\n");
        return LocalAccountId;
    }();
    return id;
}
} // namespace Show23
