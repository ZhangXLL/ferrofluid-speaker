#include "voice_pcm_stream.h"

#include "sdkconfig.h"
#include "esp_heap_caps.h"
#include <stdint.h>

static StaticStreamBuffer_t s_control;
static StreamBufferHandle_t s_stream;
static uint8_t *s_storage;

esp_err_t voice_pcm_stream_create(StreamBufferHandle_t *out)
{
    if (!out) return ESP_ERR_INVALID_ARG;
    *out = NULL;
    if (s_stream || s_storage) return ESP_ERR_INVALID_STATE;
#if CONFIG_SPIRAM
    const unsigned caps = MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT;
#else
    const unsigned caps = MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT;
#endif
    /* Static FreeRTOS buffers reserve one byte to distinguish full/empty.
     * Keep the original 32768 usable bytes, not 32767 (odd PCM capacity). */
    s_storage = heap_caps_malloc(VOICE_PCM_STREAM_BYTES + 1U, caps);
    if (!s_storage) return ESP_ERR_NO_MEM;
    s_stream = xStreamBufferCreateStatic(VOICE_PCM_STREAM_BYTES + 1U,
                                         sizeof(int16_t), s_storage, &s_control);
    if (!s_stream) {
        heap_caps_free(s_storage);
        s_storage = NULL;
        return ESP_ERR_NO_MEM;
    }
    *out = s_stream;
    return ESP_OK;
}

void voice_pcm_stream_destroy(void)
{
    /* Owner stops feed/fetch tasks before destroying this object. Delete the
     * static control first, then free its separately allocated payload. */
    if (s_stream) {
        vStreamBufferDelete(s_stream);
        s_stream = NULL;
    }
    if (s_storage) {
        heap_caps_free(s_storage);
        s_storage = NULL;
    }
}
