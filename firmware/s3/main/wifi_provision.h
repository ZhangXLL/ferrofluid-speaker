#pragma once

#include "esp_err.h"
#include "wifi_credentials.h"
#include <stdint.h>

typedef struct {
    bool session_open;
    bool busy;
    bool connected;
    bool has_active;
    uint32_t request_id;
    unsigned seconds_left;
    char state[24];
    char error[32];
    char ssid[33];
    char ip[16];
    char token[33];
} wifi_provision_status_t;

void wifi_provision_get_status(wifi_provision_status_t *status);
esp_err_t wifi_provision_open(void);
esp_err_t wifi_provision_submit(const wifi_credentials_t *credentials, const char *token, uint32_t *request_id);
esp_err_t wifi_provision_scan(void);
esp_err_t wifi_provision_run_storage_job(void (*run)(void *), void *context);
unsigned wifi_provision_scan_results(char ssids[][33], int8_t *rssi, unsigned capacity, bool *scanning);
