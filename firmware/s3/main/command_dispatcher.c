#include "command_dispatcher.h"

#include "sdkconfig.h"
#include "esp_timer.h"
#include "esp_random.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"
#include "uart_link.h"
#include "device_catalog.h"
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "ir_library_manager.h"
#endif
#include <stdio.h>
#include <string.h>

#define COMMAND_LOCAL_DEPTH 12
#define COMMAND_REMOTE_DEPTH 12
#define COMMAND_CACHE_DEPTH 64
#define COMMAND_EVENT_DEPTH 128
#define COMMAND_DEFAULT_TTL_MS 10000U
#define COMMAND_CACHE_KEEP_US (30000LL * 1000)

typedef struct {
    command_request_t request;
    int64_t expires_us;
    int cache_index;
} queued_command_t;
typedef struct {
    bool used, terminal;
    command_result_t result;
    int64_t finished_us;
} cache_entry_t;

static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static bool s_ready;
static queued_command_t s_local[COMMAND_LOCAL_DEPTH], s_remote[COMMAND_REMOTE_DEPTH];
static unsigned s_local_head, s_local_count, s_remote_head, s_remote_count;
static command_result_t s_events[COMMAND_EVENT_DEPTH];
static unsigned s_event_head, s_event_count, s_event_reserved;
static cache_entry_t s_cache[COMMAND_CACHE_DEPTH];
static uint32_t s_boot_id, s_boot_nonce;
static uint64_t s_local_seq;
static uint32_t s_mqtt_generation;
static bool s_mqtt_online;
static uint32_t s_dialog_generation;
static int64_t s_dialog_expires_us;
void command_dispatcher_set_dialog_lease(uint32_t generation,int64_t expires_us)
{
    portENTER_CRITICAL(&s_lock);s_dialog_generation=generation;s_dialog_expires_us=expires_us;portEXIT_CRITICAL(&s_lock);
}
static command_result_callback_t s_callback;
static void *s_callback_context;
static command_result_callback_t s_observer;
static void *s_observer_context;
static command_device_callback_t s_device_callback;
static void *s_device_context;
static queued_command_t s_pending_devices[8];
static bool s_pending_used[8];

const char *command_intent_name(command_intent_t intent)
{
    switch (intent) {
    case COMMAND_MUSIC_PLAY: return "play";
    case COMMAND_MUSIC_PAUSE: return "pause";
    case COMMAND_MUSIC_NEXT: return "next";
    case COMMAND_MUSIC_PREVIOUS: return "previous";
    case COMMAND_MUSIC_STOP: return "stop";
    case COMMAND_DEVICE_TURN_ON: return "turn_on";
    case COMMAND_DEVICE_TURN_OFF: return "turn_off";
    case COMMAND_DEVICE_TOGGLE: return "toggle";
    default: return "unknown";
    }
}

const char *command_result_status_name(command_result_status_t status)
{
    switch (status) {
    case COMMAND_RESULT_ACCEPTED: return "accepted";
    case COMMAND_RESULT_ACKNOWLEDGED: return "acknowledged";
    case COMMAND_RESULT_ERROR: return "error";
    case COMMAND_RESULT_TIMEOUT: return "timeout";
    case COMMAND_RESULT_REJECTED: return "rejected";
    default: return "unknown";
    }
}

static command_result_t make_result(const command_request_t *r,
                                    command_result_status_t status,
                                    esp_err_t error, bool duplicate,
                                    const char *reason)
{
    command_result_t out = { .request = *r, .status = status,
        .error = error, .duplicate = duplicate };
    out.request.target[sizeof(out.request.target) - 1] = 0;
    out.request.request_id[sizeof(out.request.request_id) - 1] = 0;
    snprintf(out.reason, sizeof(out.reason), "%s", reason);
    return out;
}

/* Each accepted request reserves its terminal event before entering a queue. */
static void event_push_locked(const command_result_t *r)
{
    s_events[(s_event_head + s_event_count) % COMMAND_EVENT_DEPTH] = *r;
    ++s_event_count;
}

static esp_err_t reject_locked(const command_request_t *r, esp_err_t error,
                              bool duplicate, const char *reason)
{
    if (s_event_count + s_event_reserved < COMMAND_EVENT_DEPTH) {
        command_result_t out = make_result(r, COMMAND_RESULT_REJECTED, error, duplicate, reason);
        event_push_locked(&out);
    }
    return error;
}

static bool valid(const command_request_t *r)
{
    return r && r->source >= COMMAND_SOURCE_VOICE && r->source <= COMMAND_SOURCE_MQTT &&
        r->intent >= COMMAND_MUSIC_PLAY && r->intent <= COMMAND_DEVICE_TOGGLE &&
        memchr(r->target, 0, sizeof(r->target)) &&
        ((r->intent <= COMMAND_MUSIC_STOP && !strcmp(r->target, "speaker")) ||
         (r->intent >= COMMAND_DEVICE_TURN_ON && device_catalog_allows(r->target,
             command_intent_name(r->intent)))) &&
        memchr(r->request_id, 0, sizeof(r->request_id)) && r->request_id[0] &&
        r->ttl_ms <= COMMAND_QUEUE_TTL_MAX_MS;
}

/* Delivery deadlines and MQTT generations are metadata, not action payload. */
static bool same_action(const command_request_t *a, const command_request_t *b)
{
    return a->source == b->source && a->intent == b->intent && !strcmp(a->target, b->target) &&
        a->ir_revision == b->ir_revision && a->ir_crc == b->ir_crc && a->dialog_generation == b->dialog_generation;
}

static int cache_find_locked(const char *id)
{
    for (int i = 0; i < COMMAND_CACHE_DEPTH; ++i)
        if (s_cache[i].used && !strcmp(s_cache[i].result.request.request_id, id)) return i;
    return -1;
}

static int cache_slot_locked(int64_t now)
{
    for (int i = 0; i < COMMAND_CACHE_DEPTH; ++i) {
        if (!s_cache[i].used || (s_cache[i].terminal && now - s_cache[i].finished_us >= COMMAND_CACHE_KEEP_US)) return i;
    }
    return -1;
}

esp_err_t command_dispatcher_submit(const command_request_t *request)
{
#if !CONFIG_FERROFLUID_COMMAND_DISPATCH_ENABLED
    (void)request;
    return ESP_ERR_NOT_SUPPORTED;
#else
    if (!request) return ESP_ERR_INVALID_ARG;
    bool request_valid=valid(request);
    portENTER_CRITICAL(&s_lock);
    esp_err_t error = ESP_OK;
    if (!s_ready) { error = ESP_ERR_INVALID_STATE; goto done; }
    if (!request_valid) { error = reject_locked(request, ESP_ERR_INVALID_ARG, false, "invalid_request"); goto done; }
    command_request_t r = *request;
    if(r.source==COMMAND_SOURCE_VOICE && s_dialog_generation && esp_timer_get_time()<s_dialog_expires_us){
        error=reject_locked(&r,ESP_ERR_INVALID_STATE,false,"dialog_owns_voice");goto done;
    }
    if(r.dialog_generation && (r.dialog_generation!=s_dialog_generation || esp_timer_get_time()>=s_dialog_expires_us)){
        error=reject_locked(&r,ESP_ERR_INVALID_STATE,false,"dialog_expired");goto done;
    }
    if (!r.ttl_ms) r.ttl_ms = COMMAND_DEFAULT_TTL_MS;
    bool mqtt = r.source == COMMAND_SOURCE_MQTT;
    int cache_index = -1;
    if (mqtt) {
        if (!s_mqtt_online || r.mqtt_generation != s_mqtt_generation) {
            error = reject_locked(&r, ESP_ERR_INVALID_STATE, false, "mqtt_generation"); goto done;
        }
        cache_index = cache_find_locked(r.request_id);
        if (cache_index >= 0) {
            if (!same_action(&r, &s_cache[cache_index].result.request)) {
                error = reject_locked(&r, ESP_ERR_INVALID_ARG, true, "request_id_conflict"); goto done;
            }
            if (s_event_count + s_event_reserved >= COMMAND_EVENT_DEPTH) { error = ESP_ERR_NO_MEM; goto done; }
            command_result_t out = s_cache[cache_index].result;
            out.request = r;
            out.duplicate = true;
            snprintf(out.reason, sizeof(out.reason), "duplicate");
            event_push_locked(&out);
            goto done;
        }
        cache_index = cache_slot_locked(esp_timer_get_time());
        if (cache_index < 0) { error = reject_locked(&r, ESP_ERR_NO_MEM, false, "cache_full"); goto done; }
    }
    bool local = r.source == COMMAND_SOURCE_VOICE || r.source == COMMAND_SOURCE_CONSOLE;
    unsigned count = local ? s_local_count : s_remote_count;
    unsigned depth = local ? COMMAND_LOCAL_DEPTH : COMMAND_REMOTE_DEPTH;
    if (count >= depth) { error = reject_locked(&r, ESP_ERR_NO_MEM, false, "queue_full"); goto done; }
    if (s_event_count + s_event_reserved + 2 > COMMAND_EVENT_DEPTH) { error = ESP_ERR_NO_MEM; goto done; }
    queued_command_t q = { .request = r, .expires_us = esp_timer_get_time() + (int64_t)r.ttl_ms * 1000,
        .cache_index = cache_index };
    command_result_t out = make_result(&r, COMMAND_RESULT_ACCEPTED, ESP_OK, false, "accepted");
    if (mqtt) s_cache[cache_index] = (cache_entry_t){ .used = true, .result = out };
    if (local) { s_local[(s_local_head + s_local_count) % COMMAND_LOCAL_DEPTH] = q; ++s_local_count; }
    else { s_remote[(s_remote_head + s_remote_count) % COMMAND_REMOTE_DEPTH] = q; ++s_remote_count; }
    event_push_locked(&out);
    ++s_event_reserved;
done:
    portEXIT_CRITICAL(&s_lock);
    return error;
#endif
}

esp_err_t command_dispatcher_submit_target(command_source_t source, command_intent_t intent,const char *target)
{
    if (!target || strlen(target)>=COMMAND_TARGET_BYTES ||
        (source != COMMAND_SOURCE_VOICE && source != COMMAND_SOURCE_CONSOLE && source != COMMAND_SOURCE_WEB)) return ESP_ERR_INVALID_ARG;
    command_request_t r = { .source = source, .intent = intent, .ttl_ms = COMMAND_DEFAULT_TTL_MS };
    portENTER_CRITICAL(&s_lock);
    if (!s_ready || s_local_seq == UINT64_MAX) { portEXIT_CRITICAL(&s_lock); return ESP_ERR_INVALID_STATE; }
    uint64_t sequence = ++s_local_seq;
    uint32_t boot = s_boot_id, nonce = s_boot_nonce;
    r.mqtt_generation=s_mqtt_generation;
    portEXIT_CRITICAL(&s_lock);
    snprintf(r.request_id, sizeof(r.request_id), "local-%08lx-%08lx-%016llx",
             (unsigned long)boot, (unsigned long)nonce, (unsigned long long)sequence);
    snprintf(r.target, sizeof(r.target), "%s",target);
    return command_dispatcher_submit(&r);
}

esp_err_t command_dispatcher_submit_local(command_source_t source,command_intent_t intent)
{
    return command_dispatcher_submit_target(source,intent,"speaker");
}

static bool execute_one(void)
{
    queued_command_t q;
    command_result_status_t status = COMMAND_RESULT_ACKNOWLEDGED;
    esp_err_t error = ESP_OK;
    const char *reason = "acknowledged";
    portENTER_CRITICAL(&s_lock);
    if (s_local_count) { q = s_local[s_local_head]; s_local_head = (s_local_head + 1) % COMMAND_LOCAL_DEPTH; --s_local_count; }
    else if (s_remote_count) { q = s_remote[s_remote_head]; s_remote_head = (s_remote_head + 1) % COMMAND_REMOTE_DEPTH; --s_remote_count; }
    else { portEXIT_CRITICAL(&s_lock); return false; }
    if (esp_timer_get_time() >= q.expires_us) { status = COMMAND_RESULT_TIMEOUT; error = ESP_ERR_TIMEOUT; reason = "expired"; }
    else if(q.request.source==COMMAND_SOURCE_VOICE && s_dialog_generation && esp_timer_get_time()<s_dialog_expires_us){
        status=COMMAND_RESULT_REJECTED;error=ESP_ERR_INVALID_STATE;reason="dialog_owns_voice";
    }
    else if(q.request.dialog_generation && (q.request.dialog_generation!=s_dialog_generation || esp_timer_get_time()>=s_dialog_expires_us)){
        status=COMMAND_RESULT_REJECTED;error=ESP_ERR_INVALID_STATE;reason="dialog_expired";
    }
    else if (q.request.source == COMMAND_SOURCE_MQTT && (!s_mqtt_online || q.request.mqtt_generation != s_mqtt_generation)) {
        status = COMMAND_RESULT_REJECTED; error = ESP_ERR_INVALID_STATE; reason = "mqtt_generation";
    }
    /* Removing a valid request under this lock is the execution commit point. */
    portEXIT_CRITICAL(&s_lock);
    if (error == ESP_OK && q.request.intent >= COMMAND_DEVICE_TURN_ON) {
        const device_catalog_entry_t *device=device_catalog_find(q.request.target);
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
        uint8_t dynamic_code;uint32_t dynamic_rev,dynamic_crc;
        if(!device&&ir_library_manager_resolve(q.request.target,&dynamic_code,&dynamic_rev,&dynamic_crc)){
            if(q.request.ir_revision && (q.request.ir_revision!=dynamic_rev || q.request.ir_crc!=dynamic_crc))
                error=ESP_ERR_INVALID_STATE;
            else error=ferrofluid_uart_link_send_ir_revision(dynamic_code,dynamic_rev,dynamic_crc,q.expires_us);
            status=error==ESP_OK?COMMAND_RESULT_ACKNOWLEDGED:error==ESP_ERR_TIMEOUT?COMMAND_RESULT_TIMEOUT:COMMAND_RESULT_ERROR;
            reason=error==ESP_OK?"ir_sent":error==ESP_ERR_INVALID_STATE||error==ESP_ERR_NOT_SUPPORTED?"ir_unavailable_or_rejected":"ir_outcome_unknown";
        }else if(!device){error=ESP_ERR_INVALID_STATE;status=COMMAND_RESULT_REJECTED;reason="device_authorization_changed";}else
#endif
        if (device && device->backend==DEVICE_BACKEND_IR) {
            error=ferrofluid_uart_link_send_ir(device->ir_code,q.expires_us);
            status=error==ESP_OK?COMMAND_RESULT_ACKNOWLEDGED:
                error==ESP_ERR_TIMEOUT?COMMAND_RESULT_TIMEOUT:COMMAND_RESULT_ERROR;
            reason=error==ESP_OK?"ir_sent":error==ESP_ERR_INVALID_STATE || error==ESP_ERR_NOT_SUPPORTED?"ir_unavailable_or_rejected":"ir_outcome_unknown";
        } else {
            command_device_callback_t backend;
            void *context;
            int slot = -1;
            portENTER_CRITICAL(&s_lock);
            backend = s_device_callback; context = s_device_context;
            for (int i=0;i<8;++i) if (!s_pending_used[i]) {slot=i;break;}
            if (slot >= 0 && backend) { s_pending_devices[slot]=q; s_pending_used[slot]=true; }
            portEXIT_CRITICAL(&s_lock);
            if (!backend || slot < 0) {
                error = ESP_ERR_NOT_SUPPORTED;
                status = COMMAND_RESULT_REJECTED;
                reason = "device_backend_unavailable";
            } else {
                if(q.expires_us<=esp_timer_get_time()) {
                    command_dispatcher_complete_device(&q.request,COMMAND_RESULT_TIMEOUT,ESP_ERR_TIMEOUT,"expired");
                    return true;
                }
                error = backend(&q.request, q.expires_us, context);
                if (error != ESP_OK)
                    command_dispatcher_complete_device(&q.request,COMMAND_RESULT_ERROR,error,"device_backend_error");
                return true;
            }
        }
    } else if (error == ESP_OK) {
        uint8_t avrcp = FERROFLUID_UART_AVRCP_PLAY;
        switch (q.request.intent) {
        case COMMAND_MUSIC_PAUSE: avrcp = FERROFLUID_UART_AVRCP_PAUSE; break;
        case COMMAND_MUSIC_NEXT: avrcp = FERROFLUID_UART_AVRCP_FORWARD; break;
        case COMMAND_MUSIC_PREVIOUS: avrcp = FERROFLUID_UART_AVRCP_BACKWARD; break;
        case COMMAND_MUSIC_STOP: avrcp = FERROFLUID_UART_AVRCP_STOP; break;
        default: break;
        }
        error = ferrofluid_uart_link_send_avrcp(avrcp);
        if (error != ESP_OK) {
            status = error == ESP_ERR_TIMEOUT ? COMMAND_RESULT_TIMEOUT : COMMAND_RESULT_ERROR;
            reason = error == ESP_ERR_TIMEOUT ? "uart_timeout" : "uart_error";
        }
    }
    command_result_t out = make_result(&q.request, status, error, false, reason);
    portENTER_CRITICAL(&s_lock);
    if (q.cache_index >= 0) {
        s_cache[q.cache_index].result = out;
        s_cache[q.cache_index].terminal = true;
        s_cache[q.cache_index].finished_us = esp_timer_get_time();
    }
    --s_event_reserved;
    event_push_locked(&out);
    portEXIT_CRITICAL(&s_lock);
    return true;
}

bool command_dispatcher_complete_device(const command_request_t *request,
    command_result_status_t status, esp_err_t error, const char *reason)
{
    if (!request || !reason || status<=COMMAND_RESULT_ACCEPTED || status>COMMAND_RESULT_REJECTED) return false;
    bool completed=false;
    portENTER_CRITICAL(&s_lock);
    for (int i=0;i<8;++i) {
        queued_command_t *q=&s_pending_devices[i];
        if (!s_pending_used[i] || strcmp(q->request.request_id,request->request_id) ||
            !same_action(&q->request,request) || q->request.mqtt_generation!=request->mqtt_generation) continue;
        if(status==COMMAND_RESULT_ACKNOWLEDGED &&
            (esp_timer_get_time()>=q->expires_us || !s_mqtt_online || q->request.mqtt_generation!=s_mqtt_generation)) {
            status=COMMAND_RESULT_ERROR;error=ESP_ERR_INVALID_STATE;reason="ha_outcome_unknown";
        }
        command_result_t out=make_result(&q->request,status,error,false,reason);
        if (q->cache_index>=0) {
            s_cache[q->cache_index].result=out;s_cache[q->cache_index].terminal=true;
            s_cache[q->cache_index].finished_us=esp_timer_get_time();
        }
        s_pending_used[i]=false;--s_event_reserved;event_push_locked(&out);completed=true;break;
    }
    portEXIT_CRITICAL(&s_lock);
    return completed;
}

static void expire_devices(void)
{
    for (int i=0;i<8;++i) {
        command_request_t request;
        bool expired=false, offline=false;
        portENTER_CRITICAL(&s_lock);
        if (s_pending_used[i]) {
            request=s_pending_devices[i].request;
            expired=esp_timer_get_time()>=s_pending_devices[i].expires_us;
            offline=!s_mqtt_online || request.mqtt_generation!=s_mqtt_generation;
        }
        portEXIT_CRITICAL(&s_lock);
        if (expired || offline) command_dispatcher_complete_device(&request,
            expired?COMMAND_RESULT_TIMEOUT:COMMAND_RESULT_ERROR,
            expired?ESP_ERR_TIMEOUT:ESP_ERR_INVALID_STATE,
            expired?"ha_result_timeout":"ha_connection_lost");
    }
}

static bool report_one(void)
{
    command_result_t out;
    command_result_callback_t callback;
    void *context;
    command_result_callback_t observer;
    void *observer_context;
    portENTER_CRITICAL(&s_lock);
    if (!s_event_count) { portEXIT_CRITICAL(&s_lock); return false; }
    out = s_events[s_event_head];
    s_event_head = (s_event_head + 1) % COMMAND_EVENT_DEPTH;
    --s_event_count;
    callback = s_callback; context = s_callback_context;
    observer=s_observer;observer_context=s_observer_context;
    portEXIT_CRITICAL(&s_lock);
    if (out.request.source==COMMAND_SOURCE_CONSOLE)
        printf("设备/音乐结果: target=%s action=%s status=%s reason=%s error=%d\n",
            out.request.target,command_intent_name(out.request.intent),command_result_status_name(out.status),out.reason,out.error);
    if (callback) callback(&out, context);
    if (observer) observer(&out, observer_context);
    return true;
}

static void command_task(void *arg)
{
    (void)arg;
    for (;;) { expire_devices(); if (!execute_one()) vTaskDelay(pdMS_TO_TICKS(5)); }
}

static void result_task(void *arg)
{
    (void)arg;
    for (;;) if (!report_one()) vTaskDelay(pdMS_TO_TICKS(5));
}

esp_err_t command_dispatcher_init(void)
{
#if !CONFIG_FERROFLUID_COMMAND_DISPATCH_ENABLED
    return ESP_ERR_NOT_SUPPORTED;
#else
    if (s_ready) return ESP_OK;
    nvs_handle_t nvs;
    esp_err_t error = nvs_open("cmd_ids", NVS_READWRITE, &nvs);
    if (error != ESP_OK) return error;
    uint32_t boot = 0;
    error = nvs_get_u32(nvs, "boot", &boot);
    if (error == ESP_ERR_NVS_NOT_FOUND) error = ESP_OK;
    if (error == ESP_OK && boot == UINT32_MAX) error = ESP_ERR_INVALID_STATE;
    if (error == ESP_OK) error = nvs_set_u32(nvs, "boot", boot + 1);
    if (error == ESP_OK) error = nvs_commit(nvs);
    nvs_close(nvs);
    if (error != ESP_OK) return error;
    s_boot_id = boot + 1; s_boot_nonce = esp_random();
    TaskHandle_t worker = NULL;
    if (xTaskCreate(command_task, "CommandDispatch", 4096, NULL, 8, &worker) != pdPASS) return ESP_ERR_NO_MEM;
    if (xTaskCreate(result_task, "CommandResults", 4096, NULL, 4, NULL) != pdPASS) {
        vTaskDelete(worker); return ESP_ERR_NO_MEM;
    }
    portENTER_CRITICAL(&s_lock); s_ready = true; portEXIT_CRITICAL(&s_lock);
    return ESP_OK;
#endif
}

void command_dispatcher_set_result_callback(command_result_callback_t callback, void *context)
{
    portENTER_CRITICAL(&s_lock); s_callback = callback; s_callback_context = context; portEXIT_CRITICAL(&s_lock);
}
esp_err_t command_dispatcher_add_result_observer(command_result_callback_t callback, void *context)
{
    if(!callback)return ESP_ERR_INVALID_ARG;
    portENTER_CRITICAL(&s_lock);
    bool available=!s_observer || (s_observer==callback && s_observer_context==context);
    if(available){s_observer=callback;s_observer_context=context;}
    portEXIT_CRITICAL(&s_lock);
    return available?ESP_OK:ESP_ERR_INVALID_STATE;
}

void command_dispatcher_set_device_callback(command_device_callback_t callback, void *context)
{
    portENTER_CRITICAL(&s_lock); s_device_callback = callback; s_device_context = context; portEXIT_CRITICAL(&s_lock);
}

void command_dispatcher_set_mqtt_session(uint32_t generation, bool online)
{
    portENTER_CRITICAL(&s_lock); s_mqtt_generation = generation; s_mqtt_online = online; portEXIT_CRITICAL(&s_lock);
}
