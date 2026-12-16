#include "network_config_diag.h"
#include "network_config.h"
#include "esp_heap_caps.h"
#include "nvs.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <stdio.h>
#include <string.h>

bool network_config_diag_console(const char *line)
{
    if (!line || strcmp(line, "network_check")) return false;
    nvs_stats_t stats = {0};
    esp_err_t error = nvs_get_stats(NULL, &stats);
    /* No namespace open, values read, commit, effective-selection seal or action.
     * Aggregate counts do not prove allocation/GC can succeed under power loss. */
    printf("NET_CHECK schema=%u read_only=1 nvs_result=%d used=%u free=%u available=%u total=%u namespaces=%u record_bytes=%u payload_bytes=%u console_stack_free_bytes=%u\n",
        NET_CONFIG_SCHEMA, error, (unsigned)stats.used_entries, (unsigned)stats.free_entries,
        (unsigned)stats.available_entries, (unsigned)stats.total_entries,
        (unsigned)stats.namespace_count, 496u, 1028u,
        (unsigned)uxTaskGetStackHighWaterMark(NULL));
    /* Explicit user-requested output must survive VOICE_LOG_FOCUS (log NONE).
     * Do not change global/tag log levels or depend on an ESP_LOGI side effect. */
    printf("NET_MEMORY scope=network_config stage=explicit_read_only_check sample=scope_boundary internal_free=%u internal_largest=%u psram_free=%u psram_largest=%u dma_free=%u dma_largest=%u\n",
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_DMA),
        (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_DMA));
    return true;
}
