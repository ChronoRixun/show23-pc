#ifndef BB_SHOW23_PREVIEW_H
#define BB_SHOW23_PREVIEW_H

#include <stdbool.h>
#include <stddef.h>

#define SHOW23_FRONTEND_SIZE 9260384

/* Apply the choice preview fix to a private copy of the retail 01.00 asset. */
bool show23_preview_patch(unsigned char *bytes, size_t size);

/* Storylines without its playable part: after a video the screen goes back to the story, as it
 * does after the intro, instead of starting a game or the reward screen. Only for a copy that
 * show23_preview_patch() has verified; changes nothing unless every original word is there. */
bool show23_storylines_patch(unsigned char *bytes, size_t size);

/* The folder of the 01.21 update from an install's game.json ("update": {"path": ...}). */
bool show23_update_path(const char *json, size_t length, char *out, size_t size);

#endif
