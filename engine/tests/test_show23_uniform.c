#define _GNU_SOURCE
#include "runtime.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define HOME "/download0/ARENAUNIFORMS/HOME/GENERATEDUNIFORM.BIN"
#define AWAY "/download0/ARENAUNIFORMS/AWAY/GENERATEDUNIFORM.BIN"
#define STAMP ".readback-v1"
#define BACKUP ".blank-bak"

int32_t *runtime_errno(void) {
    static int32_t error;
    return &error;
}

int32_t runtime_guest_errno(int error) { return error; }

uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

enum { first_record = 0x16e, footer_size = 41 * 4, table = 0xd0, stride = 40 };
static unsigned char fixture[4096];

static void set_le32(unsigned char *p, unsigned value) {
    for (unsigned i = 0; i < 4; ++i) p[i] = (unsigned char)(value >> (8 * i));
}

static size_t make_fixture(unsigned char pixel) {
    const char *const names[] = {"ColorPalette", "jersey-color", "pants-color",
                                 "jersey-normal", "pants-normal"};
    memset(fixture, 0, sizeof(fixture));
    memcpy(fixture, "DUNI\x68\x01\x03", 8);
    unsigned lengths[5], offset = first_record;
    for (unsigned i = 0; i < 5; ++i) {
        unsigned count = i ? 7 : 1;
        unsigned start = table + count * stride;
        unsigned length = start + count * 16;
        unsigned char *record = fixture + offset;
        memcpy(record, "IFF0TX00", 8);
        set_le32(record + 0xc, length);
        set_le32(record + 0x1c, count);
        set_le32(record + 0x8c, count * 16);
        strcpy((char *)record + 0x30, names[i]);
        for (unsigned m = 0; m < count; ++m) {
            set_le32(record + table + m * stride, m * 16);
            set_le32(record + table + m * stride + 4, 16);
            memset(record + start + m * 16, i ? pixel : 1, 16);
        }
        lengths[i] = length;
        offset += length;
    }
    for (unsigned i = 0; i < 5; ++i) set_le32(fixture + offset + i * 4, lengths[i]);
    return offset + footer_size;
}

static void host_write_file(const char *path, const void *data, size_t size) {
    FILE *file = fopen(path, "wb");
    assert(file && fwrite(data, 1, size, file) == size && !fclose(file));
}

static void expect_file(const char *path, const void *data, size_t size) {
    unsigned char actual[sizeof(fixture)];
    FILE *file = fopen(path, "rb");
    assert(file && size <= sizeof(actual));
    assert(fread(actual, 1, sizeof(actual), file) == size && !ferror(file));
    assert(!memcmp(actual, data, size) && !fclose(file));
}

static void guest_write_file(const char *path, const void *data, size_t size) {
    int fd = (int)runtime_file_open(path, 0x601, 0644);
    assert(fd >= 3 && runtime_file_write(fd, data, size) == (int64_t)size);
    assert(!runtime_file_close(fd));
}

int main(int argc, char **argv) {
    assert(argc == 2);
    const char *user = argv[1];
    runtime_file_configure(user, user);
    const char *const dirs[] = {"/download0/ARENAUNIFORMS", "/download0/ARENAUNIFORMS/HOME",
                                 "/download0/ARENAUNIFORMS/AWAY"};
    for (unsigned i = 0; i < 3; ++i) {
        char path[1024];
        assert(!runtime_file_translate(dirs[i], path, sizeof(path)) && !mkdir(path, 0755));
    }
    char home[1024], away[1024], backup[1100], next[1100], stamp[1100];
    assert(!runtime_file_translate(HOME, home, sizeof(home)));
    assert(!runtime_file_translate(AWAY, away, sizeof(away)));
    snprintf(backup, sizeof(backup), "%s" BACKUP, home);
    snprintf(next, sizeof(next), "%s" BACKUP ".1", home);
    snprintf(stamp, sizeof(stamp), "%s" STAMP, home);

    size_t size = make_fixture(0x37);
    host_write_file(home, fixture, size);
    host_write_file(away, "malformed", 9);
    runtime_show23_repair_uniforms("CUSA00000");
    expect_file(home, fixture, size);
    runtime_show23_repair_uniforms("CUSA35521");
    assert(access(home, F_OK) != 0);
    expect_file(backup, fixture, size);
    expect_file(away, "malformed", 9);
    puts("Unstamped nonzero cache migrated, malformed and other-title files preserved");

    guest_write_file(HOME, fixture, size);
    assert(!access(stamp, F_OK));
    for (unsigned launch = 0; launch < 2; ++launch) {
        runtime_show23_repair_uniforms("CUSA35521");
        expect_file(home, fixture, size);
        assert(access(next, F_OK) != 0);
    }
    puts("Fixed-engine cache preserved across two startups");

    make_fixture(0xa9);
    host_write_file(home, fixture, size);
    int fd = (int)runtime_file_open(HOME, 2, 0);
    assert(fd >= 3 && !runtime_file_close(fd));
    runtime_show23_repair_uniforms("CUSA35521");
    assert(access(home, F_OK) != 0);
    expect_file(next, fixture, size);
    make_fixture(0x37);
    expect_file(backup, fixture, size);
    puts("Stale stamp rejected, read-only close does not bless a cache, backups preserved");

    assert(!unlink(away));
    guest_write_file(AWAY, fixture, size);
    runtime_show23_repair_uniforms("CUSA35521");
    expect_file(away, fixture, size);
    snprintf(next, sizeof(next), "%s" BACKUP, away);
    assert(access(next, F_OK) != 0);
    puts("Fresh away cache stamped and preserved");
}
