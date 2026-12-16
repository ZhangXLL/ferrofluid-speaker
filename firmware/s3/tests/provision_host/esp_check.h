#pragma once
#include "esp_err.h"
#define ESP_RETURN_ON_ERROR(expr, tag, message) do { esp_err_t check_result = (expr); if (check_result != ESP_OK) return check_result; } while (0)
