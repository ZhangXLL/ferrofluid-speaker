#include "system_state.h"

#include "esp_log.h"

static const char *TAG = "system_state";
static EventGroupHandle_t s_event_group;
static system_mode_t s_mode = SYSTEM_MODE_BOOTING;

void system_state_init(void)
{
    s_event_group = xEventGroupCreate();
    configASSERT(s_event_group != NULL);
    ESP_LOGI(TAG, "system state initialized");
}

EventGroupHandle_t system_state_event_group(void)
{
    return s_event_group;
}

void system_state_set_mode(system_mode_t mode)
{
    s_mode = mode;
    ESP_LOGI(TAG, "mode -> %s", system_state_mode_name(mode));
}

system_mode_t system_state_get_mode(void)
{
    return s_mode;
}

const char *system_state_mode_name(system_mode_t mode)
{
    switch (mode) {
    case SYSTEM_MODE_BOOTING: return "booting";
    case SYSTEM_MODE_READY: return "ready";
    case SYSTEM_MODE_WIFI_CONNECTING: return "wifi_connecting";
    case SYSTEM_MODE_WIFI_CONNECTED: return "wifi_connected";
    case SYSTEM_MODE_DEGRADED: return "degraded";
    default: return "unknown";
    }
}
