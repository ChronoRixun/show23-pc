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
// BB_LIGHT_MERGE=0 restores the 64-byte rule. BB_LIGHT_LOG=0 silences the diagnostics
// independently of the merge.

#include <algorithm>
#include <array>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <utility>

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

using Kinds = std::set<std::array<u32, 4>>;

struct Place {
    u64 address{};
    const Title* title{};
    u64 age{};
    // Snapshots share the history of this lifetime, even when the table moves the place.
    std::shared_ptr<Kinds> told;
};

inline std::array<Place, 8> places;
inline std::atomic<u32> num_places{0};
inline std::mutex places_mutex;
// Only a range inside these bounds needs the lock. The sorted table remains authoritative.
inline std::atomic<u64> first_address{0}, last_end{0};

inline bool Logging() {
    static const bool enabled = [] {
        const char* env = std::getenv("BB_LIGHT_LOG");
        return !(env && env[0] == '0');
    }();
    return enabled;
}

inline bool Enabled() {
    static const bool enabled = [] {
        const char* env = std::getenv("BB_LIGHT_MERGE");
        const bool on = !(env && env[0] == '0');
        if (Logging()) {
            std::printf("Light constants: %s\n", on ? "merged slot by slot" : "slot merge is off");
        }
        return on;
    }();
    return enabled;
}

/// One shader writer. The merge can run on another thread, so only publish changes under
/// the lock. Keep places in address order so a single range can cover both copies.
inline void Note(u64 shader_hash, u64 address, u64 size) {
    if (!Enabled() && !Logging()) {
        return;
    }
    const Title* match = nullptr;
    bool light_shader = false;
    for (const auto& title : Titles) {
        if (title.shader != u32(shader_hash)) {
            continue;
        }
        light_shader = true;
        if (size == title.bytes) {
            match = &title;
        } else if (Logging()) {
            static std::set<std::pair<u64, u64>> warned;
            if (warned.emplace(address, size).second) {
                std::printf("Light constants (%s): 0x%llx: WRONG SIZE: FOUND %llu BYTES, "
                            "EXPECTED %u BYTES; SLOT MERGE OFF\n",
                            title.name, static_cast<unsigned long long>(address),
                            static_cast<unsigned long long>(size), title.bytes);
                std::fflush(stdout);
            }
        }
        break;
    }

    if (!size) {
        return;
    }
    const u32 known = num_places.load(std::memory_order_relaxed);
    const auto overlaps = [address, size](const Place& p) {
        return address < p.address + p.title->bytes && p.address < address + size;
    };
    const auto end = places.begin() + known;
    const auto first = std::find_if(places.begin(), end, overlaps);
    if (first == end && !match) {
        return;
    }
    if (first != end && first->address == address && first->title == match) {
        return;
    }
    // Other shaders fill slots of these constants too and bind the same buffer or a part of it (Show 23:
    // e7537687, f20b11cc and b974d7f3 all 224 bytes, 6ac606b3 16 of them). Only a write that goes beyond
    // the buffer means that the memory now holds something else. Until 2026-12-31 every such write made
    // the place forgotten, and the light was lost as before, without a line.
    if (first != end && !light_shader && address >= first->address &&
        address + size <= first->address + first->title->bytes) {
        return;
    }

    std::scoped_lock lock{places_mutex};
    auto last = std::remove_if(first, end, overlaps);
    if (!match && last != end && Logging()) {
        static std::set<u32> writers;
        if (writers.size() < 8 && writers.insert(u32(shader_hash)).second) {
            std::printf("Light constants: shader %08x wrote %llu bytes at 0x%llx, beyond the light buffer; "
                        "place forgotten\n", u32(shader_hash), static_cast<unsigned long long>(size),
                        static_cast<unsigned long long>(address));
        }
    }
    if (match && last == places.end()) {
        const auto oldest = std::min_element(places.begin(), last,
                                             [](const Place& a, const Place& b) { return a.age < b.age; });
        static unsigned reports = 0;
        if (Logging() && reports < 4) {
            ++reports;
            std::printf("Light constants: PLACE TABLE FULL, replacing oldest at 0x%llx\n",
                        static_cast<unsigned long long>(oldest->address));
        }
        std::move(oldest + 1, last, oldest);
        --last;
    }
    if (match) {
        static u64 next_age = 0;
        const auto pos = std::lower_bound(places.begin(), last, address,
                                          [](const Place& p, u64 at) { return p.address < at; });
        std::move_backward(pos, last, last + 1);
        *pos = {address, match, next_age++, Logging() ? std::make_shared<Kinds>() : nullptr};
        ++last;
        static unsigned found = 0; // a place forgotten and found again every frame must not fill the log
        if (Logging() && found < 24) {
            ++found;
            std::printf("Light constants (%s): %u bytes at 0x%llx, +0x%02x in the 64-byte block\n",
                        match->name, match->bytes, static_cast<unsigned long long>(address),
                        u32(address % BlockBytes));
        }
    }
    num_places.store(u32(last - places.begin()), std::memory_order_relaxed);
    first_address.store(places.front().address, std::memory_order_release);
    last_end.store(last == places.begin() ? 0 : (last - 1)->address + (last - 1)->title->bytes,
                   std::memory_order_release);
}

struct Result {
    u32 seen{};    ///< slots touched by the merged range
    u32 changed{}; ///< slots the game changed
    u32 lost{};    ///< slots with the GPU's values that go to the game although it left them alone
};

/// What the merge does to the constants at `place`. `before`: the range's bytes when the GPU
/// had written it, `now`: the same bytes at the merge, `start`: their address.
inline Result Judge(u64 place, const Title& title, u64 start, const u8* before, const u8* now, u64 count,
                    bool by_slot = false) {
    Result out{};
    const auto differs = [&](u64 from, u64 to) {
        from = std::max(from, start);
        to = std::min(to, start + count);
        return from < to && std::memcmp(before + (from - start), now + (from - start), to - from) != 0;
    };
    for (u32 slot = 0; slot < title.bytes / SlotBytes; ++slot) {
        const u64 at = place + slot * SlotBytes;
        if (at >= start + count || at + SlotBytes <= start) {
            continue;
        }
        const u64 block = at / BlockBytes * BlockBytes;
        const u64 last_block = (at + SlotBytes - 1) / BlockBytes * BlockBytes;
        const u32 bit = 1u << slot;
        const bool own = differs(at, at + SlotBytes);
        out.seen |= bit;
        out.changed |= own ? bit : 0;
        if (!by_slot && !own && (title.slots & bit) != 0 &&
            differs(block, last_block + BlockBytes)) {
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

inline void Log(const Place& place, const Result& r) {
    const u32 kept = place.title->slots & r.seen & ~r.changed & ~r.lost;
    // The buffer cache serializes merges. Losses can exceed the six ordinary entries.
    if (!place.told || (!r.lost && place.told->size() >= 6) ||
        !place.told->insert({r.seen, r.changed, r.lost, kept}).second) {
        return;
    }
    std::printf("Light merge (%s): 0x%llx, +0x%02x: slots %s changed by the game; GPU kept slots %s; %s%s\n",
                place.title->name, static_cast<unsigned long long>(place.address),
                u32(place.address % BlockBytes), List(r.changed).c_str(), List(kept).c_str(),
                r.lost ? "THE GPU'S LIGHT IS LOST in slots " : "nothing of the GPU's is lost",
                r.lost ? List(r.lost).c_str() : "");
    std::fflush(stdout);
}

/// Take one snapshot per shadow range. The ordinary spans still use the original blocks,
/// including the bytes of a block that straddles a light buffer's edge.
template <typename Legacy, typename Claim>
inline void Merged(u64 start, const u8* before, const u8* now, size_t count, Legacy&& legacy,
                   Claim&& claim) {
    if (start >= last_end.load(std::memory_order_acquire) ||
        start + count <= first_address.load(std::memory_order_acquire)) {
        legacy(0, count);
        return;
    }
    std::array<Place, places.size()> hits;
    size_t n = 0;
    {
        std::scoped_lock lock{places_mutex};
        const u32 known = num_places.load(std::memory_order_relaxed);
        for (u32 i = 0; i < known; ++i) {
            const Place& p = places[i];
            if (start < p.address + p.title->bytes && p.address < start + count) {
                hits[n++] = p;
            }
        }
    }
    if (!n) {
        legacy(0, count);
        return;
    }
    const bool by_slot = Enabled();
    size_t cursor = 0;
    for (size_t i = 0; i < n; ++i) {
        const Place& p = hits[i];
        const Result r = Judge(p.address, *p.title, start, before, now, count, by_slot);
        if (Logging()) {
            Log(p, r);
        }
        if (!by_slot) {
            continue;
        }
        const size_t begin = std::max(start, p.address) - start;
        if (cursor < begin) {
            legacy(cursor, begin);
        }
        cursor = begin;
        for (u32 slot = 0; slot < p.title->bytes / SlotBytes; ++slot) {
            const u32 bit = 1u << slot;
            if (r.seen & bit) {
                const size_t end = std::min(start + count, p.address + (slot + 1) * SlotBytes) - start;
                claim(cursor, end, (r.changed & bit) != 0);
                cursor = end;
            }
        }
    }
    if (cursor < count) {
        legacy(cursor, count);
    }
}

} // namespace LightConstants
