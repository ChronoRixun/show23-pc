// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once
// Set once before guest execution. 0 = graphics submit, 1 = frame boundary.
inline void (*bb_light_event)(int) = nullptr;
