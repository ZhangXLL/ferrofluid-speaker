#pragma once

#include "command_dispatcher.h"
#include "device_catalog.h"
#include "cJSON.h"

typedef struct {
    bool available;
    char state[16];
    int64_t observed_at_ms;
    int64_t received_us;
} device_observation_t;

typedef esp_err_t (*device_bridge_send_t)(const command_request_t *, int64_t expires_us, void *);
void device_bridge_init(device_bridge_send_t send, void *context);
void device_bridge_session(const char *session, uint32_t generation, bool online);
esp_err_t device_bridge_submit(const command_request_t *request, int64_t deadline_us, void *context);
bool device_bridge_feedback(const char *body, size_t length, bool clock_valid, int64_t now_ms);
cJSON *device_bridge_snapshot(bool clock_valid, int64_t now_ms);
void device_bridge_tick(void);
