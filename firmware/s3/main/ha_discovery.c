#include "ha_discovery.h"

#include <stdio.h>
#include <string.h>

typedef struct {
    const char *component;
    const char *key;
    const char *name;
    const char *value_template;
    const char *icon;
} entity_t;

static const entity_t entities[HA_DISCOVERY_ENTITY_COUNT] = {
    {"binary_sensor", "online", "在线", "{{ 'ON' if value_json.connected else 'OFF' }}", "mdi:lan-connect"},
    {"binary_sensor", "clock", "校时有效", "{{ 'ON' if value_json.clock_valid else 'OFF' }}", "mdi:clock-check-outline"},
    {"sensor", "session", "命令会话", "{{ value_json.session_id }}", "mdi:identifier"},
    {"sensor", "received", "已接收命令", "{{ value_json.received }}", "mdi:counter"},
    {"sensor", "rejected", "已拒绝命令", "{{ value_json.rejected }}", "mdi:cancel"},
    {"sensor", "dropped_results", "丢弃结果", "{{ value_json.dropped_results }}", "mdi:alert-outline"},
};

static bool valid_id(const char *id)
{
    if (!id || strlen(id) != 12) return false;
    return strspn(id, "0123456789abcdef") == 12;
}

cJSON *ha_discovery_build(unsigned index, const char *device_id,
    const char *version, char *topic, size_t topic_size)
{
    if (index >= HA_DISCOVERY_ENTITY_COUNT || !valid_id(device_id) ||
        !version || strlen(version) > 64 || !topic || !topic_size) return NULL;
    const entity_t *entity = &entities[index];
    int count = snprintf(topic, topic_size, "homeassistant/%s/ferrofluid_%s/%s/config",
        entity->component, device_id, entity->key);
    if (count < 0 || (size_t)count >= topic_size) return NULL;

    char state[80], availability[80], unique[96], default_id[112], identifier[64];
    snprintf(state, sizeof(state), "ferrofluid/%s/state", device_id);
    snprintf(availability, sizeof(availability), "ferrofluid/%s/availability", device_id);
    snprintf(unique, sizeof(unique), "ferrofluid_%s_%s", device_id, entity->key);
    snprintf(default_id, sizeof(default_id), "%s.%s", entity->component, unique);
    snprintf(identifier, sizeof(identifier), "ferrofluid_%s", device_id);

    cJSON *json = cJSON_CreateObject();
    if (!json) return NULL;
    if (!cJSON_AddStringToObject(json, "name", entity->name) ||
        !cJSON_AddStringToObject(json, "unique_id", unique) ||
        !cJSON_AddStringToObject(json, "default_entity_id", default_id) ||
        !cJSON_AddStringToObject(json, "state_topic", state) ||
        !cJSON_AddStringToObject(json, "availability_topic", availability) ||
        !cJSON_AddStringToObject(json, "value_template", entity->value_template) ||
        !cJSON_AddStringToObject(json, "icon", entity->icon) ||
        !cJSON_AddStringToObject(json, "entity_category", "diagnostic") ||
        !cJSON_AddNumberToObject(json, "qos", 1) ||
        !cJSON_AddNumberToObject(json, "expire_after", 35)) goto failed;
    if (index == 0 && !cJSON_AddStringToObject(json, "device_class", "connectivity")) goto failed;
    if (index == 2 && !cJSON_AddStringToObject(json, "json_attributes_topic", state)) goto failed;
    cJSON *device = cJSON_AddObjectToObject(json, "device");
    if (!device) goto failed;
    cJSON *identifiers = cJSON_AddArrayToObject(device, "identifiers");
    cJSON *identifier_json = cJSON_CreateString(identifier);
    if (!identifiers || !identifier_json) {
        cJSON_Delete(identifier_json);
        goto failed;
    }
    if (!cJSON_AddItemToArray(identifiers, identifier_json)) {
        cJSON_Delete(identifier_json);
        goto failed;
    }
    if (!cJSON_AddStringToObject(device, "name", "磁流体互联音响") ||
        !cJSON_AddStringToObject(device, "manufacturer", "磁流体音响项目") ||
        !cJSON_AddStringToObject(device, "model", "ESP32-S3 + WROOM") ||
        !cJSON_AddStringToObject(device, "sw_version", version)) goto failed;
    return json;
failed:
    cJSON_Delete(json);
    return NULL;
}

bool ha_birth_online(ha_birth_frame_t *frame, const char *topic, int topic_length,
    const char *data, int length, int total, int offset)
{
    if (!frame) return false;
    if (offset == 0) {
        memset(frame, 0, sizeof(*frame));
        if (!topic || topic_length != (int)strlen(HA_BIRTH_TOPIC) ||
            memcmp(topic, HA_BIRTH_TOPIC, (size_t)topic_length)) return false;
        frame->active = true;
    }
    if (!frame->active || !data || total != 6 || length <= 0 || offset < 0 ||
        (size_t)offset != frame->used || (size_t)length > sizeof(frame->data) - frame->used ||
        (offset && topic_length && (!topic || topic_length != (int)strlen(HA_BIRTH_TOPIC) ||
            memcmp(topic, HA_BIRTH_TOPIC, (size_t)topic_length)))) {
        memset(frame, 0, sizeof(*frame));
        return false;
    }
    memcpy(frame->data + frame->used, data, (size_t)length);
    frame->used += (size_t)length;
    if (frame->used != sizeof(frame->data)) return false;
    bool online = memcmp(frame->data, "online", sizeof(frame->data)) == 0;
    memset(frame, 0, sizeof(*frame));
    return online;
}
