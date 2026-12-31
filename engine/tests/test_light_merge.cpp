// SPDX-License-Identifier: GPL-2.0-or-later
// The engine's own ForEachShadowRun, extracted by CMake as in Show 24.
#include <array>
#include <cstdio>
#include <vector>

#include "common/alignment.h"
#include "core/light_constants.h"

namespace VideoCore {
#include "light_merge_code.h"
}

namespace {
using namespace LightConstants;
using VideoCore::ForEachShadowRun;

int checks, failed;
void Check(bool ok, const char* what) {
    ++checks;
    if (!ok) {
        ++failed;
        if (failed <= 10) std::printf("FAILED: %s\n", what);
    }
}

struct Range {
    VAddr start;
    std::vector<u8> bytes;
};

using Page = std::array<u8, 4096>;
alignas(4096) Page guest;
Page gpu;

// Independent byte oracle. First apply the original 64-byte rule to the entire shadow.
// Only the light slots may differ, even if a neighbouring byte belongs to the same block.
void Apply(const Page& before, size_t start, size_t end, const Title& title,
           std::initializer_list<size_t> copies) {
    const Page game = guest;
    Page expected = game;
    const auto copy = [&](size_t lo, size_t hi) {
        const bool changed = std::memcmp(game.data() + lo, before.data() + lo, hi - lo) != 0;
        std::copy_n((changed ? game : gpu).data() + lo, hi - lo, expected.data() + lo);
    };
    for (size_t i = start; i < end;) {
        const size_t last = std::min(end, (i / 64 + 1) * 64);
        copy(i, last);
        i = last;
    }
    for (size_t at : copies) {
        for (size_t slot = at; slot < at + title.bytes; slot += 16) {
            const size_t lo = std::max(start, slot);
            const size_t hi = std::min(end, slot + 16);
            if (lo < hi) copy(lo, hi);
        }
    }
    Range shadow{VAddr(guest.data() + start), {before.begin() + start, before.begin() + end}};
    size_t next = 0;
    ForEachShadowRun(shadow, [&](size_t begin, size_t last, bool owned) {
        Check(begin == next && last > begin && last <= end - start, "contiguous runs");
        next = last;
        if (!owned) std::copy_n(gpu.data() + start + begin, last - begin, guest.data() + start + begin);
    });
    Check(next == end - start, "whole range covered");
    Check(guest == expected, "all 4096 bytes match the independent oracle");
}

void Regression(const Title& title, size_t at, bool off) {
    guest.fill(0);
    gpu.fill(0x7b);
    Note(title.shader, VAddr(guest.data() + at), title.bytes);
    Range shadow{VAddr(guest.data() + at), std::vector<u8>(title.bytes)};
    guest[at + 5 * SlotBytes + 3] = 1;
    ForEachShadowRun(shadow, [&](size_t begin, size_t end, bool owned) {
        if (!owned) std::copy_n(gpu.data() + at + begin, end - begin, guest.data() + at + begin);
    });
    const u8 value = guest[at + 4 * SlotBytes];
    std::printf("Show 23 +0x20: slot 4 byte = 0x%02x, expected 0x%02x\n", value, off ? 0 : 0x7b);
    Check(value == (off ? 0 : 0x7b), "slot 4 keeps the GPU's value when the game writes slot 5");
    Check(guest[at + 5 * SlotBytes + 3] == 1, "game keeps slot 5");
}

void Load(const Title& title, size_t at, bool around, u32 writes, bool off) {
    const size_t second = at + 0xf0;
    const auto address = [](size_t n) { return VAddr(guest.data() + n); };
    Note(title.shader, address(second), title.bytes);
    Note(title.shader, address(at), title.bytes);
    const Page before{};
    guest = before;
    gpu.fill(0x7b);
    for (const size_t base : {at, second}) {
        for (u32 slot = 0; slot < title.bytes / 16; ++slot) {
            if (title.slots & (1u << slot)) {
                std::fill_n(gpu.data() + base + slot * 16, 16, u8(slot + 1));
            }
        }
    }
    for (u32 slot = 0; slot < title.bytes / 16; ++slot) {
        if (writes & (1u << slot)) guest[at + slot * 16 + 3] = 1;
    }
    if (around) {
        std::fill_n(guest.data() + at - 128, 128, 0x5a);
        std::fill(guest.begin() + at + title.bytes, guest.begin() + second, 0x5a);
        std::fill_n(guest.data() + second + title.bytes, 128, 0x5a);
        Apply(before, at - 128, second + title.bytes + 128, title,
              off ? std::initializer_list<size_t>{} : std::initializer_list<size_t>{at, second});
    } else {
        Apply(before, at, at + title.bytes, title,
              off ? std::initializer_list<size_t>{} : std::initializer_list<size_t>{at});
        Apply(before, second, second + title.bytes, title,
              off ? std::initializer_list<size_t>{} : std::initializer_list<size_t>{second});
    }
    u32 lost = 0;
    for (u32 slot = 0; slot < title.bytes / 16; ++slot) {
        if (!(title.slots & (1u << slot)) || (writes & (1u << slot))) continue;
        if (guest[at + slot * 16] != gpu[at + slot * 16]) lost |= 1u << slot;
        if (!off) Check(guest[second + slot * 16] == gpu[second + slot * 16], "second copy keeps GPU");
    }
    if (writes == Slots({5})) {
        const u32 expected[] = {Slots({4, 6, 7}), Slots({4, 6}), Slots({4}), Slots({6, 7, 8})};
        Check(lost == (off ? expected[at % 64 / 16] & title.slots : 0), "slot 5 loss by alignment");
    }
    if (!off) Check(!lost, "no GPU slot lost");
    Note(0x12345678, address(at), second - at + title.bytes);
    Check(num_places == 0, "one write can disarm both copies");
}

void Reuse(const Title& title, bool off) {
    const size_t at = 2048 + 16 + (&title - Titles) * 256;
    const VAddr base = VAddr(guest.data() + at);
    const Page before{};
    gpu.fill(0x7b);
    Note(title.shader, base, title.bytes);
    Note(0x12345678, base + title.bytes, 16);
    Check(num_places == 1, "adjacent write keeps the place");
    guest = before;
    guest[at + 5 * 16] = 1;
    Apply(before, at - 7, at + 99, title, off ? std::initializer_list<size_t>{}
                                             : std::initializer_list<size_t>{at});
    Note(0x12345678, base + title.bytes - 1, 2);
    Check(num_places == 0, "one overlapping byte forgets the place");
    guest = before;
    guest[at + 5 * 16] = 1;
    Apply(before, at, at + title.bytes, title, {});
    Note(title.shader, base, title.bytes);
    for (const u64 size : {208ull, 208ull, 256ull, 256ull}) {
        Note(title.shader, base, size);
        Check(num_places == 0, "wrong size disarms the place");
        guest = before;
        guest[at + 5 * 16] = 1;
        Apply(before, at, at + size, title, {});
    }
    Note(title.shader, base, title.bytes);
    Check(num_places == 1, "light shader can reclaim the place");
    // Show 23's real order (trace of 2026-11-22, PC B's ten loads of 2026-12-31): other shaders write the
    // same constants right after the light shader, then the game changes slot 5.
    for (const u32 other : {0xe7537687u, 0xf20b11ccu, 0xb974d7f3u}) {
        Note(other, base, title.bytes);
        Check(num_places == 1, "a shader that fills the same constants keeps the place");
    }
    Note(0x6ac606b3, base + 5 * 16, 16);
    Check(num_places == 1, "a shader that fills one slot keeps the place");
    guest = before;
    guest[at + 5 * 16] = 1;
    Apply(before, at, at + title.bytes, title, off ? std::initializer_list<size_t>{}
                                                   : std::initializer_list<size_t>{at});
    Note(0x12345678, base - 1, 2);
    Check(num_places == 0, "overlap from below forgets the place");
}

void OtherBuffers(const Title& title) {
    Note(title.shader, VAddr(guest.data() + 3072), title.bytes);
    const Page before{};
    gpu.fill(0x7b);
    for (size_t offset = 0; offset < 64; ++offset) {
        for (size_t length : {1, 15, 16, 63, 64, 65, 224, 240, 511}) {
            const size_t start = 128 + offset;
            for (size_t changed : {start, start + length / 2, start + length - 1}) {
                guest = before;
                guest[changed] = 1;
                Apply(before, start, start + length, title, {});
            }
        }
    }
}
} // namespace

int main(int argc, char** argv) {
    const bool off = argc > 1 && std::string(argv[1]) == "off";
#ifdef _WIN32
    _putenv_s("BB_LIGHT_MERGE", off ? "0" : "");
#else
    if (off) setenv("BB_LIGHT_MERGE", "0", 1);
    else unsetenv("BB_LIGHT_MERGE");
#endif
    Regression(Titles[3], 1024 + 32, off);
    Note(0x12345678, VAddr(guest.data() + 1024), 512);
    for (const auto& title : Titles) {
        for (size_t offset = 0; offset < 64; offset += 16) {
            for (bool around : {false, true}) {
                const size_t at = 1024 + offset;
                Load(title, at, around, Slots({5}), off);
                if (off) continue;
                Load(title, at, around, 0, off);
                for (u32 slot = 0; slot < title.bytes / 16; ++slot) {
                    Load(title, at, around, 1u << slot, off);
                }
                Load(title, at, around, Slots({3, 5, 6, 8}), off);
            }
        }
        Reuse(title, off);
    }
    OtherBuffers(Titles[3]);
    std::printf("Light merge%s: %d of %d checks passed\n", off ? " (off)" : "", checks - failed, checks);
    return failed != 0;
}
