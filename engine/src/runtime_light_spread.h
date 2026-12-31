// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once
#include <stdint.h>
int light_spread_install(unsigned char *image, uint64_t size, const char *serial, const char *version);
void light_spread_event(int flip);
