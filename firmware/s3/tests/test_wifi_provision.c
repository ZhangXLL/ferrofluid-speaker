#include <assert.h>
#include <stdio.h>
#include <string.h>

static size_t strlcpy(char *destination, const char *source, size_t capacity)
{
    size_t length = strlen(source);
    if (capacity) { size_t count = length < capacity - 1 ? length : capacity - 1; memcpy(destination, source, count); destination[count] = 0; }
    return length;
}

/* Exercise the production state transitions with deterministic IDF/RTOS doubles. */
#include "../main/wifi_provision.c"

static int64_t mock_now;
static bool mock_have_active, mock_connected, mock_queue_full, mock_commit_fail;
static unsigned commit_count, connect_count;
static int mock_mode;
static wifi_credentials_t stored_active, stored_pending;
static const nus_settings_t *legacy_settings;
static wifi_config_t mock_station;
static message_t queued;
static bool semaphore_given;

SemaphoreHandle_t xSemaphoreCreateBinary(void) { semaphore_given = false; return &semaphore_given; }
int xSemaphoreTake(SemaphoreHandle_t semaphore, unsigned ticks)
{
    assert(semaphore == &semaphore_given && ticks == portMAX_DELAY);
    assert(queued.type == MESSAGE_STORAGE_JOB);
    worker_step(&queued);
    assert(semaphore_given);
    return pdTRUE;
}
int xSemaphoreGive(SemaphoreHandle_t semaphore)
{
    assert(semaphore == &semaphore_given && !semaphore_given);
    semaphore_given = true;
    return pdTRUE;
}
void vSemaphoreDelete(SemaphoreHandle_t semaphore) { assert(semaphore == &semaphore_given); }
static void storage_job(void *context) { ++*(unsigned *)context; }

int64_t esp_timer_get_time(void) { return mock_now; }
void esp_fill_random(void *data, size_t count) { memset(data, 0x42, count); }
esp_err_t esp_read_mac(uint8_t *mac, int type) { (void)type; memset(mac, 0x12, 6); return ESP_OK; }
const char *esp_err_to_name(esp_err_t err) { (void)err; return "mock_error"; }
QueueHandle_t xQueueCreate(unsigned count, size_t size) { (void)count; (void)size; return (void *)1; }
int xQueueSend(QueueHandle_t q, const void *data, unsigned ticks) { (void)q; (void)ticks; if (mock_queue_full) return 0; queued = *(const message_t *)data; return pdTRUE; }
int xQueueReceive(QueueHandle_t q, void *data, unsigned ticks) { (void)q; (void)data; (void)ticks; return 0; }
int xTaskCreate(void (*fn)(void *), const char *name, unsigned stack, void *arg, unsigned priority, void *handle) { (void)fn; (void)name; (void)stack; (void)arg; (void)priority; (void)handle; return pdPASS; }
EventGroupHandle_t system_state_event_group(void) { return (void *)1; }
void system_state_set_mode(system_mode_t mode) { (void)mode; }
EventBits_t xEventGroupClearBits(EventGroupHandle_t group, EventBits_t bits) { (void)group; return bits; }
EventBits_t xEventGroupSetBits(EventGroupHandle_t group, EventBits_t bits) { (void)group; return bits; }
esp_err_t esp_netif_init(void) { return ESP_OK; }
esp_netif_t *esp_netif_create_default_wifi_sta(void) { return (esp_netif_t *)1; }
esp_netif_t *esp_netif_create_default_wifi_ap(void) { return (esp_netif_t *)2; }
esp_err_t esp_netif_get_ip_info(esp_netif_t *netif, esp_netif_ip_info_t *info) { (void)netif; info->ip.addr = mock_connected ? 1 : 0; return ESP_OK; }
esp_err_t esp_event_loop_create_default(void) { return ESP_OK; }
esp_err_t esp_event_handler_instance_register(esp_event_base_t base, int32_t id, void (*fn)(void *, esp_event_base_t, int32_t, void *), void *arg, void *handle) { (void)base; (void)id; (void)fn; (void)arg; (void)handle; return ESP_OK; }
esp_err_t esp_wifi_init(const wifi_init_config_t *config) { (void)config; return ESP_OK; }
esp_err_t esp_wifi_set_storage(int storage) { (void)storage; return ESP_OK; }
esp_err_t esp_wifi_set_mode(int mode) { mock_mode = mode; return ESP_OK; }
esp_err_t esp_wifi_set_config(int interface, const wifi_config_t *config) { if (interface == WIFI_IF_STA) mock_station = *config; return ESP_OK; }
esp_err_t esp_wifi_start(void) { return ESP_OK; }
esp_err_t esp_wifi_stop(void) { return ESP_OK; }
esp_err_t esp_wifi_connect(void) { connect_count++; return ESP_OK; }
esp_err_t esp_wifi_disconnect(void) { mock_connected = false; return ESP_OK; }
esp_err_t esp_wifi_scan_start(const wifi_scan_config_t *config, bool block) { (void)config; (void)block; return ESP_OK; }
esp_err_t esp_wifi_scan_stop(void) { return ESP_OK; }
esp_err_t esp_wifi_sta_get_ap_info(wifi_ap_record_t *ap) { if (!mock_connected) return ESP_FAIL; memset(ap, 0, sizeof(*ap)); memcpy(ap->ssid, mock_station.sta.ssid, 32); return ESP_OK; }
esp_err_t esp_wifi_scan_get_ap_records(uint16_t *count, wifi_ap_record_t *records) { (void)records; *count = 0; return ESP_OK; }
esp_err_t nvs_open(const char *name, int mode, nvs_handle_t *handle) { (void)name; (void)mode; *handle = 1; return ESP_OK; }
esp_err_t nvs_get_str(nvs_handle_t handle, const char *key, char *value, size_t *size) { (void)handle; (void)key; (void)size; strcpy(value, "0123456789abcdef"); return ESP_OK; }
esp_err_t nvs_set_str(nvs_handle_t handle, const char *key, const char *value) { (void)handle; (void)key; (void)value; return ESP_OK; }
esp_err_t nvs_commit(nvs_handle_t handle) { (void)handle; return ESP_OK; }
void nvs_close(nvs_handle_t handle) { (void)handle; }
bool wifi_credentials_valid(const wifi_credentials_t *credentials) { return credentials && credentials->ssid[0]; }
esp_err_t wifi_credentials_load_active(wifi_credentials_t *credentials) { *credentials = stored_active; return mock_have_active ? ESP_OK : ESP_ERR_NOT_FOUND; }
esp_err_t wifi_credentials_load_pending(wifi_credentials_t *credentials) { *credentials = stored_pending; return stored_pending.ssid[0] ? ESP_OK : ESP_ERR_NOT_FOUND; }
esp_err_t wifi_credentials_store_pending(const wifi_credentials_t *credentials) { stored_pending = *credentials; return ESP_OK; }
esp_err_t wifi_credentials_discard_pending(void) { memset(&stored_pending, 0, sizeof(stored_pending)); return ESP_OK; }
esp_err_t wifi_credentials_commit_pending(void) { if (mock_commit_fail) return ESP_FAIL; stored_active = stored_pending; mock_have_active = true; commit_count++; return ESP_OK; }
bool wifi_credentials_has_active(void) { return mock_have_active; }
const nus_settings_t *nus_get(void) { return legacy_settings; }

static void deliver(void) { message_t message = queued; memset(&queued, 0, sizeof(queued)); worker_step(&message); }
static void advance(int64_t elapsed) { mock_now += elapsed; worker_step(NULL); }
static void connected(void) { mock_connected = true; message_t message = {.type=MESSAGE_IP}; worker_step(&message); }
static void reset(bool with_active)
{
    memset(&s_status, 0, sizeof(s_status)); memset(&s_active, 0, sizeof(s_active)); memset(&s_target, 0, sizeof(s_target));
    s_started = s_have_active = s_candidate = s_ap = s_scanning = s_event_overflow = s_open_queued = false;
    s_phase = PHASE_IDLE; s_session_end = s_switch_at = s_connect_end = s_retry_at = s_close_at = 0; s_retries = 0;
    mock_now = 0; mock_have_active = with_active; mock_connected = mock_queue_full = mock_commit_fail = false;
    commit_count = connect_count = 0;
    strcpy(stored_active.ssid, "old-network"); strcpy(stored_active.password, "password123");
    memset(&stored_pending, 0, sizeof(stored_pending));
    assert(wifi_manager_start() == ESP_OK);
}

int main(void)
{
    wifi_credentials_t candidate = {.ssid="new-network", .password="different123"};
    wifi_provision_status_t status;
    uint32_t request;
    reset(false);
    wifi_provision_get_status(&status);
    assert(status.session_open && !status.has_active && mock_mode == WIFI_MODE_APSTA);
    assert(wifi_provision_submit(&candidate, "wrong", &request) == ESP_ERR_INVALID_STATE);
    assert(wifi_provision_submit(&candidate, status.token, &request) == ESP_OK);
    assert(wifi_provision_submit(&candidate, status.token, &request) == ESP_ERR_INVALID_STATE);
    deliver(); advance(500000);
    assert(commit_count == 0 && !mock_have_active);
    connected(); assert(commit_count == 1 && !strcmp(stored_active.ssid, "new-network"));
    wifi_provision_get_status(&status); assert(!strcmp(status.state, "saved") && status.connected);
    assert(wifi_provision_submit(&candidate, status.token, &request) == ESP_ERR_INVALID_STATE);
    advance(AP_GRACE_US); wifi_provision_get_status(&status); assert(!status.session_open && mock_mode == WIFI_MODE_STA);

    reset(true);
    wifi_provision_get_status(&status);
    assert(status.session_open && status.has_active && mock_mode == WIFI_MODE_APSTA);
    advance(500000); connected();
    wifi_provision_get_status(&status);
    assert(status.session_open && status.connected && !strcmp(status.ssid, "old-network"));
    assert(wifi_provision_submit(&candidate, status.token, &request) == ESP_OK); deliver(); advance(500000);
    advance(CONNECT_US);
    assert(!strcmp(stored_active.ssid, "old-network") && commit_count == 0);
    wifi_provision_get_status(&status); assert(!strcmp(status.error, "connect_timeout") && !status.busy);
    advance(1000000); advance(500000); connected();
    wifi_provision_get_status(&status); assert(status.connected && !strcmp(status.state, "failed") && !strcmp(status.error, "connect_timeout"));
    assert(!strcmp(status.ssid, "old-network"));
    assert(wifi_provision_submit(&candidate, status.token, &request) == ESP_OK); deliver(); advance(500000);
    mock_commit_fail = true; connected();
    assert(!strcmp(stored_active.ssid, "old-network"));
    wifi_provision_get_status(&status); assert(!strcmp(status.error, "save_failed"));

    reset(false); advance(600000000);
    wifi_provision_get_status(&status); assert(!status.session_open && status.token[0] == 0);
    assert(wifi_provision_submit(&candidate, "", &request) == ESP_ERR_INVALID_STATE);
    assert(wifi_provision_open() == ESP_OK); deliver();
    wifi_provision_get_status(&status);
    mock_queue_full = true;
    assert(wifi_provision_submit(&candidate, status.token, &request) == ESP_ERR_NO_MEM);
    wifi_provision_get_status(&status); assert(!status.busy);

    reset(true); advance(500000);
    advance(CONNECT_US);
    wifi_provision_get_status(&status);
    assert(status.session_open && !status.connected && !strcmp(status.error, "connect_timeout"));
    assert(wifi_provision_submit(&candidate, status.token, &request) == ESP_OK);
    deliver(); advance(500000); connected();
    wifi_provision_get_status(&status);
    assert(status.connected && !strcmp(status.state, "saved") && commit_count == 1);
    advance(AP_GRACE_US);
    wifi_provision_get_status(&status);
    assert(!status.session_open && mock_mode == WIFI_MODE_STA);

    reset(true); advance(500000); connected();
    advance(600000000);
    wifi_provision_get_status(&status);
    assert(!status.session_open && status.connected && mock_mode == WIFI_MODE_STA);
    message_t disconnected = {.type=MESSAGE_DISCONNECTED}; mock_connected = false; worker_step(&disconnected);
    advance(31000000); advance(500000);
    wifi_provision_get_status(&status); assert(!status.session_open && mock_mode == WIFI_MODE_STA);
    assert(connect_count > 1);

    const nus_settings_t legacy = {.ssid="legacy-network", .wifi_password="legacy123"};
    legacy_settings = &legacy;
    reset(false); advance(500000); connected();
    wifi_provision_get_status(&status);
    assert(status.has_active && status.session_open && status.connected);
    assert(!strcmp(status.ssid, "legacy-network") && commit_count == 0);
    reset(true); advance(500000); connected();
    wifi_provision_get_status(&status);
    assert(!strcmp(status.ssid, "old-network") && commit_count == 0);
    unsigned jobs_run = 0;
    assert(wifi_provision_run_storage_job(storage_job, &jobs_run) == ESP_OK);
    assert(jobs_run == 1 && status.connected && status.session_open);
    mock_queue_full = true;
    assert(wifi_provision_run_storage_job(storage_job, &jobs_run) == ESP_ERR_NO_MEM);
    assert(jobs_run == 1);
    puts("Provisioning state tests passed: first setup, reachable and unreachable old networks, rollback, timeout, AP expiry and legacy settings.");
    return 0;
}
