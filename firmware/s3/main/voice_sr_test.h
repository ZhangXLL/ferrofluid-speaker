#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* ESP-SR model, AFE/VAD/WakeNet bring-up and optional local command dispatch. */
esp_err_t voice_sr_test_init(void);
bool voice_sr_test_is_active(void);
void voice_sr_test_push_pcm16(const int16_t *samples, size_t count);
