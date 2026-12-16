#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#define COMMAND_REQUEST_ID_BYTES 65
#define COMMAND_TARGET_BYTES 33
#define COMMAND_REASON_BYTES 33
#define COMMAND_QUEUE_TTL_MAX_MS 30000U

typedef enum {
    COMMAND_SOURCE_VOICE = 0,
    COMMAND_SOURCE_CONSOLE,
    COMMAND_SOURCE_WEB,
    COMMAND_SOURCE_MQTT,
} command_source_t;

typedef enum {
    COMMAND_MUSIC_PLAY = 1,
    COMMAND_MUSIC_PAUSE,
    COMMAND_MUSIC_NEXT,
    COMMAND_MUSIC_PREVIOUS,
    COMMAND_MUSIC_STOP,
    COMMAND_DEVICE_TURN_ON,
    COMMAND_DEVICE_TURN_OFF,
    COMMAND_DEVICE_TOGGLE,
} command_intent_t;

typedef struct {
    command_source_t source;
    command_intent_t intent;
    char target[COMMAND_TARGET_BYTES];
    char request_id[COMMAND_REQUEST_ID_BYTES];
    uint32_t ttl_ms;
    uint32_t mqtt_generation;
    /* Optional exact dynamic-IR binding; zero keeps original console behavior. */
    uint32_t ir_revision;
    uint32_t ir_crc;
    /* Nonzero only for a private dialog lease; checked again at dequeue. */
    uint32_t dialog_generation;
} command_request_t;

typedef enum {
    COMMAND_RESULT_ACCEPTED = 0,
    COMMAND_RESULT_ACKNOWLEDGED,
    COMMAND_RESULT_ERROR,
    COMMAND_RESULT_TIMEOUT,
    COMMAND_RESULT_REJECTED,
} command_result_status_t;

typedef struct {
    command_request_t request;
    command_result_status_t status;
    esp_err_t error;
    bool duplicate;
    char reason[COMMAND_REASON_BYTES];
} command_result_t;

typedef void (*command_result_callback_t)(const command_result_t *result, void *context);
typedef esp_err_t (*command_device_callback_t)(const command_request_t *request, int64_t deadline_us, void *context);

esp_err_t command_dispatcher_init(void);
/* 未就绪或事件资源耗尽时可能仅返回错误；已接受请求预留终结事件。 */
esp_err_t command_dispatcher_submit(const command_request_t *request);
/* 结果任务在锁外回调；回调应快速返回，并可重新提交请求。 */
void command_dispatcher_set_result_callback(command_result_callback_t callback, void *context);
/* One additive observer; never replaces the existing MQTT result consumer. */
esp_err_t command_dispatcher_add_result_observer(command_result_callback_t callback, void *context);
void command_dispatcher_set_device_callback(command_device_callback_t callback, void *context);
/* 后端快速接受后异步完成；终态不得将提交/发布成功等同HA执行确认。 */
bool command_dispatcher_complete_device(const command_request_t *request,
    command_result_status_t status, esp_err_t error, const char *reason);
/* 仅更新会话状态，不触发回调；出队核验成功的 UART 事务不再撤销。 */
void command_dispatcher_set_mqtt_session(uint32_t generation, bool online);
void command_dispatcher_set_dialog_lease(uint32_t generation, int64_t expires_us);
esp_err_t command_dispatcher_submit_local(command_source_t source, command_intent_t intent);
esp_err_t command_dispatcher_submit_target(command_source_t source,command_intent_t intent,const char *target);
const char *command_intent_name(command_intent_t intent);
const char *command_result_status_name(command_result_status_t status);
