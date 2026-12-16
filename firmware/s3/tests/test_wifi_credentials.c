#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "nvs.h"
#include "wifi_credentials.h"

typedef struct { unsigned char bytes[256]; size_t length; } blob_t;
static blob_t active, pending, staged_active, staged_pending;
static bool fail_write, fail_commit;
esp_err_t nvs_open(const char *name, int mode, nvs_handle_t *handle)
{
    assert(strcmp(name, "ff_wifi_v1") == 0);
    *handle = 1;
    if (mode == NVS_READWRITE) { staged_active = active; staged_pending = pending; }
    return ESP_OK;
}
esp_err_t nvs_get_blob(nvs_handle_t h, const char *key, void *data, size_t *length)
{
    (void)h;
    blob_t *blob = !strcmp(key, "active") ? &active : &pending;
    if (!blob->length) return ESP_ERR_NVS_NOT_FOUND;
    if (*length < blob->length) return ESP_ERR_NVS_INVALID_LENGTH;
    memcpy(data, blob->bytes, blob->length); *length = blob->length;
    return ESP_OK;
}
esp_err_t nvs_set_blob(nvs_handle_t h, const char *key, const void *data, size_t length)
{
    (void)h;
    if (fail_write) return ESP_FAIL;
    blob_t *blob = !strcmp(key, "active") ? &staged_active : &staged_pending;
    assert(length <= sizeof(blob->bytes));
    memcpy(blob->bytes, data, length); blob->length = length;
    return ESP_OK;
}
esp_err_t nvs_erase_key(nvs_handle_t h, const char *key)
{
    (void)h; assert(!strcmp(key, "pending")); staged_pending.length = 0; return ESP_OK;
}
esp_err_t nvs_commit(nvs_handle_t h)
{
    (void)h;
    if (fail_commit) return ESP_FAIL;
    active = staged_active; pending = staged_pending; return ESP_OK;
}
void nvs_close(nvs_handle_t h) { (void)h; }

int main(void)
{
    wifi_credentials_t first = {.ssid="old-network", .password="password123"};
    wifi_credentials_t second = {.ssid="new-network", .password="different123"};
    wifi_credentials_t loaded;
    assert(!wifi_credentials_has_active());
    assert(wifi_credentials_store_pending(&first) == ESP_OK);
    assert(!wifi_credentials_has_active());
    assert(wifi_credentials_commit_pending() == ESP_OK);
    assert(wifi_credentials_discard_pending() == ESP_OK);
    assert(wifi_credentials_load_active(&loaded) == ESP_OK && !strcmp(loaded.ssid, first.ssid));
    assert(wifi_credentials_store_pending(&second) == ESP_OK);
    /* Reboot ignores unvalidated pending; discarding it preserves the old active. */
    assert(wifi_credentials_discard_pending() == ESP_OK);
    assert(wifi_credentials_load_active(&loaded) == ESP_OK && !strcmp(loaded.ssid, first.ssid));
    assert(wifi_credentials_store_pending(&second) == ESP_OK);
    fail_write = true;
    assert(wifi_credentials_commit_pending() == ESP_FAIL);
    fail_write = false;
    assert(wifi_credentials_load_active(&loaded) == ESP_OK && !strcmp(loaded.ssid, first.ssid));
    fail_commit = true;
    assert(wifi_credentials_commit_pending() == ESP_FAIL);
    fail_commit = false;
    assert(wifi_credentials_load_active(&loaded) == ESP_OK && !strcmp(loaded.ssid, first.ssid));
    assert(wifi_credentials_commit_pending() == ESP_OK);
    assert(wifi_credentials_load_active(&loaded) == ESP_OK && !strcmp(loaded.ssid, second.ssid));
    /* Interrupted pending cleanup leaves a valid active record. */
    fail_write = true;
    assert(wifi_credentials_has_active());
    fail_write = false;
    active.bytes[8] ^= 1;
    assert(wifi_credentials_load_active(&loaded) == ESP_ERR_INVALID_STATE);
    active.bytes[8] ^= 1;
    active.length--;
    assert(wifi_credentials_load_active(&loaded) == ESP_ERR_INVALID_STATE);
    wifi_credentials_t edge = {.ssid="network", .password="short"};
    assert(!wifi_credentials_valid(&edge));
    edge.password[0] = 0; assert(wifi_credentials_valid(&edge));
    memset(edge.ssid, 's', 32); edge.ssid[32] = 0;
    memset(edge.password, 'a', 64); edge.password[64] = 0;
    assert(wifi_credentials_valid(&edge));
    edge.password[0] = 'g'; assert(!wifi_credentials_valid(&edge));
    memset(edge.ssid, 's', sizeof(edge.ssid)); assert(!wifi_credentials_valid(&edge));
    puts("Wi-Fi credential validation, pending isolation, commit failure and corruption tests passed.");
    return 0;
}
