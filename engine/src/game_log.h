#ifndef BB_GAME_LOG_H
#define BB_GAME_LOG_H

#include <stdint.h>

int game_log_patch(unsigned char *image, uint64_t image_size, const char *serial, const char *version);

#endif
