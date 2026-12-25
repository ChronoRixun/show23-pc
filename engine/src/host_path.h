/* Is a host file or folder really missing, or can it only not be seen?
 * The C library does not tell: Windows' stat() calls a folder without access "no such file" (tried 2026-12-25),
 * and so does everything behind a link whose drive is gone. A save taken for missing is created again, over the
 * good one: its files can still be writable. */
#ifndef BB_HOST_PATH_H
#define BB_HOST_PATH_H
#include <errno.h>
#include <stdio.h>
#include <string.h>
#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <sys/stat.h>
#endif

/* 1: there. 0: certainly not there. -1: nobody can tell. */
static inline int host_look(const char *path, int *link) {
    *link = 0;
#ifdef _WIN32
    DWORD attributes = GetFileAttributesA(path);
    if (attributes == INVALID_FILE_ATTRIBUTES) {
        DWORD error = GetLastError();
        return error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND ? 0 : -1;
    }
    if (!(attributes & FILE_ATTRIBUTE_REPARSE_POINT)) return 1;
    /* The link itself answered. Does what it points to? */
    *link = 1;
    HANDLE target = CreateFileA(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_EXISTING,
                                FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (target == INVALID_HANDLE_VALUE) return -1;
    CloseHandle(target);
    return 1;
#else
    struct stat info;
    if (!stat(path, &info)) return 1;
    int error = errno;
    if (!lstat(path, &info)) { *link = 1; return -1; }
    return error == ENOENT || error == ENOTDIR ? 0 : -1;
#endif
}
static inline int host_presence(const char *path) {
    int link, look = host_look(path, &link);
    if (look) return look;
    /* Missing is only certain if the nearest folder above it can be reached. */
    char parent[1400];
    if ((size_t)snprintf(parent, sizeof(parent), "%s", path) >= sizeof(parent)) return -1;
    for (;;) {
        char *slash = strrchr(parent, '/'), *back = strrchr(parent, '\\');
        if (back && (!slash || back > slash)) slash = back;
        if (!slash) {
#ifdef _WIN32
            if (parent[0] && parent[1] == ':') return -1; /* not even the drive answered */
#endif
            return 0; /* relative to the current folder */
        }
        *slash = 0;
        if (!*parent) return 0;
#ifdef _WIN32
        if (parent[1] == ':' && !parent[2]) return GetFileAttributesA(strcat(parent, "/")) == INVALID_FILE_ATTRIBUTES ? -1 : 0;
#endif
        look = host_look(parent, &link);
        if (look) return look > 0 ? 0 : -1;
    }
}
#endif
