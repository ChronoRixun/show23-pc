// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <filesystem>

namespace Show23 {
// Publish the pairing name beside BB_CONFIG, or clear a previous name if the input is invalid.
bool PublishPlayerName(const std::filesystem::path& config, const char* name);
}
