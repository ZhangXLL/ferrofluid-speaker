#pragma once

#include <stdbool.h>
#include <stddef.h>
#include "cJSON.h"

#define HA_DISCOVERY_ENTITY_COUNT 6
#define HA_DISCOVERY_MAX_BYTES 1536
#define HA_DISCOVERY_TOPIC_BYTES 128
#define HA_BIRTH_TOPIC "homeassistant/status"

typedef struct {
    size_t used;
    bool active;
    char data[6];
} ha_birth_frame_t;

cJSON *ha_discovery_build(unsigned index, const char *device_id,
    const char *version, char *topic, size_t topic_size);
bool ha_birth_online(ha_birth_frame_t *frame, const char *topic, int topic_length,
    const char *data, int length, int total, int offset);
