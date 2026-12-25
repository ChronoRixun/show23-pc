/* The game's own folder listings (getdents) must not end early without an error.
 *     dir-listing-test <empty folder> */
#define _GNU_SOURCE
#include "dir_list_fault.h"
#include "../src/runtime_file.c"

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Folder listing regression, line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

int32_t *runtime_errno(void) { static int32_t error; return &error; }
int32_t runtime_guest_errno(int error) { return error; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

static int64_t open_folder(const char *guest) { return do_open(guest, 0x20000, 0); }
/* Entries of a folder, without "." and ".."; folders and files counted apart. */
static int count(const char *guest, int *folders) {
    char buffer[4096];
    int files_found = 0;
    *folders = 0;
    int64_t fd = open_folder(guest), n;
    CHECK(fd >= 0);
    while ((n = do_getdents((int)fd, buffer, sizeof(buffer), NULL)) > 0)
        for (int64_t at = 0; at < n;) {
            uint16_t length;
            memcpy(&length, buffer + at + 4, 2);
            CHECK(length);
            const char *name = buffer + at + 8;
            if (strcmp(name, ".") && strcmp(name, "..")) {
                if (buffer[at + 6] == 4) ++*folders;
                else { CHECK(buffer[at + 6] == 8); ++files_found; }
            }
            at += length;
        }
    CHECK(!n);
    runtime_file_close((int)fd);
    return files_found;
}

int main(int argc, char **argv) {
    CHECK(argc == 2);
    char app0[900], user[900], path[1000];
    snprintf(app0, sizeof(app0), "%s/app0", argv[1]);
    snprintf(user, sizeof(user), "%s/user", argv[1]);
    CHECK(!mkdir(argv[1], 0755) || errno == EEXIST);
    CHECK(!mkdir(app0, 0755));
    runtime_file_configure(app0, user);
    snprintf(path, sizeof(path), "%s/data/list", user);
    CHECK(!mkdir(path, 0755));
    int folders;
    CHECK(count("/data/list", &folders) == 0 && folders == 0);
    for (int i = 0; i < 40; ++i) {
        snprintf(path, sizeof(path), "%s/data/list/%s%02d", user, i < 3 ? "folder" : "file", i);
        if (i < 3) CHECK(!mkdir(path, 0755));
        else { FILE *f = fopen(path, "wb"); CHECK(f && !fclose(f)); }
    }
    CHECK(count("/data/list", &folders) == 37 && folders == 3);
    CHECK(open_folder("/data/missing") == -ENOENT);
#ifdef _WIN32
    for (fault_after = 1; fault_after < 42; ++fault_after) CHECK(open_folder("/data/list") == -EACCES);
#else
    /* The folder itself opens on these systems; it must not be handed out as a listing. */
    for (fault_after = 1; fault_after < 42; ++fault_after) {
        char buffer[512];
        int64_t fd = open_folder("/data/list");
        CHECK(fd < 0 || do_getdents((int)fd, buffer, sizeof(buffer), NULL) < 0);
        if (fd >= 0) runtime_file_close((int)fd);
    }
#endif
    fault_after = 0;
    CHECK(count("/data/list", &folders) == 37 && folders == 3);
    fprintf(stderr, "folder listing: all checks passed\n");
    return 0;
}
