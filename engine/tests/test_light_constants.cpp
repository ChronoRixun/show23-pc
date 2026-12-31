// SPDX-License-Identifier: GPL-2.0-or-later
// The light merge's log line: does it say what the 64-byte rule of the buffer cache really does?
#include <cstdio>
#include <vector>

#include "core/light_constants.h"

static unsigned checks, failed;
#define CHECK(...) do {                                                              \
    ++checks;                                                                        \
    if (!(__VA_ARGS__)) {                                                             \
        ++failed;                                                                    \
        std::printf("FAILED line %d: %s\n", __LINE__, #__VA_ARGS__);                 \
    }                                                                                \
} while (false)

using namespace LightConstants;

/// The rule as it stands in buffer_cache.cpp (ForEachShadowRun): which bytes go to the game.
static std::vector<bool> GuestOwned(u64 start, const std::vector<u8>& before, const std::vector<u8>& now) {
    std::vector<bool> owned(before.size());
    for (size_t i = 0; i < before.size();) {
        const size_t end = std::min<size_t>(before.size(), (start + i) / 64 * 64 + 64 - start);
        const bool guest = std::memcmp(before.data() + i, now.data() + i, end - i) != 0;
        std::fill(owned.begin() + i, owned.begin() + end, guest);
        i = end;
    }
    return owned;
}

int main() {
    // Show 24, measured in the game: the game changes 4 bytes of slot 5. At +0x00, +0x10 and +0x20
    // slot 4 is lost, at +0x30 only slot 7.
    const Title& show24 = Titles[4];
    for (const auto& [offset, lost] : {std::pair<u64, u32>{0x00, Slots({4, 7})}, {0x10, Slots({4})},
                                       {0x20, Slots({4})}, {0x30, Slots({7})}}) {
        const u64 place = 0x8036751800 + offset;
        std::vector<u8> before(show24.bytes, 1), now = before;
        now[5 * 16 + 4] = 9;
        const auto r = Judge(place, show24, place, before.data(), now.data(), show24.bytes);
        CHECK(r.seen == (1u << 14) - 1 && r.changed == Slots({5}) && r.lost == lost);
        // Nothing changed: nothing is lost.
        const auto quiet = Judge(place, show24, place, before.data(), before.data(), show24.bytes);
        CHECK(quiet.changed == 0 && quiet.lost == 0);
    }
    // Every title, place, changed slot and cut of the range (a page boundary, or neighbours that
    // belong to the same range), against the rule itself.
    for (const auto& title : Titles) {
        const int slots = title.bytes / 16;
        for (u64 offset = 0; offset < 64; offset += 16) {
            for (int from = -64; from <= 208; from += 16) {
                for (int to = std::max(from + 16, 16); to <= 288; to += 16) {
                    const u64 place = 0x8036751800 + offset, start = place + from;
                    const size_t count = to - from;
                    for (int slot = -4; slot < 18; ++slot) {
                        const int at = slot * 16 + 8 - from;
                        if (at < 0 || at >= int(count)) continue;
                        std::vector<u8> before(count, 1), now = before;
                        now[at] = 9;
                        const auto owned = GuestOwned(start, before, now);
                        const auto r = Judge(place, title, start, before.data(), now.data(), count);
                        u32 seen = 0, lost = 0;
                        for (int s = 0; s < slots; ++s) {
                            const int b = s * 16 - from;
                            if (b >= int(count) || b + 16 <= 0) continue;
                            seen |= 1u << s;
                            if (owned[std::max(0, b)] && s != slot && (title.slots >> s & 1)) lost |= 1u << s;
                        }
                        const u32 changed = slot >= 0 && slot < slots ? 1u << slot : 0;
                        ++checks;
                        if (r.seen != seen || r.lost != lost || r.changed != (changed & seen)) {
                            if (failed++ < 5) std::printf("FAILED %s +0x%x range %d to %d slot %d\n", title.name, u32(offset), from, to, slot);
                        }
                    }
                }
            }
        }
    }
    // A slot straddling a block boundary loses its tail if the game touches the next block.
    std::vector<u8> old(224), changed = old;
    changed[5 * 16 + 9] = 1;
    const auto split = Judge(0x1038, Titles[3], 0x1038, old.data(), changed.data(), old.size());
    CHECK(split.lost & Slots({4}));
    CHECK(!Judge(0x1038, Titles[3], 0x1038, old.data(), changed.data(), old.size(), true).lost);

    // Only the light shader of a title is noted, with any upper half; another size is told, not watched.
    // Show 21's buffer has 240 bytes: with Show 24's 224 it was never watched in any game (12-26).
    const u32 Bytes = Titles[1].bytes;
    CHECK(Bytes == 240 && Titles[4].bytes == 224);
    Note(0x1234567800000000ull | 0x11111111, 0x1000, Bytes);
    CHECK(num_places == 0);
    Note(0xc494757300000000ull | Titles[1].shader, 0x8036751820, 224);
    CHECK(num_places == 0);
    Note(0xc494757300000000ull | Titles[1].shader, 0x8036751820, Bytes);
    Note(0xc494757300000000ull | Titles[1].shader, 0x8036751820, Bytes);
    Note(Titles[1].shader, 0x803674bc10, Bytes);
    CHECK(num_places == 2 && places[0].title == &Titles[1] && places[0].address == 0x803674bc10 &&
          places[1].address == 0x8036751820);
    std::vector<u8> before(Bytes, 1), now = before;
    now[5 * 16] = 9;
    const auto ignore = [](auto...) {};
    const auto merge = [&](u64 address, const std::vector<u8>& data) {
        Merged(address, before.data(), data.data(), Bytes, ignore, ignore);
    };
    for (int i = 0; i < 1000; ++i) merge(0x8036751820, now);
    CHECK(!Logging() || places[1].told->size() == 1);
    merge(0x8036751820, before);
    merge(0x803674bc10, now);
    merge(0x8036759000, now);    // somewhere else: no line
    for (u32 i = 0; i < 8; ++i) Log(places[1], {0x7fff, 1u << i, 0});
    CHECK(!Logging() || places[1].told->size() == 6);
    for (int i = 0; i < 2; ++i) Log(places[1], {0x7fff, Slots({5}), Slots({4})});
    CHECK(!Logging() || places[1].told->size() == 7);
    Note(Titles[1].shader, 0x1000, Bytes);
    CHECK(!Logging() || places[2].told->size() == 7);
    Note(0x12340000, 0x1000, 1);
    for (u64 i = 0; i < 20; ++i) Note(Titles[1].shader, 0x9000000000 - i * 0x1000, Bytes);
    CHECK(num_places == places.size());
    CHECK(places.front().address == 0x9000000000 - 19 * 0x1000);
    CHECK(places.back().address == 0x9000000000 - 12 * 0x1000);
    for (u32 i = 0; i < 10; ++i) {
        Note(Titles[1].shader, 0x1000, Bytes);
        Note(0x12340000 + i, 0x1000, 1);
    }
    CHECK(num_places == places.size() - 1);
    for (const auto& a : Titles) for (const auto& b : Titles) CHECK(&a == &b || a.shader != b.shader);

    std::printf("Light constants: %u of %u checks passed\n", checks - failed, checks);
    return failed ? 1 : 0;
}
