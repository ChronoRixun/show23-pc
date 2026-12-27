/* Exercise the real guest IME imports and pad-file reader without a game window. */
#include "runtime.h"
#include "gpu/bbgpu.h"
#include <SDL3/SDL.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "IME regression, line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

static char window_text[64];
static int window_state;
static unsigned confirms;

int bbgpu_text_input_begin(const char *text, const char *prompt) {
    CHECK(!strcmp(prompt, "TEAM NAME"));
    snprintf(window_text, sizeof(window_text), "%s", text);
    window_state = 0;
    return 1;
}
void bbgpu_text_input_accept(void) {
    ++confirms;
    window_state = 1;
}
int bbgpu_text_input_poll(char *text, uint64_t size) {
    snprintf(text, size, "%s", window_text);
    return window_state;
}

// These imports are linked by the uncalled services and pad exports.
uintptr_t bbgpu_resolve(const char *name) { (void)name; abort(); }
int bbgpu_camera_yaw(float *yaw, double *age) { (void)yaw; (void)age; abort(); }
void bbgpu_mouse_configure(int look) { (void)look; }
int bbgpu_mouse_sample(float *x, float *y, uint32_t *buttons, int *wheel) {
    (void)x; (void)y; (void)buttons; (void)wheel; abort();
}
int bbgpu_overlay_captures_input(void) { return window_state == 0; }
void bbgpu_prompts_controller(int device) { (void)device; }
int show23_local_requested(void) { return 0; }
void show23_local_login_seen(void) { abort(); }
long compat_utc_offset(time_t time) { (void)time; abort(); }
void compat_sleep_ns(uint64_t ns) { (void)ns; abort(); }
_Thread_local int runtime_ndgi_open;
int32_t *runtime_errno(void) { abort(); }
int64_t runtime_file_close(int fd) { (void)fd; abort(); }
int64_t runtime_file_open(const char *path, int flags, int mode) {
    (void)path; (void)flags; (void)mode; abort();
}
int64_t runtime_file_read(int fd, void *buffer, uint64_t size) {
    (void)fd; (void)buffer; (void)size; abort();
}
RuntimeSaveDataEntry *runtime_savedata_list(int32_t user, const char *title, const char (*names)[32],
                                           uint32_t count, uint32_t *found) {
    (void)user; (void)title; (void)names; (void)count; (void)found; abort();
}
const char *runtime_savedata_load_label(int32_t user, const char *title, RuntimeSaveDataEntry *entry) {
    (void)user; (void)title; (void)entry; abort();
}
int bbgpu_save_list_begin(const BbGpuSaveRow *rows, uint32_t count, uint32_t selected, int replace) {
    (void)replace;
    (void)rows; (void)count; (void)selected; abort();
}
int bbgpu_save_list_poll(uint32_t pressed) { (void)pressed; abort(); }
void bbgpu_save_list_end(void) { abort(); }
int bbgpu_save_message(const char *title, const char *text, uint32_t code, int load) {
    (void)title; (void)text; (void)code; (void)load; abort();
}
int bbgpu_save_message_input(int pressed) { (void)pressed; return 0; }
int runtime_savedata_failure(int no_space, const char **title, const char **text, int **once) {
    (void)no_space; (void)title; (void)text; (void)once; abort();
}
const char *runtime_symbol(const char *name) { return name; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

typedef struct {
    int32_t user; uint32_t type; uint64_t languages; uint32_t enter_label, input_method;
    void *filter; uint32_t option, max_length; uint16_t *buffer;
    float x, y; uint32_t halign, valign; const uint16_t *placeholder, *title; int8_t reserved[16];
} ImeParam;

static void write_pad(const char *path, const char *text) {
    FILE *file = fopen(path, "w");
    CHECK(file && fputs(text, file) >= 0 && fclose(file) == 0);
    SDL_Delay(30);   // The real reader checks for changes at most every 20 ms.
}

int main(void) {
    ABI int32_t (*init)(const ImeParam *, const void *) =
        (void *)runtime_services_resolve("sceImeDialogInit");
    ABI int32_t (*status)(void) = (void *)runtime_services_resolve("sceImeDialogGetStatus");
    ABI int32_t (*result)(uint32_t *) = (void *)runtime_services_resolve("sceImeDialogGetResult");
    ABI int32_t (*term)(void) = (void *)runtime_services_resolve("sceImeDialogTerm");
    const uint16_t title[] = {'T','E','A','M',' ','N','A','M','E',0};
    uint16_t buffer[64] = {0};
    ImeParam param = {.max_length = 17, .buffer = buffer, .title = title};
    const char *file = getenv("BB_PAD_FILE");
    const char *name = getenv("BB_USER_NAME");
    CHECK(init && status && result && term);

    if (!file) {
        CHECK(init(&param, NULL) == 0 && !strcmp(window_text, name ? name : "Hunter"));
        CHECK(status() == 1 && confirms == 0);
        window_state = 1;   // A normal SDL event confirmed this dialog.
        CHECK(status() == 2 && confirms == 0 && buffer[0] == (name ? name[0] : 'H'));
        puts("launcher text confirmation passed");
        return 0;
    }

    write_pad(file, "cross");
    CHECK(init(&param, NULL) == 0 && !strcmp(window_text, "ShelleyPC"));
    CHECK(status() == 1 && confirms == 0);   // Cross was held when the dialog opened.
    write_pad(file, "");
    CHECK(status() == 1 && confirms == 0);
    strcpy(window_text, "EditedText");      // Accept the current text, including keyboard edits.
    write_pad(file, "cross");
    CHECK(status() == 2 && confirms == 1 && buffer[0] == 'E' && buffer[9] == 't');
    uint32_t end = 99;
    CHECK(result(&end) == 0 && end == 0 && term() == 0);

    buffer[0] = 0;
    CHECK(init(&param, NULL) == 0 && status() == 1 && confirms == 1);
    write_pad(file, "");
    CHECK(status() == 1);
    write_pad(file, "enter");
    CHECK(status() == 2 && confirms == 2 && buffer[0] == 'S');
    CHECK(remove(file) == 0);
    puts("scripted Cross and Enter confirmed current text after a fresh press");
    return 0;
}
