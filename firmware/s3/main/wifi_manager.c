#include "network_user_settings.h"
#include "wifi_manager.h"

#include "app_config.h"
#include "sdkconfig.h"
#if CONFIG_FERROFLUID_WIFI_ENABLED
#include <string.h>
#include "esp_check.h"
#include "system_state.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#endif

static const char *TAG = "wifi";
static esp_timer_handle_t s_reconnect_timer;
static unsigned s_retry_count;
static bool s_started;

static void reconnect_timer_callback(void *arg)
{
    (void)arg;
    esp_err_t err = esp_wifi_connect();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "reconnect request failed: %s", esp_err_to_name(err));
        err = esp_timer_start_once(s_reconnect_timer, 30000000);
        if (err != ESP_OK) ESP_LOGE(TAG, "reconnect timer failed: %s", esp_err_to_name(err));
    }
}

static void wifi_event_handler(void *arg, esp_event_base_t event_base, int32_t event_id, void *event_data)
{
    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        reconnect_timer_callback(NULL);
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        const wifi_event_sta_disconnected_t *event = event_data;
        xEventGroupClearBits(system_state_event_group(), SYSTEM_STATE_WIFI_CONNECTED_BIT);
        xEventGroupSetBits(system_state_event_group(), SYSTEM_STATE_WIFI_FAILED_BIT);
        unsigned delay_s = s_retry_count < APP_WIFI_MAXIMUM_RETRY
                               ? 1U << s_retry_count : 30U;
        if (s_retry_count < APP_WIFI_MAXIMUM_RETRY) s_retry_count++;
        ESP_LOGW(TAG, "disconnected: reason=%u; retry in %u s",
                 event ? (unsigned)event->reason : 0U, delay_s);
        /* A burst of disconnect events must replace, not stack, retries. */
        (void)esp_timer_stop(s_reconnect_timer);
        esp_err_t err = esp_timer_start_once(s_reconnect_timer, (uint64_t)delay_s * 1000000);
        if (err != ESP_OK) ESP_LOGE(TAG, "reconnect timer failed: %s", esp_err_to_name(err));
    } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        s_retry_count = 0;
        (void)esp_timer_stop(s_reconnect_timer);
        xEventGroupClearBits(system_state_event_group(), SYSTEM_STATE_WIFI_FAILED_BIT);
        xEventGroupSetBits(system_state_event_group(), SYSTEM_STATE_WIFI_CONNECTED_BIT);
        const ip_event_got_ip_t *event = event_data;
        ESP_LOGI(TAG, "connected: ip=" IPSTR, IP2STR(&event->ip_info.ip));
    }
}

bool wifi_manager_is_enabled(void)
{
#if CONFIG_FERROFLUID_WIFI_ENABLED
    return (nus_get()?nus_get()->ssid:CONFIG_FERROFLUID_WIFI_SSID)[0] != '\0';
#else
    return false;
#endif
}

esp_err_t wifi_manager_start(void)
{
#if !CONFIG_FERROFLUID_WIFI_ENABLED
    return ESP_OK;
#else
    if (s_started) return ESP_OK;
    if (!wifi_manager_is_enabled()) {
        ESP_LOGW(TAG, "Wi-Fi enabled but SSID is empty; skipping station startup");
        return ESP_ERR_INVALID_ARG;
    }

    ESP_RETURN_ON_ERROR(esp_netif_init(), TAG, "netif init failed");
    ESP_RETURN_ON_ERROR(esp_event_loop_create_default(), TAG, "event loop init failed");
    if (!esp_netif_create_default_wifi_sta()) return ESP_ERR_NO_MEM;

    wifi_init_config_t init_config = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&init_config), TAG, "Wi-Fi init failed");
    ESP_RETURN_ON_ERROR(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL), TAG, "Wi-Fi event registration failed");
    ESP_RETURN_ON_ERROR(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, NULL, NULL), TAG, "IP event registration failed");

    const esp_timer_create_args_t timer_args = {
        .callback = reconnect_timer_callback,
        .name = "wifi_reconnect",
    };
    ESP_RETURN_ON_ERROR(esp_timer_create(&timer_args, &s_reconnect_timer), TAG, "reconnect timer init failed");

    const nus_settings_t *user=nus_get();
    const char *ssid=user?user->ssid:CONFIG_FERROFLUID_WIFI_SSID;
    const char *password=user?user->wifi_password:CONFIG_FERROFLUID_WIFI_PASSWORD;
    wifi_config_t station_config = { 0 };
    if (strlen(ssid) >= sizeof(station_config.sta.ssid) ||
        strlen(password) >= sizeof(station_config.sta.password)) {
        ESP_LOGE(TAG, "Wi-Fi SSID or password exceeds station buffer");
        return ESP_ERR_INVALID_ARG;
    }
    strlcpy((char *)station_config.sta.ssid, ssid, sizeof(station_config.sta.ssid));
    strlcpy((char *)station_config.sta.password, password, sizeof(station_config.sta.password));
    station_config.sta.threshold.authmode = password[0]
                                                ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;

    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), TAG, "set station mode failed");
    ESP_RETURN_ON_ERROR(esp_wifi_set_storage(WIFI_STORAGE_RAM), TAG, "set station storage failed");
    ESP_RETURN_ON_ERROR(esp_wifi_set_config(WIFI_IF_STA, &station_config), TAG, "set station config failed");
    ESP_RETURN_ON_ERROR(esp_wifi_start(), TAG, "start Wi-Fi failed");

    s_started = true;
    ESP_LOGI(TAG, "station started; connecting to configured AP");
    return ESP_OK;
#endif
}
