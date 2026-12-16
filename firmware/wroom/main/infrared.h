#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"
esp_err_t infrared_init(void);
/* Returns false for unknown syntax; never sends automatically. */
bool infrared_console(const char *line);

/* Remote execution uses reviewed Flash code id, with no automatic retries. */
typedef void (*infrared_result_cb_t)(uint32_t epoch,uint32_t transaction,uint8_t code,esp_err_t result);
void infrared_cancel_code_session(uint32_t epoch);
esp_err_t infrared_submit_code(uint8_t code,uint32_t epoch,uint32_t transaction,
    int64_t deadline_us,infrared_result_cb_t callback);

#include "ir_frame.h"
esp_err_t infrared_learn_begin(uint32_t tx);
esp_err_t infrared_learn_result(uint32_t tx,ir_frame_t *out,bool *done);
void infrared_learn_cancel(uint32_t tx);
esp_err_t infrared_submit_revision(uint8_t code,uint32_t rev,uint32_t crc,uint32_t epoch,uint32_t transaction,int64_t deadline,infrared_result_cb_t cb);
