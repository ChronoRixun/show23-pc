// SPDX-License-Identifier: GPL-2.0-or-later
// The message about a failed save or load, without a window.
#include <cassert>
#include <cstdio>
#include "save_message.h"

int main() {
    using namespace std::chrono_literals;
    SaveMessage m;
    auto now = SaveMessage::Time{} + 1h;

    // Before its first picture the game keeps its buttons and no press counts; then not for a second.
    assert(!m.waiting && !m.on_screen && !m.Press(now));
    assert(m.Store("Settings unread", "text", 5, true, now) && m.waiting && !m.on_screen);
    now += 5s;
    assert(!m.Press(now) && m.waiting);
    assert(m.Draw(now) && m.on_screen && !m.Draw(now));
    assert(!m.Press(now + 999ms) && m.waiting && m.on_screen);

    // It stays although nobody asks again, for an hour, and however often the same failure comes.
    for (int i = 0; i < 3600; ++i) {
        now += 1s;
        assert(!m.Draw(now) && !m.Store("Settings unread", "text", 5, true, now));
    }
    assert(m.waiting && m.on_screen && !m.let_go);

    // A failed save takes the place of a failed load. The game's buttons stay hidden, the second begins again.
    assert(m.Store("Career not saved", "other", 0, false, now) && m.on_screen && m.text == "other");
    assert(!m.Press(now) && m.Draw(now) && !m.Press(now));
    // A failed load does not take the place of a failed save, the same title stays, another failed save comes in.
    assert(!m.Store("Settings unread", "text", 5, true, now) && m.title == "Career not saved");
    assert(!m.Store("Career not saved", "other", 0, false, now) && m.drawn);
    assert(m.Store("Settings not saved", "text", 0, false, now) && m.title == "Settings not saved");
    assert(m.Draw(now) && m.Press(now + 1s));
    now += 1s;
    assert(!m.waiting && !m.on_screen && m.let_go.exchange(false) && !m.Press(now + 1s) && !m.let_go);

    // Just closed: a failed save comes again at once, a failed load only after ten seconds.
    assert(m.Store("Settings not saved", "text", 0, false, now) && m.Draw(now) && m.Press(now + 1s));
    assert(m.Store("Career unread", "text", 0, true, now) && m.Draw(now) && m.Press(now + 1s));
    assert(!m.Store("Career unread", "text", 0, true, now + 10s) && !m.waiting);
    assert(m.Store("Career unread", "text", 0, true, now + 11s) && !m.on_screen);
    std::puts("Save message passed");
}
