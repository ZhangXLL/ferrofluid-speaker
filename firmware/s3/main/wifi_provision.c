#include "wifi_provision.h"
#include "wifi_manager.h"

#include <stdio.h>
#include <string.h>

#include "app_config.h"
#include "esp_check.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_random.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "network_user_settings.h"
#include "nvs.h"
#include "system_state.h"

#define SCAN_LIMIT 16
#define CONNECT_US (30000000LL)
#define AP_GRACE_US (15000000LL)
typedef enum { MESSAGE_OPEN, MESSAGE_SUBMIT, MESSAGE_IP, MESSAGE_DISCONNECTED, MESSAGE_SCAN, MESSAGE_SCAN_DONE,
               MESSAGE_STORAGE_JOB } message_type_t;
typedef struct {
    message_type_t type;
    union {
        wifi_credentials_t credentials;
        struct {
            void (*run)(void *);
            void *context;
            SemaphoreHandle_t done;
        } storage;
    };
} message_t;
typedef enum { PHASE_IDLE, PHASE_SWITCH, PHASE_CONNECT } phase_t;

static const char *TAG = "wifi";
static QueueHandle_t s_queue;
static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static wifi_provision_status_t s_status;
static esp_netif_t *s_sta;
static bool s_started, s_have_active, s_candidate, s_ap, s_scanning, s_event_overflow;
static bool s_open_queued;
static phase_t s_phase;
static wifi_credentials_t s_active, s_target;
static int64_t s_session_end, s_switch_at, s_connect_end, s_retry_at, s_close_at;
static unsigned s_retries;
static wifi_ap_record_t s_scan[SCAN_LIMIT];
static uint16_t s_scan_count;
static char s_ap_name[33], s_ap_password[17];

static void publish(const char *state, const char *error)
{
    portENTER_CRITICAL(&s_lock);
    if (state) strlcpy(s_status.state, state, sizeof(s_status.state));
    if (error) strlcpy(s_status.error, error, sizeof(s_status.error));
    s_status.has_active = s_have_active;
    portEXIT_CRITICAL(&s_lock);
}

void wifi_provision_get_status(wifi_provision_status_t *status)
{
    portENTER_CRITICAL(&s_lock);
    *status = s_status;
    int64_t left = s_session_end - esp_timer_get_time();
    status->seconds_left = status->session_open && left > 0 ? (unsigned)(left / 1000000) : 0;
    portEXIT_CRITICAL(&s_lock);
}

static void make_secret(char *output, unsigned bytes)
{
    uint8_t random[16];
    esp_fill_random(random, bytes);
    for (unsigned i = 0; i < bytes; i++) sprintf(output + 2 * i, "%02x", random[i]);
}

static esp_err_t prepare_ap_identity(void)
{
    uint8_t mac[6];
    ESP_RETURN_ON_ERROR(esp_read_mac(mac, ESP_MAC_WIFI_SOFTAP), TAG, "read AP MAC failed");
    snprintf(s_ap_name, sizeof(s_ap_name), "Ferrofluid-%02X%02X%02X", mac[3], mac[4], mac[5]);
    nvs_handle_t handle;
    ESP_RETURN_ON_ERROR(nvs_open("ff_wifi_v1", NVS_READWRITE, &handle), TAG, "AP identity storage failed");
    size_t length = sizeof(s_ap_password);
    esp_err_t err = nvs_get_str(handle, "ap_password", s_ap_password, &length);
    if (err == ESP_ERR_NVS_NOT_FOUND) {
        make_secret(s_ap_password, 8);
        err = nvs_set_str(handle, "ap_password", s_ap_password);
        if (err == ESP_OK) err = nvs_commit(handle);
    } else if (err == ESP_OK && strlen(s_ap_password) != 16) err = ESP_ERR_INVALID_STATE;
    nvs_close(handle);
    return err;
}

static void set_connected(bool connected)
{
    EventGroupHandle_t events = system_state_event_group();
    if (connected) {
        xEventGroupClearBits(events, SYSTEM_STATE_WIFI_FAILED_BIT);
        xEventGroupSetBits(events, SYSTEM_STATE_WIFI_CONNECTED_BIT);
    } else {
        xEventGroupClearBits(events, SYSTEM_STATE_WIFI_CONNECTED_BIT);
        xEventGroupSetBits(events, SYSTEM_STATE_WIFI_FAILED_BIT);
    }
    portENTER_CRITICAL(&s_lock);
    s_status.connected = connected;
    if (!connected) s_status.ip[0] = 0;
    portEXIT_CRITICAL(&s_lock);
    system_state_set_mode(connected ? SYSTEM_MODE_WIFI_CONNECTED : SYSTEM_MODE_DEGRADED);
}

static void close_session(void)
{
    (void)esp_wifi_scan_stop();
    portENTER_CRITICAL(&s_lock);
    s_status.session_open = false;
    s_scanning = false;
    memset(s_status.token, 0, sizeof(s_status.token));
    portEXIT_CRITICAL(&s_lock);
    s_ap = false;
    s_close_at = 0;
    esp_err_t err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err != ESP_OK) {
        (void)esp_wifi_stop();
        ESP_LOGE(TAG, "AP close failed; Wi-Fi stopped: %s", esp_err_to_name(err));
        publish("error", "ap_close_failed");
    }
}

static esp_err_t open_session(void)
{
    if (s_ap) return ESP_OK;
    wifi_config_t ap = {0};
    memcpy(ap.ap.ssid, s_ap_name, strlen(s_ap_name));
    memcpy(ap.ap.password, s_ap_password, strlen(s_ap_password));
    ap.ap.ssid_len = strlen(s_ap_name);
    ap.ap.authmode = WIFI_AUTH_WPA2_PSK;
    ap.ap.max_connection = 2;
    ap.ap.channel = 1;
    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_APSTA), TAG, "AP mode failed");
    ESP_RETURN_ON_ERROR(esp_wifi_set_config(WIFI_IF_AP, &ap), TAG, "AP config failed");
    char token[33];
    make_secret(token, 16);
    portENTER_CRITICAL(&s_lock);
    s_status.session_open = true;
    s_session_end = esp_timer_get_time() + CONFIG_FERROFLUID_PROVISIONING_TIMEOUT_SECONDS * 1000000LL;
    strlcpy(s_status.token, token, sizeof(s_status.token));
    portEXIT_CRITICAL(&s_lock);
    s_ap = true;
    s_close_at = 0;
    publish("provisioning", "");
    /* USB console is the prototype's physical setup credential delivery channel. */
    printf("\nWi-Fi setup: SSID=%s password=%s URL=http://192.168.4.1/\n", s_ap_name, s_ap_password);
    return ESP_OK;
}

static void schedule_connection(const wifi_credentials_t *credentials, bool candidate)
{
    s_target = *credentials;
    s_candidate = candidate;
    s_phase = PHASE_SWITCH;
    s_retry_at = 0;
    s_switch_at = esp_timer_get_time() + 500000;
    (void)esp_wifi_scan_stop();
    (void)esp_wifi_disconnect();
    set_connected(false);
    wifi_provision_status_t previous;
    wifi_provision_get_status(&previous);
    if (candidate) publish("validating", "");
    else if (s_ap && previous.error[0]) publish("failed", NULL);
    else publish("connecting", "");
}

static void retry_active(void)
{
    if (s_have_active) {
        unsigned delay = s_retries < 5 ? 1U << s_retries++ : 30U;
        s_retry_at = esp_timer_get_time() + delay * 1000000LL;
    }
}

static void connection_failed(const char *error)
{
    bool candidate = s_candidate;
    s_phase = PHASE_IDLE;
    s_candidate = false;
    (void)esp_wifi_disconnect();
    memset(&s_target, 0, sizeof(s_target));
    set_connected(false);
    portENTER_CRITICAL(&s_lock);
    s_status.busy = false;
    portEXIT_CRITICAL(&s_lock);
    if (candidate) {
        (void)wifi_credentials_discard_pending();
        publish("failed", error);
    } else publish("offline", error);
    retry_active();
}

static void got_ip(void)
{
    if (s_phase != PHASE_CONNECT) return;
    wifi_ap_record_t ap;
    esp_netif_ip_info_t info;
    if (esp_wifi_sta_get_ap_info(&ap) != ESP_OK ||
        strncmp((char *)ap.ssid, s_target.ssid, 32) != 0 ||
        esp_netif_get_ip_info(s_sta, &info) != ESP_OK || !info.ip.addr) return;
    if (s_candidate) {
        esp_err_t err = wifi_credentials_commit_pending();
        if (err != ESP_OK) { connection_failed("save_failed"); return; }
        s_active = s_target;
        s_have_active = true;
        (void)wifi_credentials_discard_pending();
        s_close_at = esp_timer_get_time() + AP_GRACE_US;
    }
    bool candidate = s_candidate;
    s_candidate = false;
    s_phase = PHASE_IDLE;
    s_retries = 0;
    s_retry_at = 0;
    portENTER_CRITICAL(&s_lock);
    s_status.busy = false;
    snprintf(s_status.ip, sizeof(s_status.ip), IPSTR, IP2STR(&info.ip));
    strlcpy(s_status.ssid, s_target.ssid, sizeof(s_status.ssid));
    portEXIT_CRITICAL(&s_lock);
    set_connected(true);
    /* Keep a failed candidate's result visible while reconnecting the old active. */
    wifi_provision_status_t previous;
    wifi_provision_get_status(&previous);
    publish(candidate ? "saved" : (s_ap && previous.error[0] ? "failed" : "online"), candidate ? "" : NULL);
    ESP_LOGI(TAG, "connected: ip=" IPSTR, IP2STR(&info.ip));
    memset(&s_target, 0, sizeof(s_target));
}

static void event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg; (void)data;
    message_t message = {0};
    if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) message.type = MESSAGE_IP;
    else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) message.type = MESSAGE_DISCONNECTED;
    else if (base == WIFI_EVENT && id == WIFI_EVENT_SCAN_DONE) message.type = MESSAGE_SCAN_DONE;
    else return;
    if (xQueueSend(s_queue, &message, 0) != pdTRUE) {
        portENTER_CRITICAL(&s_lock);
        s_event_overflow = true;
        portEXIT_CRITICAL(&s_lock);
    }
}

static void worker_step(message_t *incoming)
{
        if (incoming) {
            message_t message = *incoming;
            switch (message.type) {
            case MESSAGE_OPEN:
                if (open_session() != ESP_OK) { close_session(); publish("error", "ap_start_failed"); }
                portENTER_CRITICAL(&s_lock);
                s_open_queued = false;
                portEXIT_CRITICAL(&s_lock);
                break;
            case MESSAGE_SUBMIT:
                if (!s_ap || esp_timer_get_time() >= s_session_end) {
                    portENTER_CRITICAL(&s_lock);
                    s_status.busy = false;
                    portEXIT_CRITICAL(&s_lock);
                    publish("failed", "session_expired");
                } else if (wifi_credentials_store_pending(&message.credentials) != ESP_OK) {
                    portENTER_CRITICAL(&s_lock);
                    s_status.busy = false;
                    portEXIT_CRITICAL(&s_lock);
                    publish("failed", "save_failed");
                } else schedule_connection(&message.credentials, true);
                break;
            case MESSAGE_IP: got_ip(); break;
            case MESSAGE_DISCONNECTED:
                set_connected(false);
                if (s_phase == PHASE_IDLE) { publish(s_ap ? NULL : "offline", NULL); retry_active(); }
                /* Candidate failures remain bounded by the 30s validation deadline. */
                break;
            case MESSAGE_SCAN: {
                wifi_scan_config_t config = {0};
                esp_err_t err = esp_wifi_scan_start(&config, false);
                if (err != ESP_OK) {
                    portENTER_CRITICAL(&s_lock); s_scanning = false; portEXIT_CRITICAL(&s_lock);
                }
                break;
            }
            case MESSAGE_SCAN_DONE: {
                wifi_ap_record_t records[SCAN_LIMIT] = {0};
                uint16_t count = SCAN_LIMIT;
                if (esp_wifi_scan_get_ap_records(&count, records) != ESP_OK) count = 0;
                portENTER_CRITICAL(&s_lock);
                memcpy(s_scan, records, sizeof(records)); s_scan_count = count; s_scanning = false;
                portEXIT_CRITICAL(&s_lock);
                break;
            }
            case MESSAGE_STORAGE_JOB:
                message.storage.run(message.storage.context);
                xSemaphoreGive(message.storage.done);
                break;
            }
            memset(&message, 0, sizeof(message));
        }
        int64_t now = esp_timer_get_time();
        portENTER_CRITICAL(&s_lock);
        bool overflow = s_event_overflow; s_event_overflow = false;
        portEXIT_CRITICAL(&s_lock);
        if (overflow) connection_failed("event_overflow");
        if (s_ap && ((s_close_at && now >= s_close_at) || now >= s_session_end)) {
            if (s_candidate) connection_failed("session_expired");
            close_session();
        }
        if (s_phase == PHASE_SWITCH && now >= s_switch_at) {
            wifi_config_t station = {0};
            memcpy(station.sta.ssid, s_target.ssid, strlen(s_target.ssid));
            memcpy(station.sta.password, s_target.password, strlen(s_target.password));
            station.sta.threshold.authmode = s_target.password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
            s_phase = PHASE_CONNECT;
            s_connect_end = now + CONNECT_US;
            if (esp_wifi_set_config(WIFI_IF_STA, &station) != ESP_OK || esp_wifi_connect() != ESP_OK)
                connection_failed("connect_failed");
        }
        if (s_phase == PHASE_CONNECT && now >= s_connect_end) connection_failed("connect_timeout");
        if (s_phase == PHASE_IDLE && s_retry_at && now >= s_retry_at) schedule_connection(&s_active, false);
}

static void worker(void *arg)
{
    (void)arg;
    for (;;) {
        message_t message;
        if (xQueueReceive(s_queue, &message, pdMS_TO_TICKS(100)) == pdTRUE) {
            worker_step(&message);
            memset(&message, 0, sizeof(message));
        } else worker_step(NULL);
    }
}

static esp_err_t load_active_credentials(void)
{
    esp_err_t err = wifi_credentials_load_active(&s_active);
    if (err == ESP_ERR_NOT_FOUND) {
        const nus_settings_t *user = nus_get();
        strlcpy(s_active.ssid, user ? user->ssid : CONFIG_FERROFLUID_WIFI_SSID, sizeof(s_active.ssid));
        strlcpy(s_active.password, user ? user->wifi_password : CONFIG_FERROFLUID_WIFI_PASSWORD,
                sizeof(s_active.password));
        if (!wifi_credentials_valid(&s_active)) return ESP_OK;
    } else if (err != ESP_OK) {
        return err;
    }
    s_have_active = true;
    return ESP_OK;
}

bool wifi_manager_is_enabled(void) { return true; }

esp_err_t wifi_manager_start(void)
{
    if (s_started) return ESP_OK;
    ESP_RETURN_ON_ERROR(esp_netif_init(), TAG, "netif init failed");
    ESP_RETURN_ON_ERROR(esp_event_loop_create_default(), TAG, "event loop init failed");
    s_sta = esp_netif_create_default_wifi_sta();
    if (!s_sta || !esp_netif_create_default_wifi_ap()) return ESP_ERR_NO_MEM;
    wifi_init_config_t config = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&config), TAG, "Wi-Fi init failed");
    ESP_RETURN_ON_ERROR(esp_wifi_set_storage(WIFI_STORAGE_RAM), TAG, "Wi-Fi RAM storage failed");
    ESP_RETURN_ON_ERROR(prepare_ap_identity(), TAG, "AP identity unavailable");
    ESP_RETURN_ON_ERROR(load_active_credentials(), TAG, "saved Wi-Fi unavailable");
    ESP_RETURN_ON_ERROR(wifi_credentials_discard_pending(), TAG, "pending cleanup failed");
    s_queue = xQueueCreate(12, sizeof(message_t));
    if (!s_queue) return ESP_ERR_NO_MEM;
    ESP_RETURN_ON_ERROR(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, event_handler, NULL, NULL), TAG, "Wi-Fi handler failed");
    ESP_RETURN_ON_ERROR(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, event_handler, NULL, NULL), TAG, "IP handler failed");
    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), TAG, "STA mode failed");
    ESP_RETURN_ON_ERROR(open_session(), TAG, "startup setup AP failed");
    ESP_RETURN_ON_ERROR(esp_wifi_start(), TAG, "Wi-Fi start failed");
    if (s_have_active) schedule_connection(&s_active, false);
    if (xTaskCreate(worker, "wifi_config", 6144, NULL, 3, NULL) != pdPASS) {
        (void)esp_wifi_stop();
        return ESP_ERR_NO_MEM;
    }
    s_started = true;
    publish(NULL, NULL);
    return ESP_OK;
}

esp_err_t wifi_provision_open(void)
{
    if (!s_started) return ESP_ERR_INVALID_STATE;
    message_t message = {.type = MESSAGE_OPEN};
    portENTER_CRITICAL(&s_lock);
    bool allowed = !s_status.busy && !s_status.session_open && !s_open_queued;
    if (allowed) s_open_queued = true;
    portEXIT_CRITICAL(&s_lock);
    if (!allowed) return ESP_ERR_INVALID_STATE;
    if (xQueueSend(s_queue, &message, 0) == pdTRUE) return ESP_OK;
    portENTER_CRITICAL(&s_lock); s_open_queued = false; portEXIT_CRITICAL(&s_lock);
    return ESP_ERR_NO_MEM;
}

esp_err_t wifi_provision_submit(const wifi_credentials_t *credentials, const char *token, uint32_t *request_id)
{
    if (!s_started || !token || !request_id || !wifi_credentials_valid(credentials)) return ESP_ERR_INVALID_ARG;
    message_t message = {.type = MESSAGE_SUBMIT, .credentials = *credentials};
    portENTER_CRITICAL(&s_lock);
    bool allowed = s_status.session_open && esp_timer_get_time() < s_session_end &&
                   !s_status.busy && !s_scanning && strcmp(s_status.state, "saved") != 0 && strcmp(token, s_status.token) == 0;
    if (allowed) { s_status.busy = true; *request_id = ++s_status.request_id; }
    portEXIT_CRITICAL(&s_lock);
    if (!allowed) return ESP_ERR_INVALID_STATE;
    if (xQueueSend(s_queue, &message, 0) == pdTRUE) return ESP_OK;
    portENTER_CRITICAL(&s_lock); s_status.busy = false; portEXIT_CRITICAL(&s_lock);
    return ESP_ERR_NO_MEM;
}

/* Flash operations need an internal stack. The caller retains the job until completion. */
esp_err_t wifi_provision_run_storage_job(void (*run)(void *), void *context)
{
    if (!s_started) return ESP_ERR_INVALID_STATE;
    SemaphoreHandle_t done = xSemaphoreCreateBinary();
    if (!done) return ESP_ERR_NO_MEM;
    message_t message = {.type = MESSAGE_STORAGE_JOB, .storage = {run, context, done}};
    bool queued = xQueueSend(s_queue, &message, 0) == pdTRUE;
    if (queued) xSemaphoreTake(done, portMAX_DELAY);
    vSemaphoreDelete(done);
    return queued ? ESP_OK : ESP_ERR_NO_MEM;
}

esp_err_t wifi_provision_scan(void)
{
    if (!s_started) return ESP_ERR_INVALID_STATE;
    message_t message = {.type = MESSAGE_SCAN};
    portENTER_CRITICAL(&s_lock);
    bool allowed = s_status.session_open && !s_status.busy && !s_scanning;
    if (allowed) s_scanning = true;
    portEXIT_CRITICAL(&s_lock);
    if (!allowed) return ESP_ERR_INVALID_STATE;
    if (xQueueSend(s_queue, &message, 0) == pdTRUE) return ESP_OK;
    portENTER_CRITICAL(&s_lock); s_scanning = false; portEXIT_CRITICAL(&s_lock);
    return ESP_ERR_NO_MEM;
}

unsigned wifi_provision_scan_results(char ssids[][33], int8_t *rssi, unsigned capacity, bool *scanning)
{
    portENTER_CRITICAL(&s_lock);
    unsigned count = s_scan_count < capacity ? s_scan_count : capacity;
    *scanning = s_scanning;
    for (unsigned i = 0; i < count; i++) {
        memcpy(ssids[i], s_scan[i].ssid, 32); ssids[i][32] = 0; rssi[i] = s_scan[i].rssi;
    }
    portEXIT_CRITICAL(&s_lock);
    return count;
}
