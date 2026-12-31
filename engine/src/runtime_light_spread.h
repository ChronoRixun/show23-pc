// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* Returns 0 if inactive, 1 if logging (with or without spread), 2 for spread only. */
int light_spread_install(unsigned char *image, uint64_t size, const char *serial, const char *version,
                         int saved, int (*in_match)(void));
void light_spread_event(int flip);
/* A reason to hide the setting, or NULL if the player can change it. */
const char *light_spread_problem(void);
#ifdef __cplusplus
}
#endif
