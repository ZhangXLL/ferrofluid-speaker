#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif
esp_err_t ff_lab_s3_output_play(uint32_t session, const uint8_t* pcm, size_t bytes,
                                bool (*cancelled)(void), bool* quiescent);
#ifdef __cplusplus
}
#endif
