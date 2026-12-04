#define _GNU_SOURCE
#include "runtime.h"

#include <errno.h>
#include <openssl/evp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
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
    max_cache_size = 64 * 1024 * 1024,
    digest_size = 32
};

static const char *const uniform_paths[] = {
    "/download0/ARENAUNIFORMS/HOME/GENERATEDUNIFORM.BIN",
    "/download0/ARENAUNIFORMS/AWAY/GENERATEDUNIFORM.BIN"
};
static int enabled;

int runtime_show23_is_uniform_cache(const char *guest) {
    return enabled && (!strcasecmp(guest, uniform_paths[0]) || !strcasecmp(guest, uniform_paths[1]));
}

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

/* Validate the cache container independently of its pixel contents. For new writes,
 * also require color data so an unsuccessful readback isn't marked as repaired. */
static int generated_cache(FILE *file, int require_pixels) {
    static const unsigned char signature[] = {'D', 'U', 'N', 'I', 0x68, 1, 3, 0};
    static const char *const garments[] = {
        "jersey-color", "pants-color", "jersey-normal", "pants-normal"
    };
    unsigned char header[sizeof(signature)], sizes[record_count * 4];
    if (fseek(file, 0, SEEK_END)) return 0;
    long size = ftell(file);
    if (size <= 0 || size > max_cache_size) return 0;
    if (!read_at(file, 0, header, sizeof(header)) || memcmp(header, signature, sizeof(header))) {
        return !require_pixels && zero_payload(file, 0, (size_t)size) == 1;
    }
    long footer = size - (long)sizeof(sizes);
    if (footer < first_record || !read_at(file, footer, sizes, sizeof(sizes))) return 0;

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
            if (seen & garment) return 0;
            if (require_pixels && (garment & 3) && zero_payload(file, offset + start, bytes) != 0)
                return 0;
            seen |= garment;
        }
        offset += length;
    }
    return offset == footer && seen == 0xf;
}

static int cache_digest(FILE *file, unsigned char digest[digest_size]) {
    if (fseek(file, 0, SEEK_SET)) return 0;
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    if (!ctx) return 0;
    int ok = EVP_DigestInit_ex(ctx, EVP_sha256(), NULL) == 1;
    unsigned char block[32768];
    size_t count, total = 0;
    while (ok && (count = fread(block, 1, sizeof(block), file))) {
        total += count;
        ok = total <= max_cache_size && EVP_DigestUpdate(ctx, block, count) == 1;
    }
    unsigned length = 0;
    ok = ok && !ferror(file) && EVP_DigestFinal_ex(ctx, digest, &length) == 1 && length == digest_size;
    EVP_MD_CTX_free(ctx);
    return ok;
}

static void stamp_name(const char *path, char stamp[1100]) {
    snprintf(stamp, 1100, "%s.readback-v1", path);
}

/* Preserve a cache when its stamp cannot be read or verified due to an I/O error.
 * A missing stamp or a stamp for different bytes signals a legacy cache. */
static int needs_repair(FILE *cache, const char *path) {
    char stamp[1100];
    stamp_name(path, stamp);
    FILE *file = fopen(stamp, "rb");
    if (!file) return errno == ENOENT;
    unsigned char expected[digest_size + 1], actual[digest_size];
    size_t length = fread(expected, 1, sizeof(expected), file);
    int error = ferror(file);
    fclose(file);
    if (error) return 0;
    if (length != digest_size) return 1;
    return cache_digest(cache, actual) && memcmp(expected, actual, digest_size) != 0;
}

static int write_stamp(const char *path, const unsigned char digest[digest_size]) {
    char stamp[1100], temporary[1120];
    stamp_name(path, stamp);
    snprintf(temporary, sizeof(temporary), "%s.XXXXXX", stamp);
    int fd = mkstemp(temporary);
    if (fd < 0) return 0;
#ifdef _WIN32
    _setmode(fd, _O_BINARY);
#endif
    FILE *file = fdopen(fd, "wb");
    int ok = 0;
    if (file) {
        ok = fwrite(digest, 1, digest_size, file) == digest_size;
        if (fclose(file)) ok = 0;
    } else {
        close(fd);
    }
#ifdef _WIN32
    if (ok) ok = MoveFileExA(temporary, stamp, MOVEFILE_REPLACE_EXISTING) != 0;
#else
    if (ok) ok = rename(temporary, stamp) == 0;
#endif
    if (!ok) unlink(temporary);
    return ok;
}

void runtime_show23_stamp_uniform_cache(const char *path) {
#ifdef _WIN32
    // The guest writer has closed. Exclude further writes while reading and stamping.
    HANDLE handle = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                                FILE_FLAG_OPEN_REPARSE_POINT, NULL);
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
    unsigned char digest[digest_size];
    if (generated_cache(file, 1) && cache_digest(file, digest) && !write_stamp(path, digest))
        fprintf(stderr, "Show 23: could not stamp generated uniform %s\n", path);
    fclose(file);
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
    if (generated_cache(file, 0) && needs_repair(file, path)) {
        char backup[1100];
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
            if (moved) printf("Show 23: backed up unstamped generated uniform %s to %s\n", path, backup);
            else fprintf(stderr, "Show 23: could not back up unstamped generated uniform %s\n", path);
            break;
        }
    }
    fclose(file);
}

void runtime_show23_repair_uniforms(const char *serial) {
    const char *readback = getenv("BB_SHOW_UNIFORM_READBACK");
    enabled = !strcmp(serial, "CUSA35521") && (!readback || strcmp(readback, "0"));
    if (!enabled) return;
    for (unsigned i = 0; i < sizeof(uniform_paths) / sizeof(*uniform_paths); ++i) {
        char path[1024];
        if (!runtime_file_translate(uniform_paths[i], path, sizeof(path))) repair_cache(path);
    }
}
