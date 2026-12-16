#include "ff_lab_s3_output.h"

#include <new>

#include "legacy_segment_output.h"
#ifdef FF_LAB_S3_HOST
#include "s3_output_host.h"
#else
extern "C" {
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "runtime_memory_diag.h"
#include "tts_spi.h"
}
#endif

using namespace ferrofluid_lab;

// Only the original single TTS worker owns this PSRAM storage. Each call
// constructs a fresh segment observer; this counter is not a device generation.
static void* storage;
static uint64_t local_segment;

extern "C" esp_err_t ff_lab_s3_output_play(uint32_t session, const uint8_t* pcm, size_t bytes,
                                           bool (*cancelled)(void), bool* quiescent) {
    *quiescent = false;
    runtime_memory_diag_snapshot("audio_lab", "before_output");
    if (!storage) {
        storage = heap_caps_malloc(sizeof(PcmPipeline), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!storage) {
            return ESP_ERR_NO_MEM;
        }
    }
    auto* pipeline = new (storage) PcmPipeline;
    const Identity identity{++local_segment, 0};
    pipeline->BeginOutput(identity);
    const auto output =
        PlayLegacySegment(*pipeline, identity, session, pcm, bytes, true, tts_spi_play, cancelled);
    *quiescent = output.quiescent;
    const auto stats = pipeline->Snapshot();
    ESP_LOGI("audio_lab",
             "session=%lu state=%u captured=%lu uploaded=%lu received=%lu "
             "confirmed=%lu object_bytes=%u worker_stack_free=%u quiet=%u",
             static_cast<unsigned long>(session), static_cast<unsigned>(stats.state),
             static_cast<unsigned long>(stats.captured), static_cast<unsigned long>(stats.uploaded),
             static_cast<unsigned long>(stats.received),
             static_cast<unsigned long>(stats.output_confirmed),
             static_cast<unsigned>(sizeof(PcmPipeline)),
             static_cast<unsigned>(uxTaskGetStackHighWaterMark(nullptr)), output.quiescent);
#ifdef FF_LAB_S3_HOST
    ff_lab_test_observe(stats);
#endif
    pipeline->~PcmPipeline();
    auto* raw = static_cast<volatile uint8_t*>(storage);
    for (size_t i = 0; i < sizeof(PcmPipeline); ++i) {
        raw[i] = 0;
    }
    runtime_memory_diag_snapshot("audio_lab", "after_output");
    if (output.result == Result::Ok) {
        return ESP_OK;
    }
    return output.transport_error ? output.transport_error : ESP_FAIL;
}
