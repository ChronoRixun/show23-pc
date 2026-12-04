#define _GNU_SOURCE
#include "runtime.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#include <windows.h>
#else
#include <fcntl.h>
#include <unistd.h>
#endif

enum {
    first_record = 0x16e,
    record_count = 41,
    mip_table = 0xd0,
    mip_stride = 40,
    max_cache_size = 64 * 1024 * 1024
};

static unsigned le32(const unsigned char *p) {
    return (unsigned)p[0] | (unsigned)p[1] << 8 | (unsigned)p[2] << 16 | (unsigned)p[3] << 24;
}

static int read_at(FILE *file, long offset, void *dst, size_t size) {
    return !fseek(file, offset, SEEK_SET) && fread(dst, 1, size, file) == size;
}

// Return -1 for a short read, 0 for pixels, and 1 for an all-zero payload.
static int zero_payload(FILE *file, long offset, size_t size) {
    unsigned char block[16384];
    if (fseek(file, offset, SEEK_SET)) return -1;
    while (size) {
        size_t n = size < sizeof(block) ? size : sizeof(block);
        if (fread(block, 1, n, file) != n) return -1;
        if (block[0] || memcmp(block, block + 1, n - 1)) return 0;
        size -= n;
    }
    return 1;
}

static int blank_cache(FILE *file) {
    static const unsigned char signature[] = {'D', 'U', 'N', 'I', 0x68, 1, 3, 0};
    static const char *const garments[] = {
        "jersey-color", "pants-color", "jersey-normal", "pants-normal"
    };
    unsigned char header[sizeof(signature)], sizes[record_count * 4];
    if (fseek(file, 0, SEEK_END)) return 0;
    long size = ftell(file);
    if (size <= 0 || size > max_cache_size) return 0;
    if (!read_at(file, 0, header, sizeof(header)) || memcmp(header, signature, sizeof(header))) {
        return zero_payload(file, 0, (size_t)size) == 1;
    }
    long footer = size - (long)sizeof(sizes);
    if (footer < first_record || !read_at(file, footer, sizes, sizeof(sizes))) return 0;

    // Stock accessories can have pixels in a broken cache. Require a populated palette
    // and all four generated garment payloads to be present and entirely zero.
    long offset = first_record;
    unsigned seen = 0;
    for (unsigned i = 0; i < record_count; ++i) {
        unsigned length = le32(sizes + i * 4);
        if (!length) continue;
        unsigned char record[mip_table];
        if (length < sizeof(record) || length > (unsigned)(footer - offset) ||
            !read_at(file, offset, record, sizeof(record)) ||
            memcmp(record, "IFF0TX00", 8) || le32(record + 0xc) != length) return 0;
        const char *name = (const char *)record + 0x30;
        unsigned garment = 0;
        for (unsigned g = 0; g < sizeof(garments) / sizeof(*garments); ++g) {
            if (!strcmp(garments[g], name)) garment = 1u << g;
        }
        const int palette = offset == first_record;
        if (palette && strcmp(name, "ColorPalette")) return 0;
        if (palette || garment) {
            unsigned count = le32(record + 0x1c);
            unsigned bytes = le32(record + 0x8c);
            unsigned start = mip_table + (palette ? 1 : 7) * mip_stride;
            if (count != (palette ? 1u : 7u) || length <= start || bytes != length - start)
                return 0;
            for (unsigned m = 0; m < count; ++m) {
                unsigned char mip[8];
                if (!read_at(file, offset + mip_table + m * mip_stride, mip, sizeof(mip))) return 0;
                unsigned begin = le32(mip), span = le32(mip + 4);
                if (begin >= bytes || !span || span > bytes - begin) return 0;
            }
            int zero = zero_payload(file, offset + start, bytes);
            if (zero != !palette || (seen & garment)) return 0;
            seen |= garment;
        }
        offset += length;
    }
    return offset == footer && seen == 0xf;
}

#ifdef _WIN32
static int rename_cache(HANDLE file, const char *backup) {
    char absolute[1024];
    DWORD length = GetFullPathNameA(backup, sizeof(absolute), absolute, NULL);
    if (!length || length >= sizeof(absolute)) return 0;
    const int chars = MultiByteToWideChar(CP_ACP, 0, absolute, -1, NULL, 0);
    if (!chars) return 0;
    const size_t size = sizeof(FILE_RENAME_INFO) + (size_t)chars * sizeof(wchar_t);
    FILE_RENAME_INFO *info = calloc(1, size);
    if (!info) return 0;
    info->FileNameLength = (chars - 1) * sizeof(wchar_t);
    MultiByteToWideChar(CP_ACP, 0, absolute, -1, info->FileName, chars);
    int result = SetFileInformationByHandle(file, FileRenameInfo, info, (DWORD)size);
    DWORD error = result ? ERROR_SUCCESS : GetLastError();
    free(info);
    return result ? 1 : error == ERROR_ALREADY_EXISTS || error == ERROR_FILE_EXISTS ? -1 : 0;
}
#endif

static void repair_cache(const char *path) {
#ifdef _WIN32
    // Keep writers and other renames out until the checked file itself is moved.
    HANDLE handle = CreateFileA(path, GENERIC_READ | DELETE, FILE_SHARE_READ, NULL,
                                OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    if (handle == INVALID_HANDLE_VALUE) return;
    BY_HANDLE_FILE_INFORMATION stat;
    if (!GetFileInformationByHandle(handle, &stat) ||
        (stat.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT))) {
        CloseHandle(handle);
        return;
    }
    int fd = _open_osfhandle((intptr_t)handle, _O_BINARY | _O_RDONLY);
    if (fd == -1) {
        CloseHandle(handle);
        return;
    }
#else
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd == -1) return;
    struct stat stat;
    if (fstat(fd, &stat) || !S_ISREG(stat.st_mode)) {
        close(fd);
        return;
    }
#endif
    FILE *file = fdopen(fd, "rb");
    if (!file) {
        close(fd);
        return;
    }
    if (blank_cache(file)) {
        char backup[768];
        for (unsigned attempt = 0; attempt <= 99; ++attempt) {
            if (attempt) snprintf(backup, sizeof(backup), "%s.blank-bak.%u", path, attempt);
            else snprintf(backup, sizeof(backup), "%s.blank-bak", path);
#ifdef _WIN32
            int moved = rename_cache(handle, backup);
#else
            struct stat latest;
            if (lstat(path, &latest) || latest.st_ino != stat.st_ino || latest.st_dev != stat.st_dev ||
                latest.st_size != stat.st_size || latest.st_mtim.tv_sec != stat.st_mtim.tv_sec ||
                latest.st_mtim.tv_nsec != stat.st_mtim.tv_nsec) break;
            int moved = !renameat2(AT_FDCWD, path, AT_FDCWD, backup, RENAME_NOREPLACE)
                            ? 1 : errno == EEXIST ? -1 : 0;
#endif
            if (moved == -1) continue;
            if (moved) printf("Show 23: backed up blank generated uniform %s to %s\n", path, backup);
            else fprintf(stderr, "Show 23: could not back up blank generated uniform %s\n", path);
            break;
        }
    }
    fclose(file);
}

void runtime_show23_repair_uniforms(const char *user, const char *serial) {
    const char *readback = getenv("BB_SHOW_UNIFORM_READBACK");
    if (strcmp(serial, "CUSA35521") || (readback && !strcmp(readback, "0"))) return;
    const char *const sides[] = {"HOME", "AWAY"};
    for (unsigned i = 0; i < sizeof(sides) / sizeof(*sides); ++i) {
        char path[640];
        int length = snprintf(path, sizeof(path), "%s/download0/ARENAUNIFORMS/%s/GENERATEDUNIFORM.BIN",
                              user, sides[i]);
        if (length >= 0 && (size_t)length < sizeof(path)) repair_cache(path);
    }
}
