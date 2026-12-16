#pragma once
#include <stdbool.h>
#include "esp_err.h"
esp_err_t infrared_init(void);
/* Returns false for unknown syntax; never sends automatically. */
bool infrared_console(const char *line);
