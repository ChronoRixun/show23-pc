// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

// The stadium light's constants in the PS4 The Shows. This file is the same in all engines.
//
// One compute shader writes some 16-byte slots of a buffer (two copies; 240 bytes in Shows 20 to
// 22, 224 in Shows 23 and 24: their logs say so, 2026-12-26). While a game
// loads, the game can change a neighbouring slot at the same moment. The buffer cache then gives
// the whole 64-byte block to the game (ForEachShadowRun), and what the GPU wrote there is lost
// until the game is closed. In Show 24 that was the sky light on players: all of them dark in day
// games, from one pitch to the next.
//
// This part only looks and tells: one line for each new kind of merge at that buffer. It changes
// nothing. BB_LIGHT_LOG=0 turns it off.

#include <algorithm>
#include <array>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

#include "common/types.h"

namespace LightConstants {

struct Title {
    const char* name;
    u32 shader; // the last 8 digits; they name exact code
    u32 slots;  // bit n: the shader writes slot n (read from the shader caches)
    u32 bytes;  // size of the buffer; another size is not watched, and the log says so
};

constexpr u32 Slots(std::initializer_list<int> list) {
    u32 mask = 0;
    for (const int slot : list) {
        mask |= 1u << slot;
    }
    return mask;
}

inline constexpr Title Titles[] = {
    {"Show 20", 0xc688d88d, Slots({4, 5, 6, 8, 11}), 240},
    {"Show 21", 0x228f547f, Slots({4, 5, 6, 8, 11}), 240},
    {"Show 22", 0x0f56cca1, Slots({4, 5, 6, 8, 10, 11}), 240},
    {"Show 23", 0xa183facd, Slots({4, 5, 7, 9, 10}), 224},
    {"Show 24", 0xd1bf18f5, Slots({4, 5, 7, 9, 10}), 224},
};

inline constexpr u64 SlotBytes = 16, BlockBytes = 64;

/// Where a title's shader has written the constants. More places than this are not watched.
struct Place {
    std::atomic<u64> address{0};
    const Title* title{};
};
inline std::array<Place, 8> places;
inline std::atomic<u32> num_places{0};

inline bool Enabled() {
    static const bool enabled = [] {
        const char* env = std::getenv("BB_LIGHT_LOG");
        const bool on = !(env && env[0] == '0');
        std::printf("Light constants: merges are %s\n", on ? "watched (log only)" : "not watched");
        return on;
    }();
    return enabled;
}

/// A shader is about to write a buffer. One thread at a time calls this.
inline void Note(u64 shader_hash, u64 address, u64 size) {
    if (!Enabled()) {
        return;
    }
    for (const auto& title : Titles) {
        if (title.shader != u32(shader_hash)) {
            continue;
        }
        const u32 known = num_places.load(std::memory_order_relaxed);
        for (u32 i = 0; i < known; ++i) {
            if (places[i].address.load(std::memory_order_relaxed) == address) {
                return;
            }
        }
        static std::atomic<u32> lines{0};
        const bool watch = size == title.bytes && known < places.size();
        if (lines.fetch_add(1) < 12) {
            std::printf("Light constants (%s): %llu bytes at 0x%llx, +0x%02x in the 64-byte block%s\n",
                        title.name, static_cast<unsigned long long>(size),
                        static_cast<unsigned long long>(address), u32(address % BlockBytes),
                        watch ? "" : size != title.bytes ? "; NOT THE EXPECTED SIZE, not watched" : "; not watched");
        }
        if (watch) {
            places[known].title = &title;
            places[known].address.store(address, std::memory_order_relaxed);
            num_places.store(known + 1, std::memory_order_release);
        }
        return;
    }
}

struct Result {
    u32 seen{};    ///< slots inside the merged range
    u32 changed{}; ///< slots the game changed
    u32 lost{};    ///< slots with the GPU's values that go to the game although it left them alone
};

/// What the 64-byte rule does to the constants at `place`. `before`: the range's bytes when the GPU
/// had written it, `now`: the same bytes at the merge, `start`: their address.
inline Result Judge(u64 place, const Title& title, u64 start, const u8* before, const u8* now, u64 count) {
    Result out{};
    const auto differs = [&](u64 from, u64 to) {
        from = std::max(from, start);
        to = std::min(to, start + count);
        return from < to && std::memcmp(before + (from - start), now + (from - start), to - from) != 0;
    };
    for (u32 slot = 0; slot < title.bytes / SlotBytes; ++slot) {
        const u64 at = place + slot * SlotBytes;
        if (at < start || at + SlotBytes > start + count) {
            continue;
        }
        const u64 block = at / BlockBytes * BlockBytes;
        const u32 bit = 1u << slot;
        const bool own = differs(at, at + SlotBytes);
        out.seen |= bit;
        out.changed |= own ? bit : 0;
        if (!own && (title.slots & bit) != 0 &&
            (differs(block, block + BlockBytes) ||
             differs((at + SlotBytes - 1) / BlockBytes * BlockBytes, at + SlotBytes))) {
            out.lost |= bit;
        }
    }
    return out;
}

inline std::string List(u32 mask) {
    std::string out;
    for (int slot = 0; slot < 32; ++slot) {
        if (mask >> slot & 1) {
            out += (out.empty() ? "" : " ") + std::to_string(slot);
        }
    }
    return out.empty() ? "none" : out;
}

/// The buffer cache merges a range. The caller holds its lock.
inline void Merged(u64 start, const u8* before, const u8* now, u64 count) {
    const u32 known = num_places.load(std::memory_order_acquire);
    for (u32 i = 0; i < known; ++i) {
        const u64 place = places[i].address.load(std::memory_order_relaxed);
        const Title& title = *places[i].title;
        if (start >= place + title.bytes || start + count <= place) {
            continue;
        }
        const Result r = Judge(place, title, start, before, now, count);
        static std::array<std::array<Result, 6>, 8> told{};
        static std::array<u32, 8> num_told{};
        const auto same = [&r](const Result& t) {
            return t.seen == r.seen && t.changed == r.changed && t.lost == r.lost;
        };
        if (num_told[i] == told[i].size() ||
            std::any_of(told[i].begin(), told[i].begin() + num_told[i], same)) {
            continue;
        }
        told[i][num_told[i]++] = r;
        std::printf("Light merge (%s): 0x%llx, +0x%02x: slots %s changed by the game; %s%s\n", title.name,
                    static_cast<unsigned long long>(place), u32(place % BlockBytes),
                    List(r.changed).c_str(),
                    r.lost ? "THE GPU'S LIGHT IS LOST in slots " : "nothing of the GPU's is lost",
                    r.lost ? List(r.lost).c_str() : "");
        std::fflush(stdout);
    }
}

} // namespace LightConstants
