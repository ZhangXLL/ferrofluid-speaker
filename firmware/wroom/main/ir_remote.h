#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"
typedef esp_err_t (*ir_remote_reply_t)(const uint8_t *payload,size_t bytes);
esp_err_t ir_remote_init(ir_remote_reply_t reply);
uint32_t ir_remote_boot(void);
void ir_remote_session(uint32_t epoch);
void ir_remote_receive(const uint8_t *payload,size_t bytes);

bool ir_remote_matches(uint32_t epoch);
void ir_remote_receive_revision(const uint8_t *,size_t);
