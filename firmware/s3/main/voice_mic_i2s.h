#pragma once

#include <stdbool.h>

#include "esp_err.h"

/* 可选INMP441采集链。默认关闭，且不参与音乐分析或电磁铁控制。 */
esp_err_t voice_mic_i2s_init(void);
bool voice_mic_i2s_is_active(void);
