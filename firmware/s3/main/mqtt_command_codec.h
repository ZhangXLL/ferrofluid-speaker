#pragma once

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>
#include "command_dispatcher.h"

#define MQTT_COMMAND_MAX_BYTES 512
struct cJSON;
/* 严格有界对象解析：拒绝零字符、过深JSON、重复或未知字段。 */
struct cJSON *mqtt_json_object(const char *data, size_t length,
    const char *const *fields, size_t count);

typedef struct {
    bool active;
    int message_id;
    size_t used;
    size_t total;
    char data[MQTT_COMMAND_MAX_BYTES + 1];
} mqtt_command_frame_t;

typedef enum {
    MQTT_FRAME_REJECTED = -1,
    MQTT_FRAME_WAITING = 0,
    MQTT_FRAME_COMPLETE = 1,
} mqtt_frame_result_t;

void mqtt_command_frame_reset(mqtt_command_frame_t *frame);
mqtt_frame_result_t mqtt_command_frame_append(mqtt_command_frame_t *frame,
    const char *expected_topic, const char *topic, int topic_length,
    const char *data, int length, int total, int offset, int message_id, bool retained);
const char *mqtt_command_decode(const char *data, size_t length,
    const char *session_id, uint32_t generation, bool clock_valid, int64_t now_ms,
    command_request_t *request);
