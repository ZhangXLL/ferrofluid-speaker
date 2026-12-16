#pragma once

#include <stdbool.h>

#include "esp_err.h"

/* WROOM 为主机，S3 为只接收从机；PCM 经队列送入 FFT 和受控 PWM 链路。 */
esp_err_t audio_input_i2s_init(void);
bool audio_input_i2s_is_active(void);
