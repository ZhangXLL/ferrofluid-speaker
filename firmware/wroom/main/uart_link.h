#pragma once

#include <stdbool.h>

#include "esp_err.h"

/* Initializes the optional WROOM-side UART peer used by the S3 link test.
 * AVRCP command frames are acknowledged with the original request sequence;
 * duplicate request sequences are answered without repeating the action. */
esp_err_t ferrofluid_uart_link_init(void);

bool ferrofluid_uart_link_is_active(void);

