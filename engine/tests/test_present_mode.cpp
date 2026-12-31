// SPDX-License-Identifier: GPL-2.0-or-later
#include "bbport_settings.h"
#include "../gpu/bbgpu.h"

#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <string_view>

int main(int argc, char** argv) {
#ifdef _WIN32
    _set_error_mode(_OUT_TO_STDERR);
#endif
    if (argc != 2) {
        std::fprintf(stderr, "usage: present-mode-test <scratch ini path>\n");
        return 2;
    }
    using namespace BbSettings;
    const char* path = argv[1];
#ifdef _WIN32
    assert(_putenv_s("BB_CONFIG", path) == 0);
    assert(_putenv_s("BB_PRESENT_MODE", "Immediate") == 0);
#else
    assert(setenv("BB_CONFIG", path, 1) == 0);
    assert(setenv("BB_PRESENT_MODE", "Immediate", 1) == 0);
#endif
    int checks = 0;
#define CHECK(condition) do { assert(condition); ++checks; } while (false)
    auto& settings = Get();
    std::remove(path);
    Load();
    if (!bbgpu_light_spread()) {
        std::fputs("Missing light_spread should enable stadium lighting\n", stderr);
        return 3;
    }
    auto light_key = [&] {
        std::ifstream file{path};
        CHECK(file.good());
        for (std::string line; std::getline(file, line);) {
            if (line.starts_with("light_spread=")) return line;
        }
        return std::string{};
    };
    std::ofstream{path} << "show_fps=1\r\npresent_mode=fifo\r\n";
    Load();
    CHECK(bbgpu_light_spread() && settings.startup_light_spread);
    Save();
    CHECK(light_key().empty());
    settings.light_spread = false;
    Save();
    CHECK(settings.startup_light_spread && light_key() == "light_spread=0");
    Load();
    CHECK(!bbgpu_light_spread() && !settings.startup_light_spread);
    Save();
    CHECK(light_key() == "light_spread=0");
    settings.light_spread = true;
    Save();
    CHECK(!settings.startup_light_spread && light_key().empty());
    Load();
    CHECK(bbgpu_light_spread() && settings.startup_light_spread);
    std::ofstream{path} << "light_spread=1\n";
    Load();
    CHECK(bbgpu_light_spread());
    std::remove(path);

    auto round_trip = [&](PresentMode value, const char* key) {
        const auto startup = settings.startup_present_mode;
        settings.present_mode = value;
        Save();
        CHECK(settings.startup_present_mode == startup);
        std::ifstream file{path};
        int keys = 0;
        for (std::string line; std::getline(file, line);) {
            if (line.starts_with("present_mode=")) {
                CHECK(line == std::string("present_mode=") + key);
                ++keys;
            }
        }
        CHECK(keys == 1);
        settings.present_mode = PresentImmediate;
        Load();
        CHECK(settings.present_mode == value);
        CHECK(settings.startup_present_mode == value);
    };
    Load();
    CHECK(settings.present_mode == PresentAuto);
    round_trip(PresentMailbox, "mailbox");
    round_trip(PresentAuto, "auto");
    round_trip(PresentFifo, "fifo");
    round_trip(PresentFifoRelaxed, "fifo_relaxed");
    for (const char* contents : {"", "present_mode=immediate", "present_mode=fifo_junk",
                                 "present_mode=FifoRelaxed"}) {
        std::ofstream{path} << contents << '\n';
        Load();
        CHECK(settings.present_mode == PresentAuto);
        CHECK(settings.startup_present_mode == PresentAuto);
    }

    constexpr unsigned amd = PresentFifo | PresentFifoRelaxed | PresentImmediate;
    constexpr unsigned nvidia = amd | PresentMailbox;
    auto decide = [&](const char* env, PresentMode ini, unsigned supported, PresentMode requested,
                      PresentMode selected, std::string_view source) {
        const auto result = ResolvePresentMode(env, ini, supported);
        CHECK(result.requested == requested);
        CHECK(result.selected == selected);
        CHECK(result.source == source);
    };
    decide("", PresentAuto, nvidia, PresentMailbox, PresentMailbox, "default");
    decide("", PresentAuto, amd, PresentMailbox, PresentFifoRelaxed, "default");
    decide("", PresentAuto, PresentFifo, PresentMailbox, PresentFifo, "default");
    decide("", PresentFifo, nvidia, PresentFifo, PresentFifo, "bbport.ini");
    decide("", PresentFifoRelaxed, nvidia, PresentFifoRelaxed, PresentFifoRelaxed, "bbport.ini");
    decide("", PresentMailbox, amd, PresentMailbox, PresentFifoRelaxed, "bbport.ini");
    decide("", PresentFifoRelaxed, PresentFifo | PresentMailbox, PresentFifoRelaxed,
           PresentMailbox, "bbport.ini");
    // The launcher always sets Mailbox: the default stays, and a choice from the menu wins.
    decide("Mailbox", PresentAuto, nvidia, PresentMailbox, PresentMailbox, "BB_PRESENT_MODE");
    decide("Mailbox", PresentAuto, amd, PresentMailbox, PresentFifoRelaxed, "BB_PRESENT_MODE");
    decide("Mailbox", PresentFifo, nvidia, PresentFifo, PresentFifo, "bbport.ini");
    decide("Mailbox", PresentFifoRelaxed, nvidia, PresentFifoRelaxed, PresentFifoRelaxed, "bbport.ini");
    decide("FifoRelaxed", PresentFifo, nvidia, PresentFifoRelaxed, PresentFifoRelaxed, "BB_PRESENT_MODE");
    decide("Fifo", PresentMailbox, nvidia, PresentFifo, PresentFifo, "BB_PRESENT_MODE");
    decide("Immediate", PresentFifo, nvidia, PresentImmediate, PresentImmediate, "BB_PRESENT_MODE");
    decide("Immediate", PresentFifo, PresentFifo, PresentImmediate, PresentFifo, "BB_PRESENT_MODE");
    decide("invalid", PresentFifo, nvidia, PresentFifo, PresentFifo, "bbport.ini");
    std::printf("Present mode: %d checks passed\n", checks);
}
