#pragma once
#include "ir_frame.h"
/* Read-only Flash codebook; does not change the manually learned RAM frame. */
bool ir_codes_load(uint8_t id, ir_frame_t *frame);
