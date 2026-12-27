// SPDX-License-Identifier: GPL-2.0-or-later
// The message about a failed save or load: which one stays, from when on a press counts, and when the game loses its
// buttons. The game does not wait for it. Without ImGui, for tests/test_save_message.cpp.

#pragma once

#include <atomic>
#include <chrono>
#include <cstdint>
#include <string>

struct SaveMessage {
    using Time = std::chrono::steady_clock::time_point;
    std::string title, text;
    uint32_t code = 0;
    bool load = false, drawn = false;
    Time first{}, closed{};
    std::atomic<bool> waiting{false};   // to be drawn until it is answered
    std::atomic<bool> on_screen{false}; // the game sees no buttons
    std::atomic<bool> let_go{false};    // closed since the pad was read: that button stays hidden

    // One at a time: a failed load never takes the place of a failed save, and a title that is there stays.
    // A failed load that was closed less than ten seconds ago does not come again.
    bool Store(const char* new_title, const char* new_text, uint32_t new_code, bool new_load, Time now) {
        const bool same = title == new_title;
        if (waiting ? (same || (new_load && !load))
                    : (same && new_load && now - closed < std::chrono::seconds(10))) {
            return false;
        }
        title = new_title;
        text = new_text;
        code = new_code;
        load = new_load;
        drawn = false; // on_screen stays: the one before may be there
        waiting = true;
        return true;
    }
    // With every picture. True: the first one of this message.
    bool Draw(Time now) {
        if (drawn) {
            return false;
        }
        first = now;
        return drawn = on_screen = true;
    }
    // Somebody who is pressing his way through the start has not read it yet: only after a second. True: closed.
    bool Press(Time now) {
        if (!waiting || !drawn || now - first < std::chrono::seconds(1)) {
            return false;
        }
        closed = now;
        let_go = true;
        waiting = on_screen = false;
        return true;
    }
};
