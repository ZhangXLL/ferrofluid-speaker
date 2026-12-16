#pragma once
#include "esp_err.h"
#include <stdbool.h>

typedef struct {
    unsigned schema;
    char setup_id[33];
    char ssid[33], wifi_password[64];
    char mqtt_uri[64], mqtt_username[65], mqtt_password[129];
    char tts_app_id[65], tts_api_key[129], tts_api_secret[129], tts_voice[65];
} nus_settings_t;

esp_err_t nus_init(void);
const nus_settings_t *nus_get(void);
bool nus_configured(void);
esp_err_t nus_validate(const nus_settings_t *);
esp_err_t nus_install(const nus_settings_t *);
