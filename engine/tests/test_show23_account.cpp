// SPDX-License-Identifier: GPL-2.0-or-later
#include "core/show23.h"

#include <cstdio>
#include <string>

int main(int argc, char** argv) {
    const std::string expected = argc == 2 ? argv[1] : std::to_string(Show23::LocalAccountId);
    for (int i = 0; i < 2; ++i) {
        const auto actual = std::to_string(Show23::AccountId());
        if (actual != expected) {
            std::fprintf(stderr, "Expected %s, got %s\n", expected.c_str(), actual.c_str());
            return 1;
        }
    }
    return 0;
}
