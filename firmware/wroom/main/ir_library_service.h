#pragma once
#include "esp_err.h"
#include "ir_library.h"
typedef esp_err_t (*il_reply_t)(const uint8_t *, size_t);
esp_err_t ir_library_service_init(il_reply_t);
void ir_library_service_receive(const uint8_t *, size_t);
bool ir_library_service_ready(void);
bool ir_library_service_load(uint8_t, uint32_t, uint32_t, ir_frame_t *);
