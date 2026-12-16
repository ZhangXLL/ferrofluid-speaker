#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

typedef struct {
    bool configured;
    bool connected;
    bool clock_valid;
    uint32_t generation;
    uint32_t received;
    uint32_t rejected;
    uint32_t dropped_results;
    char device_id[32];
    char session_id[33];
} mqtt_manager_status_t;

esp_err_t mqtt_manager_start(void);
void mqtt_manager_get_status(mqtt_manager_status_t *status);
