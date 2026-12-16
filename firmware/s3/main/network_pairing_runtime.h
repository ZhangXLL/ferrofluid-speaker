#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"
#define NPR_CONSOLE_BYTES 12288
/* Called by the existing console owner; no second UART reader is created. */
esp_err_t npr_init(void);
bool npr_console(const char *line);
/* Feed before the owner's ordinary line buffer; true consumes this byte. */
bool npr_console_feed(int character);
/* Network bootstrap accepts only its public metadata and signed time flow. */
char *npr_network_request(const char *json);
/* AP address, Origin and token must be checked by the HTTP owner first. */
char *npr_provision_request(const char *json,const char *token);
esp_err_t npr_network_start(void);
/* AFE observer only: bounded queue send, never changes the original owner. */
void npr_wake_detected(void);

