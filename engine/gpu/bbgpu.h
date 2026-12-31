/* C interface of the GPU library (gpu/): shadPS4's Liverpool/Vulkan video core,
 * GnmDriver, VideoOut and kernel event queues, adapted to the native loader. */
#ifndef BBGPU_H
#define BBGPU_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
typedef struct {
    const char *title;          /* window title */
    const char *serial;         /* CUSA id, names the pipeline cache */
    const char *user_dir;       /* pipeline cache/logs directory */
    uint32_t sdk_version;       /* from the eboot's procparam */
    uint32_t psf_attributes;    /* param.sfo ATTRIBUTE */
    int32_t width, height;      /* initial window size */
} BbGpuConfig;
/* Registers kernel event queues (needed with or without graphics). */
void bbgpu_register_kernel(void);
void bbgpu_light_log(void (*event)(int));
int bbgpu_light_spread(void);
int show23_match_running(void);
/* Co-op: the game folder and param.sfo identity for the network and PSN libraries. */
void bbnet_configure(const char *app0, const char *serial, const char *title, const char *app_ver);
/* Creates window, Vulkan device, presenter and GPU command processor. */
int bbgpu_init(const BbGpuConfig *config);
/* Function for an imported NID ("NID#lib#mod"), or 0 when the GPU library does not provide it. */
uintptr_t bbgpu_resolve(const char *scoped_nid);
/* Called first by the loader's SIGSEGV handler: 1 when a GPU page-tracking fault was handled. */
int bbgpu_handle_fault(void *ucontext, void *address);
/* BB_WRITE_LOG=1: prints the logged GPU-side writes to guest memory near the fault. */
void bbgpu_dump_guest_writes(void *ucontext);
/* Keyboard text entry through the game window (IME dialog). begin returns 0 when
 * no window exists; poll returns 0 typing, 1 confirmed, 2 cancelled (UTF-8 text). */
int bbgpu_text_input_begin(const char *initial_utf8, const char *prompt_utf8);
/* Request confirmation of the current text on the window thread. */
void bbgpu_text_input_accept(void);
int bbgpu_text_input_poll(char *out_utf8, uint64_t size);
typedef struct {
    const char *title;
    int64_t modified;
} BbGpuSaveRow;
enum {
    BBGPU_SAVE_UP = 1, BBGPU_SAVE_DOWN = 2, BBGPU_SAVE_CONFIRM = 4, BBGPU_SAVE_CANCEL = 8,
    BBGPU_SAVE_PENDING = -2, BBGPU_SAVE_CANCELLED = -1
};
/* Chooser for loading, or for the save that is replaced when all places are taken. Begin copies the rows. Poll returns
 * pending, cancelled or a row index. */
int bbgpu_save_list_begin(const BbGpuSaveRow *rows, uint32_t count, uint32_t selected, int replace);
int bbgpu_save_list_poll(uint32_t pressed);
void bbgpu_save_list_end(void);
/* The message about a failed save or load (save_message.h). Only stored: it is drawn with the next picture and stays until
 * the player presses OK. 0: not taken, another one is there or this one was just closed. */
int bbgpu_save_message(const char *title, const char *text, uint32_t code, int load);
/* At every read of the pad; pressed: Cross or Circle was just pressed in BB_PAD_FILE. 1: the message was closed since the
 * last call, and the game must not see the button that did it. */
int bbgpu_save_message_input(int pressed);
/* 1 while the in-game settings menu is open: the game's pad input is held neutral. */
int bbgpu_overlay_captures_input(void);
/* Button prompts (button_prompts.cpp), the device used last: 0 keyboard or mouse (pictures of the
 * bound keys), 1 a PlayStation controller (the game's own buttons), 2 an Xbox or other controller
 * (Xbox buttons). */
void bbgpu_prompts_controller(int device);
/* Mouse controls: look=1 captures the cursor while the game window has the focus (relative
 * mode). sample returns the motion (pixels) and wheel steps since the last call and the held
 * buttons (1 left, 2 right, 4 middle, 8 X1, 16 X2); 1 while the cursor is captured. */
void bbgpu_mouse_configure(int look);
/* Heading (degrees, about the vertical axis) of the camera the game last rendered with and how old
 * it is; 0 before the first frame with a known camera. */
int bbgpu_camera_yaw(float *yaw_degrees, double *age_seconds);
int bbgpu_mouse_sample(float *dx, float *dy, uint32_t *buttons, int *wheel);
/* In-game trophy notice (the overlay draws it for a few seconds, one at a time): grade 1 platinum,
 * 2 gold, 3 silver, 4 bronze; png is the trophy's icon (a PNG file) or empty. */
void bbgpu_trophy_notify(int grade, const char *game, const char *name, const void *png, uint64_t png_size);
/* show23-online-spike: MLB The Show 23 (CUSA35521 1.00) local service (gpu/bbnet/show23_local.cpp).
 * request: --show23-local-ca was given (0 ok). verify: title, eboot.bin and preparation record,
 * exits on mismatch. install_trust: the local CA into the main image's trust record. */
int show23_local_request(const char *ca_path);
int show23_local_requested(void);
void show23_local_login_seen(void);
void show23_local_verify(const char *app0, const char *boot_file, const char *serial, const char *app_ver);
void show23_local_install_trust(unsigned char *image, uint64_t bytes_from_record);
/* The direct-mode game-code fixes: with --show23-versus (refuses to start when the code is not
 * the expected one) or the older test switch BB_SHOW23_DIRECT_ACCEPT=1 (leaves the code alone). */
void show23_local_direct_accept(unsigned char *image);
/* Head-to-head (gpu/bbnet/show23_versus.cpp). request/set_port/set_result: the options, 0 ok,
 * otherwise a message in error. finish_options: after all options (0 ok). guest_arg: olHost or
 * olConnect=<host>, NULL without the option. exit: write the final result file now. */
int show23_versus_request(const char *spec, char *error, size_t error_size);
int show23_versus_set_port(const char *text, char *error, size_t error_size);
int show23_versus_set_result(const char *path, char *error, size_t error_size);
int show23_versus_finish_options(int local_requested, char *error, size_t error_size);
int show23_versus_requested(void);
int show23_versus_protocol(void);
const char *show23_versus_guest_arg(void);
void show23_versus_start(unsigned char *image);
void show23_versus_exit(const char *state);
/* Head-to-head from the game's own menus (gpu/bbnet/show23_pvp.cpp): request: the option, 0 ok;
 * requested: given; start: called by show23_local_direct_accept, NULL when started, otherwise
 * the reason it refuses. */
int show23_pvp_request(void);
int show23_pvp_requested(void);
const char *show23_pvp_start(unsigned char *image);
/* Number of symbols registered by the vendored libraries (diagnostics). */
unsigned bbgpu_symbol_count(void);
#ifdef __cplusplus
}
#endif
#endif
