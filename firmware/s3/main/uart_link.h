#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

/* Initializes the optional S3-to-WROOM control UART. */
esp_err_t ferrofluid_uart_link_init(void);

bool ferrofluid_uart_link_is_active(void);

/* AVRCP passthrough command codes shared with the WROOM peer. */
enum ferrofluid_uart_avrcp_command {
    FERROFLUID_UART_AVRCP_PLAY = 0x44,
    FERROFLUID_UART_AVRCP_STOP = 0x45,
    FERROFLUID_UART_AVRCP_PAUSE = 0x46,
    FERROFLUID_UART_AVRCP_FORWARD = 0x4B,
    FERROFLUID_UART_AVRCP_BACKWARD = 0x4C,
};

/*
 * Sends one framed command for the WROOM-side AVRCP controller and waits for
 * a matching ACK. The implementation retries an unacknowledged frame up to
 * three times; callers should invoke it from a task, not an ISR.
 */
esp_err_t ferrofluid_uart_link_send_avrcp(uint8_t command);

/* 异步提示音：begin只发布请求；UART任务负责发送，fetch任务轮询完成。 */
bool ferrofluid_uart_prompt_begin(void);
bool ferrofluid_uart_prompt_finished(uint8_t *status);
bool ferrofluid_uart_prompt_played(void);


/* One-shot reviewed IR toggle. No resend after ambiguous delivery. */
esp_err_t ferrofluid_uart_link_send_ir(uint8_t code,int64_t deadline_us);
bool ferrofluid_uart_ir_available(void);

esp_err_t ferrofluid_uart_link_send_ir_revision(uint8_t,uint32_t,uint32_t,int64_t);
esp_err_t ferrofluid_uart_library_request(const uint8_t request[64],uint8_t response[64]);
uint32_t ferrofluid_uart_library_boot(void);
