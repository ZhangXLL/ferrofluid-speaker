#pragma once

#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"

#define SYSTEM_STATE_WIFI_CONNECTED_BIT BIT0
#define SYSTEM_STATE_WIFI_FAILED_BIT    BIT1
#define SYSTEM_STATE_PWM_READY_BIT      BIT2
#define SYSTEM_STATE_AUDIO_ANALYZER_READY_BIT BIT3
#define SYSTEM_STATE_I2S_INPUT_ACTIVE_BIT     BIT4

typedef enum {
    SYSTEM_MODE_BOOTING = 0,
    SYSTEM_MODE_READY,
    SYSTEM_MODE_WIFI_CONNECTING,
    SYSTEM_MODE_WIFI_CONNECTED,
    SYSTEM_MODE_DEGRADED,
} system_mode_t;

void system_state_init(void);
EventGroupHandle_t system_state_event_group(void);
void system_state_set_mode(system_mode_t mode);
system_mode_t system_state_get_mode(void);
const char *system_state_mode_name(system_mode_t mode);
