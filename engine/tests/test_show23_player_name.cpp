// SPDX-License-Identifier: GPL-2.0-or-later
#include "show23_player_name.h"

#include <cassert>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <windows.h>

int main() {
    const auto root = std::filesystem::temp_directory_path() /
                      (L"show23-player-name-" + std::to_wstring(GetCurrentProcessId()));
    assert(std::filesystem::create_directory(root));
    const auto profile = root / L"profil-\u03b1";
    assert(std::filesystem::create_directory(profile));
    const auto config = profile / L"bbport.ini";
    const auto file = profile / L"player-name.txt";
    const auto contents = [&] {
        std::ifstream stream(file, std::ios::binary);
        assert(stream);
        return std::string(std::istreambuf_iterator<char>{stream}, {});
    };

    assert(Show23::PublishPlayerName(config, nullptr));
    assert(!std::filesystem::exists(file));
    assert(Show23::PublishPlayerName(config, "Ab_"));
    assert(contents() == "Ab_\n");
    assert(Show23::PublishPlayerName(config, "Batter_12345678-"));
    assert(contents() == "Batter_12345678-\n");
    for (const char* invalid : {"", "ab", "12345678901234567", "Bad Name", "Name\n", "Batter\xC3\xA9"}) {
        assert(Show23::PublishPlayerName(config, "Previous"));
        assert(Show23::PublishPlayerName(config, invalid));
        assert(!std::filesystem::exists(file));
    }
    assert(Show23::PublishPlayerName(config, "Previous"));
    assert(Show23::PublishPlayerName(config, nullptr));
    assert(!std::filesystem::exists(file));
    assert(std::filesystem::remove(profile));
    assert(std::filesystem::remove(root));
    std::puts("Show 23 player name: valid, replaced, invalid, and missing names passed");
}
