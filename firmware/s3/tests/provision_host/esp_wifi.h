#pragma once
#include "esp_err.h"
#include <stdbool.h>
#include <stdint.h>
typedef struct { int unused; } wifi_init_config_t;
#define WIFI_INIT_CONFIG_DEFAULT() {0}
typedef struct { uint8_t ssid[33]; int8_t rssi; } wifi_ap_record_t;
typedef struct { int unused; } wifi_scan_config_t;
typedef struct {
    struct { uint8_t ssid[32], password[64]; unsigned ssid_len, authmode, max_connection, channel; } ap;
    struct { uint8_t ssid[32], password[64]; struct { unsigned authmode; } threshold; } sta;
} wifi_config_t;
#define WIFI_AUTH_WPA2_PSK 1
#define WIFI_AUTH_OPEN 0
#define WIFI_MODE_STA 1
#define WIFI_MODE_APSTA 2
#define WIFI_IF_AP 1
#define WIFI_IF_STA 0
#define WIFI_STORAGE_RAM 0
#define IP_EVENT_STA_GOT_IP 1
#define WIFI_EVENT_STA_DISCONNECTED 2
#define WIFI_EVENT_SCAN_DONE 3
esp_err_t esp_wifi_init(const wifi_init_config_t *);
esp_err_t esp_wifi_set_storage(int);
esp_err_t esp_wifi_set_mode(int);
esp_err_t esp_wifi_set_config(int, const wifi_config_t *);
esp_err_t esp_wifi_start(void);
esp_err_t esp_wifi_stop(void);
esp_err_t esp_wifi_connect(void);
esp_err_t esp_wifi_disconnect(void);
esp_err_t esp_wifi_scan_start(const wifi_scan_config_t *, bool);
esp_err_t esp_wifi_scan_stop(void);
esp_err_t esp_wifi_sta_get_ap_info(wifi_ap_record_t *);
esp_err_t esp_wifi_scan_get_ap_records(uint16_t *, wifi_ap_record_t *);
