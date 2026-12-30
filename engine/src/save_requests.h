#ifndef BB_SAVE_REQUESTS_H
#define BB_SAVE_REQUESTS_H

#include <stdint.h>

/* The Show frees a save data request too early when its file worker is faster than the thread that
 * asked: the request starts with a use count of 1 (the worker's), and the caller adds its own only
 * after the create function has queued the request and woken the worker. If the worker finishes in
 * between, the count drops to 0, and the caller goes on with freed memory. The game then hangs at
 * its loading picture or crashes, more easily on a busy PC.
 *
 * The patch lets a request start with both counts and drops the callers' late ones. Returns the
 * number of changed places, 0 for a game without an entry (or BB_SAVE_REQUESTS=0), -1 when a byte
 * is not the expected one; then nothing is changed. */
int save_requests_patch(unsigned char *image, uint64_t image_size, const char *serial, const char *version);

#endif
