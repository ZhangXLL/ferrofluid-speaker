#include "network_user_settings.h"
#include "mqtt_manager.h"
#include "sdkconfig.h"

#include <string.h>

#if CONFIG_FERROFLUID_MQTT_ENABLED
#ifdef MQTT_MANAGER_HOST_TEST
#include "../tests/mqtt_manager_host.h"
#else
#include <stdio.h>
#include <sys/time.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/idf_additions.h"
#include "freertos/queue.h"
#include "esp_crt_bundle.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "network_clock.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "mqtt_client.h"
#include "esp_heap_caps.h"
#endif
#include "cJSON.h"
#include "app_config.h"
#include "command_dispatcher.h"
#include "mqtt_command_codec.h"
#include "runtime_memory_diag.h"
#if CONFIG_FERROFLUID_NETWORK_CONFIG_ENABLED
#include "network_config.h"
/* Immutable after startup selection; SDK pointers live until client destroy. */
static network_config_t s_endpoint;
#endif
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
#include "device_bridge.h"
typedef struct {command_request_t request;int64_t deadline_us;uint32_t generation;} bridge_job_t;
static QueueHandle_t s_bridge_jobs;
static StaticQueue_t s_bridge_control;
static uint8_t *s_bridge_storage;
static mqtt_command_frame_t s_feedback_frame;
static char s_ha_request_topic[80],s_ha_feedback_topic[80],s_devices_topic[80];
static esp_err_t queue_device_request(const command_request_t *request,int64_t expires_us,void *context);
#endif

#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
static esp_err_t queue_device_request(const command_request_t *request,int64_t expires_us,void *context)
{
    (void)context;
    bridge_job_t job={.request=*request,.deadline_us=expires_us,.generation=request->mqtt_generation};
    return s_bridge_jobs && xQueueSend(s_bridge_jobs,&job,0)==pdTRUE ? ESP_OK : ESP_ERR_NO_MEM;
}
#endif
#if CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED
#include "ha_discovery.h"
static ha_birth_frame_t s_ha_birth;
static uint32_t s_ha_revision;
#endif

static const char *TAG = "mqtt_manager";
static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static mqtt_manager_status_t s_status;
static esp_mqtt_client_handle_t s_client;
static QueueHandle_t s_results;
static StaticQueue_t s_result_control;
static uint8_t *s_result_storage;
static TaskHandle_t s_publisher;
static bool s_starting, s_started;
static bool s_publisher_with_caps;
enum { MQTT_BRIDGE_DEPTH=8, MQTT_RESULT_DEPTH=128, MQTT_PUBLISH_STACK=4096, MQTT_CLIENT_STACK=6144 };
static bool s_network_ready;
static mqtt_command_frame_t s_frame;
static char s_availability[80], s_state_topic[80], s_command_topic[80], s_result_topic[80];

static int64_t unix_ms(void)
{
    struct timeval tv;
    gettimeofday(&tv, NULL);
    return (int64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
}

void mqtt_manager_get_status(mqtt_manager_status_t *status)
{
    if (!status) return;
    portENTER_CRITICAL(&s_lock);
    *status = s_status;
    portEXIT_CRITICAL(&s_lock);
    status->clock_valid = network_clock_is_valid();
}

static bool enqueue_json_bounded(const char *topic, cJSON *json, bool retained,
    uint32_t generation, size_t limit)
{
    if (!json) return false;
    char *body = cJSON_PrintUnformatted(json);
    cJSON_Delete(json);
    if (!body) return false;
    mqtt_manager_status_t snapshot;
    mqtt_manager_get_status(&snapshot);
    bool queued = snapshot.connected && snapshot.generation == generation && strlen(body) <= limit &&
        esp_mqtt_client_enqueue(s_client, topic, body, 0, 1, retained, true) >= 0;
    if (!queued && snapshot.connected && snapshot.generation == generation) {
        if (!retained) {
            portENTER_CRITICAL(&s_lock);
            ++s_status.dropped_results;
            portEXIT_CRITICAL(&s_lock);
        }
        ESP_LOGW(TAG, "发送队列已满或消息无法入队");
    }
    cJSON_free(body);
    return queued;
}

static void enqueue_json(const char *topic, cJSON *json, bool retained, uint32_t generation)
{
    (void)enqueue_json_bounded(topic, json, retained, generation, 768);
}

static void publish_state(void)
{
    mqtt_manager_status_t status;
    mqtt_manager_get_status(&status);
    if (!status.connected) return;
    cJSON *json = cJSON_CreateObject();
    if (!json) return;
    cJSON_AddNumberToObject(json, "schema", 1);
    cJSON_AddStringToObject(json, "device_id", status.device_id);
    cJSON_AddStringToObject(json, "version", APP_VERSION);
    cJSON_AddStringToObject(json, "session_id", status.session_id);
    cJSON_AddNumberToObject(json, "generation", status.generation);
    cJSON_AddBoolToObject(json, "connected", status.connected);
    cJSON_AddBoolToObject(json, "clock_valid", status.clock_valid);
    cJSON_AddNumberToObject(json, "now_unix_ms", status.clock_valid ? (double)unix_ms() : 0);
    cJSON_AddNumberToObject(json, "received", status.received);
    cJSON_AddNumberToObject(json, "rejected", status.rejected);
    cJSON_AddNumberToObject(json, "dropped_results", status.dropped_results);
    cJSON_AddStringToObject(json, "target", "speaker");
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    cJSON_AddStringToObject(json,"catalog",device_catalog_hash());
#endif
    enqueue_json(s_state_topic, json, true, status.generation);
}

static void send_result(const command_result_t *result)
{
    if (!result || result->request.source != COMMAND_SOURCE_MQTT) return;
    mqtt_manager_status_t status;
    mqtt_manager_get_status(&status);
    if (!status.connected || result->request.mqtt_generation != status.generation) return;
    cJSON *json = cJSON_CreateObject();
    if (!json) return;
    cJSON_AddNumberToObject(json, "schema", 1);
    cJSON_AddStringToObject(json, "device_id", status.device_id);
    cJSON_AddStringToObject(json, "session_id", status.session_id);
    cJSON_AddNumberToObject(json, "generation", status.generation);
    cJSON_AddStringToObject(json, "request_id", result->request.request_id);
    cJSON_AddStringToObject(json, "source", "mqtt");
    cJSON_AddStringToObject(json, "target", result->request.target);
    cJSON_AddStringToObject(json, "action", command_intent_name(result->request.intent));
    cJSON_AddStringToObject(json, "status", command_result_status_name(result->status));
    cJSON_AddStringToObject(json, "reason", result->reason);
    cJSON_AddNumberToObject(json, "error", result->error);
    cJSON_AddBoolToObject(json, "duplicate", result->duplicate);
    enqueue_json(s_result_topic, json, false, status.generation);
}

/* 调度器回调只复制结果；MQTT API 的内部锁不能阻塞 UART 调度任务。 */
static void publish_result(const command_result_t *result, void *context)
{
    (void)context;
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    if(result && result->request.intent>=COMMAND_DEVICE_TURN_ON)
        ESP_LOGI(TAG,"设备互联：%s target=%s action=%s status=%s reason=%s",
            result->request.request_id,result->request.target,command_intent_name(result->request.intent),
            command_result_status_name(result->status),result->reason);
#endif
    if (!result || result->request.source != COMMAND_SOURCE_MQTT || !s_results) return;
    if (xQueueSend(s_results, result, 0) != pdTRUE) {
        portENTER_CRITICAL(&s_lock);
        ++s_status.dropped_results;
        portEXIT_CRITICAL(&s_lock);
        ESP_LOGW(TAG, "MQTT 结果队列已满，丢弃结果通知");
    }
}

static void reject_command(const command_request_t *request, const char *reason, esp_err_t error)
{
    portENTER_CRITICAL(&s_lock);
    ++s_status.rejected;
    portEXIT_CRITICAL(&s_lock);
    if (!request || !*request->request_id) return;
    command_result_t result = {
        .request = *request, .status = COMMAND_RESULT_REJECTED, .error = error,
    };
    snprintf(result.reason, sizeof(result.reason), "%s", reason);
    publish_result(&result, NULL);
}

static void set_offline(void)
{
    portENTER_CRITICAL(&s_lock);
    s_status.connected = false;
    uint32_t generation = s_status.generation;
    command_dispatcher_set_mqtt_session(generation, false);
    portEXIT_CRITICAL(&s_lock);
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    device_bridge_session(NULL,generation,false);
#endif
}

static void network_event(void *argument, esp_event_base_t base, int32_t id, void *data)
{
    (void)argument;
    (void)data;
    portENTER_CRITICAL(&s_lock);
    s_network_ready = base == IP_EVENT && id == IP_EVENT_STA_GOT_IP;
    if (base == WIFI_EVENT) {
        s_status.connected = false;
        command_dispatcher_set_mqtt_session(s_status.generation, false);
    }
    uint32_t generation=s_status.generation;
    portEXIT_CRITICAL(&s_lock);
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    if(base==WIFI_EVENT) device_bridge_session(NULL,generation,false);
#else
    (void)generation;
#endif
}

static void mqtt_event(void *argument, esp_event_base_t base, int32_t id, void *data)
{
    (void)argument;
    (void)base;
    esp_mqtt_event_handle_t event = data;
    if (id == MQTT_EVENT_CONNECTED) {
        uint8_t random[16];
        char session[33];
        esp_fill_random(random, sizeof(random));
        for (size_t i = 0; i < sizeof(random); ++i)
            snprintf(session + i * 2, 3, "%02x", random[i]);
        mqtt_command_frame_reset(&s_frame);
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
        mqtt_command_frame_reset(&s_feedback_frame);
#endif
#if CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED
        memset(&s_ha_birth, 0, sizeof(s_ha_birth));
#endif
        portENTER_CRITICAL(&s_lock);
        ++s_status.generation;
        if (!s_status.generation) ++s_status.generation;
        strcpy(s_status.session_id, session);
        s_status.connected = s_network_ready;
#if CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED
        ++s_ha_revision;
#endif
        uint32_t generation = s_status.generation;
        bool online = s_status.connected;
        command_dispatcher_set_mqtt_session(generation, online);
        portEXIT_CRITICAL(&s_lock);
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
        device_bridge_session(session,generation,online);
#endif
        if (!online) return;
        if (esp_mqtt_client_subscribe_single(s_client, s_command_topic, 1) < 0)
            ESP_LOGW(TAG, "命令主题订阅失败");
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
        if(esp_mqtt_client_subscribe_single(s_client,s_ha_feedback_topic,1)<0)
            ESP_LOGW(TAG,"HA反馈主题订阅失败");
#endif
#if CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED
        if (esp_mqtt_client_subscribe_single(s_client, HA_BIRTH_TOPIC, 1) < 0)
            ESP_LOGW(TAG, "HA 上线主题订阅失败");
#endif
        esp_mqtt_client_enqueue(s_client, s_availability, "online", 6, 1, 1, true);
        publish_state();
        ESP_LOGI(TAG, "MQTT 已连接，设备 %s，会话代数 %lu", s_status.device_id, (unsigned long)generation);
        runtime_memory_diag_snapshot("mqtt","connected");
    } else if (id == MQTT_EVENT_DISCONNECTED) {
        set_offline();
        mqtt_command_frame_reset(&s_frame);
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
        mqtt_command_frame_reset(&s_feedback_frame);
#endif
#if CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED
        memset(&s_ha_birth, 0, sizeof(s_ha_birth));
#endif
        ESP_LOGI(TAG, "MQTT 连接已断开，等待后台重连");
    } else if (id == MQTT_EVENT_DATA) {
        mqtt_manager_status_t status;
        mqtt_manager_get_status(&status);
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
        bool feedback_topic=event->current_data_offset==0 && event->topic &&
            event->topic_len==(int)strlen(s_ha_feedback_topic) &&
            !memcmp(event->topic,s_ha_feedback_topic,(size_t)event->topic_len);
        if(feedback_topic || (event->current_data_offset>0 && s_feedback_frame.active)) {
            mqtt_command_frame_reset(&s_frame);
            if(!status.connected || event->qos!=1) {mqtt_command_frame_reset(&s_feedback_frame);return;}
            mqtt_frame_result_t f=mqtt_command_frame_append(&s_feedback_frame,s_ha_feedback_topic,
                event->topic,event->topic_len,event->data,event->data_len,event->total_data_len,
                event->current_data_offset,event->msg_id,event->retain);
            if(f==MQTT_FRAME_COMPLETE && !device_bridge_feedback(s_feedback_frame.data,
                s_feedback_frame.used,status.clock_valid,unix_ms())) ESP_LOGW(TAG,"HA反馈已忽略：格式/会话/时效/关联不符");
            return;
        }
        if(event->current_data_offset==0)mqtt_command_frame_reset(&s_feedback_frame);
#endif
#if CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED
        bool birth_topic = event->current_data_offset == 0 && event->topic &&
            event->topic_len == (int)strlen(HA_BIRTH_TOPIC) &&
            memcmp(event->topic, HA_BIRTH_TOPIC, (size_t)event->topic_len) == 0;
        if (birth_topic || (event->current_data_offset > 0 && s_ha_birth.active)) {
            mqtt_command_frame_reset(&s_frame);
            if (ha_birth_online(&s_ha_birth, event->topic, event->topic_len,
                event->data, event->data_len, event->total_data_len, event->current_data_offset) &&
                status.connected) {
                portENTER_CRITICAL(&s_lock);
                ++s_ha_revision;
                portEXIT_CRITICAL(&s_lock);
            }
            return;
        }
        if (event->current_data_offset == 0) memset(&s_ha_birth, 0, sizeof(s_ha_birth));
#endif
        if (!status.connected || event->qos != 1) {
            mqtt_command_frame_reset(&s_frame);
            reject_command(NULL, "offline_or_qos", ESP_ERR_INVALID_STATE);
            return;
        }
        mqtt_frame_result_t frame = mqtt_command_frame_append(&s_frame, s_command_topic,
            event->topic, event->topic_len, event->data, event->data_len,
            event->total_data_len, event->current_data_offset, event->msg_id, event->retain);
        if (frame == MQTT_FRAME_WAITING) return;
        if (frame == MQTT_FRAME_REJECTED) {
            reject_command(NULL, "invalid_frame", ESP_ERR_INVALID_ARG);
            return;
        }
        portENTER_CRITICAL(&s_lock);
        ++s_status.received;
        portEXIT_CRITICAL(&s_lock);
        command_request_t request;
        const char *reason = mqtt_command_decode(s_frame.data, s_frame.used,
            status.session_id, status.generation, status.clock_valid, unix_ms(), &request);
        if (reason) {
            reject_command(&request, reason, ESP_ERR_INVALID_ARG);
            return;
        }
        esp_err_t result = command_dispatcher_submit(&request);
        if (result != ESP_OK) {
            portENTER_CRITICAL(&s_lock);
            ++s_status.rejected;
            portEXIT_CRITICAL(&s_lock);
        }
    } else if (id == MQTT_EVENT_ERROR) {
        ESP_LOGW(TAG, "MQTT 连接错误，类型 %d", event->error_handle ? event->error_handle->error_type : -1);
    }
}

static void publisher_task(void *argument)
{
    (void)argument;
    /* Stay allocation-free until client_start succeeds. Failure cleanup can
     * delete this dormant task without interrupting JSON/outbox ownership. */
    (void)ulTaskNotifyTake(pdTRUE,portMAX_DELAY);
    int64_t last_state = 0;
#if CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED
    uint32_t published_revision = 0;
    unsigned discovery_index = 0;
    int64_t last_discovery = 0;
#endif
    for (;;) {
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
        bridge_job_t job;
        device_bridge_tick();
        if(xQueueReceive(s_bridge_jobs,&job,0)==pdTRUE) {
            mqtt_manager_status_t snapshot;mqtt_manager_get_status(&snapshot);
            int64_t left_us=job.deadline_us-esp_timer_get_time();
            if(snapshot.connected && snapshot.clock_valid && job.generation==snapshot.generation && left_us>0) {
                cJSON *json=cJSON_CreateObject();
                cJSON_AddNumberToObject(json,"schema",1);
                cJSON_AddStringToObject(json,"request_id",job.request.request_id);
                cJSON_AddStringToObject(json,"session_id",snapshot.session_id);
                cJSON_AddStringToObject(json,"catalog",device_catalog_hash());
                cJSON_AddStringToObject(json,"target",job.request.target);
                cJSON_AddStringToObject(json,"action",command_intent_name(job.request.intent));
                cJSON_AddNumberToObject(json,"expires_at_unix_ms",(double)(unix_ms()+left_us/1000));
                if(!enqueue_json_bounded(s_ha_request_topic,json,false,snapshot.generation,512))
                    command_dispatcher_complete_device(&job.request,COMMAND_RESULT_ERROR,ESP_FAIL,"ha_publish_failed");
            } else command_dispatcher_complete_device(&job.request,COMMAND_RESULT_ERROR,ESP_ERR_INVALID_STATE,"ha_unavailable");
        }
#endif
        command_result_t result;
        if (xQueueReceive(s_results, &result, pdMS_TO_TICKS(100)) == pdTRUE)
            send_result(&result);
        int64_t now = esp_timer_get_time();
        if (now - last_state >= 10000000LL) {
            publish_state();
            last_state = now;
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
            mqtt_manager_status_t snapshot;mqtt_manager_get_status(&snapshot);
            if(snapshot.connected) {
                cJSON *devices=device_bridge_snapshot(snapshot.clock_valid,unix_ms());
                if(devices) {
                    cJSON_AddStringToObject(devices,"session_id",snapshot.session_id);
                    cJSON_AddNumberToObject(devices,"now_unix_ms",snapshot.clock_valid?(double)unix_ms():0);
                    cJSON_AddBoolToObject(devices,"connected",snapshot.connected);
                    enqueue_json_bounded(s_devices_topic,devices,true,snapshot.generation,6144);
                }
            }
#endif
        }
#if CONFIG_FERROFLUID_HA_DISCOVERY_ENABLED
        /* 每秒至多一个发现实体；满队列时留在当前实体，等待后台重试。 */
        if (now - last_discovery >= 1000000LL) {
            last_discovery = now;
            mqtt_manager_status_t snapshot;
            mqtt_manager_get_status(&snapshot);
            portENTER_CRITICAL(&s_lock);
            uint32_t revision = s_ha_revision;
            portEXIT_CRITICAL(&s_lock);
            if (revision != published_revision) {
                published_revision = revision;
                discovery_index = 0;
            }
            if (snapshot.connected && discovery_index < HA_DISCOVERY_ENTITY_COUNT) {
                if (discovery_index == 0) publish_state();
                char topic[HA_DISCOVERY_TOPIC_BYTES];
                cJSON *json = ha_discovery_build(discovery_index, snapshot.device_id, APP_VERSION,
                    topic, sizeof(topic));
                if (enqueue_json_bounded(topic, json, true, snapshot.generation,
                    HA_DISCOVERY_MAX_BYTES)) ++discovery_index;
            }
        }
#endif
    }
}

/* Payload copies are task-only, non-DMA data. Keep FreeRTOS control blocks
 * internal (including their spinlocks); only byte storage goes to PSRAM.
 * Queue depths and both task stacks deliberately retain their original size. */
static QueueHandle_t create_payload_queue(const char *stage, unsigned depth,
    size_t item_bytes, StaticQueue_t *control, uint8_t **storage)
{
    size_t bytes=depth*item_bytes;
#if CONFIG_SPIRAM
    const uint32_t caps=MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT;
#else
    const uint32_t caps=MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT;
#endif
    runtime_memory_diag_begin(MEMORY_DIAG_MQTT,stage,bytes,"queue_payload");
    ESP_LOGI(TAG,"queue_layout stage=%s depth=%u item_bytes=%u control_bytes=%u control=internal_bss payload_caps=0x%x",stage,depth,(unsigned)item_bytes,(unsigned)sizeof(*control),(unsigned)caps);
    *storage=heap_caps_malloc(bytes,caps);
    QueueHandle_t queue=*storage?xQueueCreateStatic(depth,item_bytes,*storage,control):NULL;
    runtime_memory_diag_end(MEMORY_DIAG_MQTT,queue?ESP_OK:ESP_ERR_NO_MEM);
    if(!queue){heap_caps_free(*storage);*storage=NULL;}
    return queue;
}
static bool s_legacy_readdress_plain;
static esp_err_t start_once(void)
{
    /* 即使未配置代理，也让 TTS/远程命令共享真实网络时间。 */
    (void)network_clock_start();
    const char *uri = nus_get()?nus_get()->mqtt_uri:CONFIG_FERROFLUID_MQTT_BROKER_URI;
    const nus_settings_t *user=nus_get();
    const char *username = user?user->mqtt_username:CONFIG_FERROFLUID_MQTT_USERNAME;
    const char *password = user?user->mqtt_password:CONFIG_FERROFLUID_MQTT_PASSWORD;
    bool allow_insecure = user!=NULL;
#if CONFIG_FERROFLUID_MQTT_ALLOW_INSECURE
    allow_insecure = true;
#endif
#if CONFIG_FERROFLUID_NETWORK_CONFIG_ENABLED
    network_config_source_t source;
    esp_err_t selection=network_config_get_effective(&s_endpoint,&source);
    if(selection==ESP_OK){
        if(source==NET_SOURCE_DISABLED){ESP_LOGI(TAG,"NET_CONFIG_DISABLED");return ESP_OK;}
        if(source!=NET_SOURCE_RUNTIME)return ESP_ERR_INVALID_STATE;
        uri=s_endpoint.broker_uri;username=s_endpoint.username;password=s_endpoint.password;
        allow_insecure=s_endpoint.allow_plaintext!=0;
    }else if(selection!=NET_CONFIG_UNCONFIGURED){
        ESP_LOGW(TAG,"NET_CONFIG_REPAIR_REQUIRED");return selection;
    }
#endif
    if (!*uri) {
        ESP_LOGI(TAG, "MQTT 代理未配置，本地功能继续运行");
        return ESP_OK;
    }
    bool tls = strncmp(uri, "mqtts://", 8) == 0;
    bool plain = strncmp(uri, "mqtt://", 7) == 0;
    if (strlen(uri) > 256 || strchr(uri, '@') ||
        (!tls && !(plain && allow_insecure))) {
        ESP_LOGW(TAG, "MQTT 地址无效或未授权明文连接");
        return ESP_ERR_INVALID_ARG;
    }
#if !CONFIG_MBEDTLS_CERTIFICATE_BUNDLE
    if (tls) {
        ESP_LOGW(TAG, "TLS 需要启用证书包校验");
        return ESP_ERR_INVALID_STATE;
    }
#endif
    s_legacy_readdress_plain=plain&&allow_insecure;
    uint8_t mac[6];
    esp_err_t error = esp_read_mac(mac, ESP_MAC_WIFI_STA);
    if (error != ESP_OK) return error;
    char device_id[32];
    snprintf(device_id, sizeof(device_id), "%02x%02x%02x%02x%02x%02x",
        mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
#if CONFIG_FERROFLUID_NETWORK_CONFIG_ENABLED
    if(selection==ESP_OK && strcmp(device_id,s_endpoint.device_id)){
        ESP_LOGW(TAG,"NET_IDENTITY_MISMATCH");return ESP_ERR_INVALID_STATE;
    }
#endif
    portENTER_CRITICAL(&s_lock);
    strcpy(s_status.device_id, device_id);
    portEXIT_CRITICAL(&s_lock);
    snprintf(s_availability, sizeof(s_availability), "ferrofluid/%s/availability", s_status.device_id);
    snprintf(s_state_topic, sizeof(s_state_topic), "ferrofluid/%s/state", s_status.device_id);
    snprintf(s_command_topic, sizeof(s_command_topic), "ferrofluid/%s/cmd", s_status.device_id);
    snprintf(s_result_topic, sizeof(s_result_topic), "ferrofluid/%s/result", s_status.device_id);
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    snprintf(s_ha_request_topic,sizeof(s_ha_request_topic),"ferrofluid/%s/ha/request",device_id);
    snprintf(s_ha_feedback_topic,sizeof(s_ha_feedback_topic),"ferrofluid/%s/ha/feedback",device_id);
    snprintf(s_devices_topic,sizeof(s_devices_topic),"ferrofluid/%s/devices",device_id);
    s_bridge_jobs=create_payload_queue("bridge_queue",MQTT_BRIDGE_DEPTH,sizeof(bridge_job_t),&s_bridge_control,&s_bridge_storage);
    if(!s_bridge_jobs)return ESP_ERR_NO_MEM;
#endif
    esp_mqtt_client_config_t config = {
        .broker.address.uri = uri,
        .credentials.client_id = s_status.device_id,
        .credentials.username = *username ? username : NULL,
        .credentials.authentication.password = *password ? password : NULL,
        .session.protocol_ver = MQTT_PROTOCOL_V_3_1_1,
        .session.disable_clean_session = false,
        .session.keepalive = 20,
        .session.last_will = {.topic = s_availability, .msg = "offline", .msg_len = 7, .qos = 1, .retain = 1},
        .network.reconnect_timeout_ms = 5000,
        .network.timeout_ms = 3000,
        .buffer.size = 1024,
        .buffer.out_size = 1024,
        .outbox.limit = 8192,
        .task.priority = 4,
        .task.stack_size = MQTT_CLIENT_STACK,
#if CONFIG_FERROFLUID_PROVISIONING_ENABLED && CONFIG_SPIRAM
        /* Readdressing restarts the client while the AP and TLS services are live. */
        .task.stack_caps = MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT,
#endif
    };
#if CONFIG_MBEDTLS_CERTIFICATE_BUNDLE
    if (tls) config.broker.verification.crt_bundle_attach = esp_crt_bundle_attach;
#endif
    bool ip_registered=false,wifi_registered=false;
    s_results=create_payload_queue("result_queue",MQTT_RESULT_DEPTH,sizeof(command_result_t),&s_result_control,&s_result_storage);
    if(!s_results){error=ESP_ERR_NO_MEM;goto destroy;}
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    /* Initialize before the client task can deliver CONNECTED/DATA. */
    device_bridge_init(queue_device_request,NULL);
#endif
    /* The SDK owns several allocations; 2048 is the requested RX+TX budget,
     * not a fabricated size for its opaque client. Failed-allocation hook
     * records the exact size/caps of an SDK suballocation if one fails. */
    runtime_memory_diag_begin(MEMORY_DIAG_MQTT,"client_init",2048,"sdk_rx_tx_budget");
    s_client = esp_mqtt_client_init(&config);
    runtime_memory_diag_end(MEMORY_DIAG_MQTT,s_client?ESP_OK:ESP_ERR_NO_MEM);
    if (!s_client) {
        error=ESP_ERR_NO_MEM;goto destroy;
    }
    runtime_memory_diag_begin(MEMORY_DIAG_MQTT,"client_event",0,"sdk_owned");
    error = esp_mqtt_client_register_event(s_client, MQTT_EVENT_ANY, mqtt_event, NULL);
    runtime_memory_diag_end(MEMORY_DIAG_MQTT,error);
    if (error != ESP_OK) goto destroy;
    runtime_memory_diag_begin(MEMORY_DIAG_MQTT,"ip_handler",0,"sdk_owned");
    error = esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, network_event, NULL);
    runtime_memory_diag_end(MEMORY_DIAG_MQTT,error);
    if (error != ESP_OK) goto destroy;
    ip_registered=true;
    runtime_memory_diag_begin(MEMORY_DIAG_MQTT,"wifi_handler",0,"sdk_owned");
    error = esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, network_event, NULL);
    runtime_memory_diag_end(MEMORY_DIAG_MQTT,error);
    if(error!=ESP_OK)goto destroy;
    wifi_registered=true;
    esp_netif_ip_info_t ip;
    wifi_ap_record_t access_point;
    esp_netif_t *station = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    portENTER_CRITICAL(&s_lock);
    s_status.configured = true;
    portEXIT_CRITICAL(&s_lock);
    if (station && esp_wifi_sta_get_ap_info(&access_point) == ESP_OK &&
        esp_netif_get_ip_info(station, &ip) == ESP_OK && ip.ip.addr) {
        portENTER_CRITICAL(&s_lock);
        s_network_ready = true;
        portEXIT_CRITICAL(&s_lock);
    }
    /* S3 RTC fast RAM is internal, byte-addressable and non-DMA. This
     * ordinary publisher needs no DMA stack. Keep all 4096 stack bytes and
     * internal TCB, leaving DMA DRAM for the observed 1600-byte AES staging
     * allocations. Other targets/configurations retain the original layout. */
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED && CONFIG_IDF_TARGET_ESP32S3 && CONFIG_ESP_SYSTEM_ALLOW_RTC_FAST_MEM_AS_HEAP
    const uint32_t stack_caps=MALLOC_CAP_RTCRAM|MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT;
    runtime_memory_diag_begin(MEMORY_DIAG_MQTT,"publisher_task",MQTT_PUBLISH_STACK,"rtc_internal_stack_plus_internal_tcb");
    ESP_LOGI(TAG,"publisher_stack bytes=%u caps=0x%x rtc_free=%u rtc_largest=%u",MQTT_PUBLISH_STACK,(unsigned)stack_caps,
        (unsigned)heap_caps_get_free_size(stack_caps),(unsigned)heap_caps_get_largest_free_block(stack_caps));
    BaseType_t created=xTaskCreateWithCaps(publisher_task,"mqtt_publish",MQTT_PUBLISH_STACK,NULL,3,&s_publisher,stack_caps);
    s_publisher_with_caps=created==pdPASS;
#else
    runtime_memory_diag_begin(MEMORY_DIAG_MQTT,"publisher_task",MQTT_PUBLISH_STACK,"internal_stack_plus_sdk_tcb");
    BaseType_t created=xTaskCreate(publisher_task,"mqtt_publish",MQTT_PUBLISH_STACK,NULL,3,&s_publisher);
#endif
    runtime_memory_diag_end(MEMORY_DIAG_MQTT,created==pdPASS?ESP_OK:ESP_ERR_NO_MEM);
    if (created != pdPASS) {
        error = ESP_ERR_NO_MEM;
        goto destroy;
    }
    runtime_memory_diag_begin(MEMORY_DIAG_MQTT,"client_start",MQTT_CLIENT_STACK,
#if CONFIG_FERROFLUID_PROVISIONING_ENABLED && CONFIG_SPIRAM
        "psram_stack_plus_internal_tcb"
#else
        "internal_stack_plus_sdk_tcb"
#endif
    );
    error = esp_mqtt_client_start(s_client);
    runtime_memory_diag_end(MEMORY_DIAG_MQTT,error);
    if(error!=ESP_OK)goto destroy;
    command_dispatcher_set_result_callback(publish_result, NULL);
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    command_dispatcher_set_device_callback(device_bridge_submit,NULL);
#endif
    xTaskNotifyGive(s_publisher);
    runtime_memory_diag_snapshot("mqtt","started_not_yet_connected");
    return ESP_OK;
destroy:
    if(s_publisher){
        if(s_publisher_with_caps)vTaskDeleteWithCaps(s_publisher);
        else vTaskDelete(s_publisher);
        s_publisher=NULL;
    }
    s_publisher_with_caps=false;
    if(wifi_registered)esp_event_handler_unregister(WIFI_EVENT,WIFI_EVENT_STA_DISCONNECTED,network_event);
    if(ip_registered)esp_event_handler_unregister(IP_EVENT,IP_EVENT_STA_GOT_IP,network_event);
    if(s_client)esp_mqtt_client_destroy(s_client);
    s_client = NULL;
    if(s_results)vQueueDelete(s_results);
    s_results = NULL;
    heap_caps_free(s_result_storage);s_result_storage=NULL;
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    device_bridge_session(NULL,0,false);device_bridge_init(NULL,NULL);
    if(s_bridge_jobs)vQueueDelete(s_bridge_jobs);
    s_bridge_jobs=NULL;
    heap_caps_free(s_bridge_storage);s_bridge_storage=NULL;
#endif
    portENTER_CRITICAL(&s_lock);
    s_status.configured = false;
    s_status.connected = false;
    s_network_ready=false;
    portEXIT_CRITICAL(&s_lock);
    command_dispatcher_set_mqtt_session(s_status.generation,false);
    runtime_memory_diag_snapshot("mqtt","cleanup_complete");
    return error;
}
esp_err_t mqtt_manager_start(void)
{
    portENTER_CRITICAL(&s_lock);
    if(s_started){portEXIT_CRITICAL(&s_lock);return ESP_OK;}
    if(s_starting){portEXIT_CRITICAL(&s_lock);return ESP_ERR_INVALID_STATE;}
    s_starting=true;
    portEXIT_CRITICAL(&s_lock);
    runtime_memory_diag_init();
    esp_err_t result=start_once();
    portENTER_CRITICAL(&s_lock);
    s_started=result==ESP_OK&&s_client!=NULL;s_starting=false;
    portEXIT_CRITICAL(&s_lock);
    return result;
}

#include "network_legacy_mqtt_impl.h"

#else
esp_err_t mqtt_manager_start(void) { return ESP_OK; }
void mqtt_manager_get_status(mqtt_manager_status_t *status)
{
    if (status) memset(status, 0, sizeof(*status));
}
#endif
