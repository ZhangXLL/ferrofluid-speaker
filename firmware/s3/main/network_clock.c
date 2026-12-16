#include "network_clock.h"
#ifdef NETWORK_CLOCK_HOST_TEST
#include "../tests/network_clock_host.h"
#else
#include "sdkconfig.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#endif
#include <stdio.h>
#include <string.h>
#include <time.h>

static const char *TAG = "network_clock";
static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static bool s_initialized, s_synced;
static int64_t s_sync_us, s_start_us;
static unsigned s_starts, s_servers;
static esp_err_t s_error = ESP_ERR_INVALID_STATE;

bool network_clock_is_valid(void)
{
    portENTER_CRITICAL(&s_lock);
    int64_t now = esp_timer_get_time();
    bool valid = s_synced && now >= s_sync_us && now - s_sync_us < 86400000000LL;
    portEXIT_CRITICAL(&s_lock);
    return valid && time(NULL) >= 1704067200;
}

static void time_synced(struct timeval *tv)
{
    if (!tv || tv->tv_sec < 1704067200) return;
    portENTER_CRITICAL(&s_lock);
    s_synced = true;
    s_sync_us = esp_timer_get_time();
    portEXIT_CRITICAL(&s_lock);
    ESP_LOGI(TAG, "SNTP 校时成功，clock_valid=1 unix=%lld", (long long)tv->tv_sec);
}

static void start_request(void)
{
    esp_err_t error = esp_netif_sntp_start();
    portENTER_CRITICAL(&s_lock);
    s_error = error;
    s_start_us = esp_timer_get_time();
    ++s_starts;
    portEXIT_CRITICAL(&s_lock);
    if (error == ESP_OK) ESP_LOGI(TAG, "SNTP 已发起/重启，等待真实校时（与 MQTT 连接无关）");
    else ESP_LOGW(TAG, "SNTP 启动失败：%s", esp_err_to_name(error));
}

static void got_ip(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg; (void)base; (void)id; (void)data;
    start_request();
}

esp_err_t network_clock_start(void)
{
    portENTER_CRITICAL(&s_lock);
    bool initialized = s_initialized;
    portEXIT_CRITICAL(&s_lock);
    if (initialized) return ESP_OK;
#if CONFIG_FERROFLUID_MQTT_ENABLED
    const char *primary = CONFIG_FERROFLUID_MQTT_NTP_SERVER;
#else
    const char *primary = "pool.ntp.org";
#endif
    if (!*primary) primary = "pool.ntp.org";
    const char *fallback = CONFIG_FERROFLUID_NTP_FALLBACK_SERVER;
    esp_sntp_config_t config = ESP_NETIF_SNTP_DEFAULT_CONFIG(primary);
    config.start = false;
    config.wait_for_sync = false;
    config.sync_cb = time_synced;
#if CONFIG_LWIP_SNTP_MAX_SERVERS > 1
    if (*fallback && strcmp(primary, fallback)) {
        config.servers[config.num_of_servers++] = fallback;
    }
#else
    if (*fallback) ESP_LOGW(TAG, "SNTP 只有一个服务器槽；备用服务器需要 LWIP_SNTP_MAX_SERVERS>=2");
#endif
    esp_err_t error = esp_netif_sntp_init(&config);
    if (error == ESP_OK) {
        error = esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, got_ip, NULL);
        if (error != ESP_OK) esp_netif_sntp_deinit();
    }
    portENTER_CRITICAL(&s_lock);
    s_error = error;
    s_initialized = error == ESP_OK;
    s_servers = error == ESP_OK ? config.num_of_servers : 0;
    portEXIT_CRITICAL(&s_lock);
    if (error != ESP_OK) {
        ESP_LOGW(TAG, "SNTP 初始化失败：%s；时钟保护保持生效", esp_err_to_name(error));
        return error;
    }
    ESP_LOGI(TAG, "SNTP 已配置 %u 个服务器，获得 STA IP 后启动", (unsigned)config.num_of_servers);
    esp_netif_t *station = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    esp_netif_ip_info_t ip;
    if (station && esp_netif_is_netif_up(station) &&
        esp_netif_get_ip_info(station, &ip) == ESP_OK && ip.ip.addr) start_request();
    return ESP_OK;
}

void network_clock_print_status(void)
{
    portENTER_CRITICAL(&s_lock);
    int64_t now = esp_timer_get_time();
    bool initialized = s_initialized, synced = s_synced;
    int64_t age = synced ? (now - s_sync_us) / 1000000 : -1;
    int64_t waiting = s_starts ? (now - s_start_us) / 1000000 : -1;
    unsigned starts = s_starts, servers = s_servers;
    esp_err_t error = s_error;
    portEXIT_CRITICAL(&s_lock);
    printf("SNTP 检查：初始化=%u 启动次数=%u 最近启动秒=%lld 同步过=%u 同步距今秒=%lld unix=%lld clock_valid=%u result=%s\n",
        initialized, starts, (long long)waiting, synced, (long long)age,
        (long long)time(NULL), network_clock_is_valid(), esp_err_to_name(error));
    for (unsigned i = 0; i < servers; ++i) {
        unsigned reach = 0;
        esp_err_t result = esp_netif_sntp_reachability(i, &reach);
        printf("SNTP 服务器[%u]：有效响应历史=0x%02x 查询=%s\n", i, reach, esp_err_to_name(result));
    }
    if (!network_clock_is_valid())
        printf("SNTP 提示：尚无有效同步；检查网络 DNS 和 NTP UDP/123；MQTT 超时另行排查。\n");
}
