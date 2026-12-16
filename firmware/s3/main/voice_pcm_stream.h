#pragma once

#include "esp_err.h"
#include "freertos/FreeRTOS.h"
#include "freertos/stream_buffer.h"

enum { VOICE_PCM_STREAM_BYTES = 32768 };

/* Single task writer / single task reader only; this is not a DMA/ISR buffer.
 * The control object remains in internal BSS. Payload uses explicit PSRAM on
 * PSRAM builds, avoiding FreeRTOS's internal-only dynamic allocation. */
esp_err_t voice_pcm_stream_create(StreamBufferHandle_t *out);
void voice_pcm_stream_destroy(void);
