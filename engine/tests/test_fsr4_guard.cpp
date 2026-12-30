// SPDX-License-Identifier: GPL-2.0-or-later
#include "bbport_settings.h"

#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <iterator>
#include <string>
#include <string_view>

namespace {

using namespace BbSettings;

constexpr unsigned Nvidia = 0x10de;
constexpr unsigned Amd = 0x1002;
constexpr std::uint64_t GiB = 1ULL << 30;
int checks = 0;

void Check(bool condition, const char* expression, int line) {
    if (!condition) {
        std::fprintf(stderr, "FSR 4 guard check failed at line %d: %s\n", line, expression);
        std::exit(1);
    }
    ++checks;
}

#define CHECK(expr) Check(bool(expr), #expr, __LINE__)

void SetEnv(const char* name, const char* value) {
#ifdef _WIN32
    CHECK(_putenv_s(name, value ? value : "") == 0);
#else
    CHECK((value ? setenv(name, value, 1) : unsetenv(name)) == 0);
#endif
}

std::string Read(const char* path) {
    std::ifstream file{path, std::ios::binary};
    CHECK(file.is_open());
    return {std::istreambuf_iterator<char>{file}, {}};
}

void Start(unsigned vendor, std::string_view name, bool int8, std::uint64_t memory,
           bool fsr4 = true, bool fsr411 = true) {
    Load();
    ConfigureFsr4Guard(vendor, name, int8, memory, fsr4, fsr411);
    ConfigureUpscalerSupport(fsr4, fsr411);
}

} // namespace

int main(int argc, char** argv) {
    if (argc != 2) {
        std::fprintf(stderr, "usage: fsr4-guard-test <scratch ini path>\n");
        return 2;
    }
    const char* path = argv[1];
    SetEnv("BB_CONFIG", path);
    SetEnv("BB_UPSCALER", nullptr);
    auto& settings = Get();

    for (const int selected : {UpscalerFsr4, UpscalerFsr411}) {
        std::ofstream{path, std::ios::binary}
            << "# Existing comment\r\nupscaler=off\r\nupscaler=" << UpscalerName(selected)
            << "\r\nfuture_setting=7\r\nshow_fps=1";
        Start(Nvidia, "GeForce RTX 5070", true, 6 * GiB);
        CHECK(settings.upscaler == UpscalerFsr3);
        CHECK(settings.show_fps);
        CHECK(settings.fsr4_supported && settings.fsr411_supported);
        CHECK(Fsr4GuardWarning());
        CHECK(Fsr4GuardNotice());
        CHECK(Read(path) == "# Existing comment\r\nfuture_setting=7\r\nshow_fps=1\r\n"
                            "upscaler=fsr3\r\nfsr4_guard_applied=1\r\n");

        Start(Nvidia, "GeForce RTX 5070", true, 6 * GiB);
        CHECK(settings.upscaler == UpscalerFsr3);
        CHECK(!Fsr4GuardNotice());
        // The overlay writes the choice through Save().
        settings.upscaler = selected;
        Save();
        const auto saved = Read(path);
        CHECK(saved.find("fsr4_guard_applied=1") != std::string::npos);
        Start(Nvidia, "GeForce RTX 5070", true, 6 * GiB);
        CHECK(settings.upscaler == selected);
        CHECK(Fsr4GuardWarning());
        CHECK(!Fsr4GuardNotice());
        CHECK(Read(path) == saved);
    }

    for (const int selected : {UpscalerFsr4, UpscalerFsr411}) {
        const auto prefs = std::string{"upscaler="} + UpscalerName(selected) + "\n";
        std::ofstream{path, std::ios::binary} << prefs;
        Start(Nvidia, "GeForce RTX 5070", false, 8 * GiB);
        CHECK(settings.upscaler == selected);
        CHECK(!Fsr4GuardWarning());
        CHECK(!Fsr4GuardNotice());
        CHECK(Read(path) == prefs);
    }

    // Cards sold as 8 GB report a little under 8 GiB and keep FSR 4; the 6 GB class is guarded.
    constexpr std::uint64_t MiB = 1ULL << 20;
    for (const int selected : {UpscalerFsr4, UpscalerFsr411}) {
        const auto prefs = std::string{"upscaler="} + UpscalerName(selected) + "\n";
        std::ofstream{path, std::ios::binary} << prefs;
        Start(Nvidia, "GeForce RTX 5050 Laptop GPU", true, 8151 * MiB);
        CHECK(settings.upscaler == selected);
        CHECK(!Fsr4GuardWarning());
        CHECK(!Fsr4GuardNotice());
        CHECK(Read(path) == prefs);
    }
    Start(Amd, "Radeon", true, 8151 * MiB);
    CHECK(!Fsr4GuardWarning());
    Start(Nvidia, "GeForce RTX 5060 Ti", true, 7680 * MiB);
    CHECK(!Fsr4GuardWarning());
    Start(Nvidia, "GeForce RTX 5060 Ti", true, 7679 * MiB);
    CHECK(Fsr4GuardWarning());

    std::ofstream{path} << "upscaler=off\n";
    Start(Nvidia, "GeForce GTX 1080 Ti", true, 11 * GiB);
    CHECK(settings.upscaler == UpscalerOff);
    CHECK(Fsr4GuardWarning());
    CHECK(!Fsr4GuardNotice());
    Start(Nvidia, "GeForce GT 1030", true, 8 * GiB);
    CHECK(Fsr4GuardWarning());
    Start(Amd, "Radeon", false, 16 * GiB);
    CHECK(Fsr4GuardWarning());
    Start(Amd, "Radeon", true, 8 * GiB);
    CHECK(!Fsr4GuardWarning());

    std::ofstream{path} << "show_fps=1\n";
    SetEnv("BB_UPSCALER", "fsr411");
    Start(Amd, "Radeon", false, 8 * GiB);
    CHECK(settings.upscaler == UpscalerFsr411);
    CHECK(Fsr4GuardWarning());
    CHECK(!Fsr4GuardNotice());
    CHECK(Read(path).find("fsr4_guard_applied") == std::string::npos);
    SetEnv("BB_UPSCALER", nullptr);
    Load();
    CHECK(settings.upscaler == UpscalerFsr3);

    std::ofstream{path} << "upscaler=fsr4\n";
    SetEnv("BB_UPSCALER", "off");
    Start(Amd, "Radeon", false, 8 * GiB);
    CHECK(settings.upscaler == UpscalerOff);
    CHECK(Fsr4GuardNotice());
    SetEnv("BB_UPSCALER", nullptr);
    Load();
    CHECK(settings.upscaler == UpscalerFsr3);

    std::ofstream{path} << "upscaler=fsr411\n";
    Start(Nvidia, "GeForce GTX 1660 Ti", true, 6 * GiB, true, false);
    CHECK(settings.upscaler == UpscalerFsr3);
    CHECK(!settings.fsr411_supported);
    CHECK(Fsr4GuardWarning());
    CHECK(!Fsr4GuardNotice());
    Load();
    CHECK(settings.upscaler == UpscalerFsr411);
    Start(Nvidia, "GeForce GTX 1660 Ti", true, 6 * GiB, false, false);
    CHECK(!Fsr4GuardWarning());
    CHECK(!Fsr4GuardNotice());

    CHECK(std::remove(path) == 0);
    std::printf("FSR 4 guard: %d checks passed\n", checks);
}
