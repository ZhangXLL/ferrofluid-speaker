#pragma once
#include <stdbool.h>
#include "esp_err.h"

/* 单一 SNTP 所有者；不依赖 MQTT 代理是否配置或连接。 */
esp_err_t network_clock_start(void);
bool network_clock_is_valid(void);
void network_clock_print_status(void);
