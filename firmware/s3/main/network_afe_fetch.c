#include "network_afe_fetch.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <limits.h>

static TaskHandle_t fetch_task;
static int read_result;
int __real_sr_rb_read(void *, void *, int, TickType_t);

/* The pinned SDK collapses empty timeout and consumed partial read to ESP_FAIL.
 * Observe its return unchanged, only on the single AFE fetch task. */
int __wrap_sr_rb_read(void *rb, void *out, int bytes, TickType_t wait) {
    int result = __real_sr_rb_read(rb, out, bytes, wait);
    if (xTaskGetCurrentTaskHandle() == fetch_task) read_result = result;
    return result;
}
void naf_begin(void) {
    fetch_task = xTaskGetCurrentTaskHandle();
    read_result = INT_MIN;
}
naf_result_t naf_result(bool available, int status) {
    if (!available) return NAF_UNAVAILABLE;
    if (status == 0) return NAF_FRAME;
    /* sr_rb_read returns -4 only if its accumulated consumed byte count is 0.
     * Positive short reads have consumed audio and must never be continued. */
    if (status == -1 && read_result == -4) return NAF_WAIT;
    return read_result > 0 ? NAF_PARTIAL : NAF_ERROR;
}
const char *naf_failure(naf_result_t result) {
    if (result == NAF_UNAVAILABLE) return "afe_fetch_unavailable";
    if (result == NAF_PARTIAL) return "afe_fetch_partial";
    if (result == NAF_ERROR) return "afe_fetch_error";
    return 0;
}
