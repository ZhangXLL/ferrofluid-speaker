#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

esp_err_t ferrofluid_avrcp_init(void);
esp_err_t ferrofluid_avrcp_send_passthrough(uint8_t key_code);
bool ferrofluid_avrcp_is_connected(void);
