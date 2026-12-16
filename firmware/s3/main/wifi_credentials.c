#include "wifi_credentials.h"

#include <string.h>
#include <stdint.h>
#include <stddef.h>

#include "nvs.h"

#define WIFI_NVS_NAMESPACE "ff_wifi_v1"

typedef struct {
    uint32_t version;
    wifi_credentials_t credentials;
    uint32_t checksum;
} credential_record_t;

static uint32_t checksum(const credential_record_t *record)
{
    const uint8_t *bytes = (const uint8_t *)record;
    uint32_t crc = UINT32_MAX;
    for (size_t i = 0; i < offsetof(credential_record_t, checksum); i++) {
        crc ^= bytes[i];
        for (unsigned bit = 0; bit < 8; bit++) crc = (crc >> 1) ^ (0xEDB88320U & (0U - (crc & 1U)));
    }
    return ~crc;
}

bool wifi_credentials_valid(const wifi_credentials_t *credentials)
{
    if (!credentials) return false;
    size_t ssid = strnlen(credentials->ssid, sizeof(credentials->ssid));
    size_t pass = strnlen(credentials->password, sizeof(credentials->password));
    if (!ssid || ssid > 32 || pass > 64) return false;
    if (!pass) return true;
    if (pass < 8) return false;
    if (pass == 64) {
        for (size_t i = 0; i < pass; i++) {
            char c = credentials->password[i];
            if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'))) return false;
        }
    }
    return true;
}

static esp_err_t load_record(const char *key, wifi_credentials_t *credentials)
{
    if (!credentials) return ESP_ERR_INVALID_ARG;
    memset(credentials, 0, sizeof(*credentials));
    nvs_handle_t handle;
    esp_err_t err = nvs_open(WIFI_NVS_NAMESPACE, NVS_READONLY, &handle);
    if (err != ESP_OK) return err == ESP_ERR_NVS_NOT_FOUND ? ESP_ERR_NOT_FOUND : err;
    credential_record_t record = {0};
    size_t length = sizeof(record);
    err = nvs_get_blob(handle, key, &record, &length);
    nvs_close(handle);
    if (err == ESP_ERR_NVS_NOT_FOUND) return ESP_ERR_NOT_FOUND;
    if (err != ESP_OK) return err;
    if (length != sizeof(record) || record.version != 1 || record.checksum != checksum(&record) ||
        !wifi_credentials_valid(&record.credentials)) return ESP_ERR_INVALID_STATE;
    *credentials = record.credentials;
    return ESP_OK;
}

static esp_err_t store_record(const char *key, const wifi_credentials_t *credentials)
{
    if (!wifi_credentials_valid(credentials)) return ESP_ERR_INVALID_ARG;
    credential_record_t record = {0};
    record.version = 1;
    memcpy(record.credentials.ssid, credentials->ssid, strlen(credentials->ssid));
    memcpy(record.credentials.password, credentials->password, strlen(credentials->password));
    record.checksum = checksum(&record);
    nvs_handle_t handle;
    esp_err_t err = nvs_open(WIFI_NVS_NAMESPACE, NVS_READWRITE, &handle);
    if (err != ESP_OK) return err;
    err = nvs_set_blob(handle, key, &record, sizeof(record));
    if (err == ESP_OK) err = nvs_commit(handle);
    nvs_close(handle);
    return err;
}

esp_err_t wifi_credentials_load_active(wifi_credentials_t *credentials) { return load_record("active", credentials); }
esp_err_t wifi_credentials_load_pending(wifi_credentials_t *credentials) { return load_record("pending", credentials); }
esp_err_t wifi_credentials_store_pending(const wifi_credentials_t *credentials) { return store_record("pending", credentials); }
bool wifi_credentials_has_active(void) { wifi_credentials_t c; return wifi_credentials_load_active(&c) == ESP_OK; }

esp_err_t wifi_credentials_commit_pending(void)
{
    wifi_credentials_t pending;
    esp_err_t err = wifi_credentials_load_pending(&pending);
    if (err != ESP_OK) return err;
    /* One committed blob is the authority; interrupted cleanup cannot invalidate it. */
    return store_record("active", &pending);
}

esp_err_t wifi_credentials_discard_pending(void)
{
    nvs_handle_t handle;
    esp_err_t err = nvs_open(WIFI_NVS_NAMESPACE, NVS_READWRITE, &handle);
    if (err == ESP_OK) {
        err = nvs_erase_key(handle, "pending");
        if (err == ESP_ERR_NVS_NOT_FOUND) err = ESP_OK;
        if (err == ESP_OK) err = nvs_commit(handle);
        nvs_close(handle);
    }
    return err;
}
