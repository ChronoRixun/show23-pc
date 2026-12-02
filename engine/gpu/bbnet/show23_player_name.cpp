// SPDX-License-Identifier: GPL-2.0-or-later
#include "show23_player_name.h"

#include <algorithm>
#include <string>
#include <string_view>
#include <windows.h>

namespace Show23 {
namespace {
bool ValidPlayerName(std::string_view name) {
    return name.size() >= 3 && name.size() <= 16 &&
           std::all_of(name.begin(), name.end(), [](char ch) {
               return (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
                      (ch >= '0' && ch <= '9') || ch == '_' || ch == '-';
           });
}
}

bool PublishPlayerName(const std::filesystem::path& config, const char* raw_name) {
    if (!config.has_parent_path()) {
        return false;
    }
    const auto target = config.parent_path() / L"player-name.txt";
    const std::string_view name = raw_name ? raw_name : "";
    if (!ValidPlayerName(name)) {
        if (DeleteFileW(target.c_str())) {
            return true;
        }
        const DWORD error = GetLastError();
        return error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND;
    }

    // A same-directory rename makes the complete line visible in one step.
    auto temporary = target;
    temporary += L"." + std::to_wstring(GetCurrentProcessId()) + L"." +
                 std::to_wstring(GetTickCount64()) + L".tmp";
    const HANDLE file = CreateFileW(temporary.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_NEW,
                                    FILE_ATTRIBUTE_NORMAL, nullptr);
    if (file == INVALID_HANDLE_VALUE) {
        return false;
    }
    const std::string line = std::string{name} + '\n';
    DWORD written = 0;
    const bool complete = WriteFile(file, line.data(), static_cast<DWORD>(line.size()),
                                    &written, nullptr) && written == line.size();
    const bool closed = CloseHandle(file);
    if (complete && closed && MoveFileExW(temporary.c_str(), target.c_str(), MOVEFILE_REPLACE_EXISTING)) {
        return true;
    }
    DeleteFileW(temporary.c_str());
    return false;
}
}
