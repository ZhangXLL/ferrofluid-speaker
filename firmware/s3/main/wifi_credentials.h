#pragma once

#include <stdbool.h>

#include "esp_err.h"

#define WIFI_CREDENTIAL_MAX_SSID 32
#define WIFI_CREDENTIAL_MAX_PASSWORD 64

typedef struct {
    char ssid[WIFI_CREDENTIAL_MAX_SSID + 1];
    char password[WIFI_CREDENTIAL_MAX_PASSWORD + 1];
} wifi_credentials_t;

esp_err_t wifi_credentials_load_active(wifi_credentials_t *credentials);
esp_err_t wifi_credentials_load_pending(wifi_credentials_t *credentials);
esp_err_t wifi_credentials_store_pending(const wifi_credentials_t *credentials);
esp_err_t wifi_credentials_commit_pending(void);
bool wifi_credentials_has_active(void);
esp_err_t wifi_credentials_discard_pending(void);
bool wifi_credentials_valid(const wifi_credentials_t *credentials);
