#include "ir_library_service.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "infrared.h"
#include "ir_library_wire.h"
#include "ir_remote.h"
#include "nvs.h"
#include "nvs_flash.h"
#include <string.h>
static ir_library_t library;
static QueueHandle_t jobs;
static SemaphoreHandle_t mutex;
static portMUX_TYPE ready_lock = portMUX_INITIALIZER_UNLOCKED;
static bool published_ready;
static il_reply_t reply;
static ir_frame_t captured;
static const char *keys[] = {"bank0", "bank1"};
static int read_bank(void *ctx, unsigned bank, uint8_t *b, size_t *n)
{
    (void)ctx;
    nvs_handle_t h;
    esp_err_t e = nvs_open("ir_library_v1", NVS_READONLY, &h);
    if (e == ESP_ERR_NVS_NOT_FOUND)
        return 1;
    if (e != ESP_OK)
        return -1;
    e = nvs_get_blob(h, keys[bank], b, n);
    nvs_close(h);
    return e == ESP_OK ? 0 : e == ESP_ERR_NVS_NOT_FOUND ? 1 : -1;
}
static int write_bank(void *ctx, unsigned bank, const uint8_t *b, size_t n)
{
    (void)ctx;
    nvs_stats_t stats;
    /* Reserve at least96 entries for BT/other users, plus the replacement blob. */
    if (nvs_get_stats(NULL, &stats) != ESP_OK || stats.free_entries < 96 + (n + 31) / 32 + 2)
        return -1;
    nvs_handle_t h;
    if (nvs_open("ir_library_v1", NVS_READWRITE, &h) != ESP_OK)
        return -1;
    esp_err_t e = nvs_set_blob(h, keys[bank], b, n);
    if (e == ESP_OK)
        e = nvs_commit(h);
    nvs_close(h);
    return e == ESP_OK ? 0 : -1;
}
static void process(const uint8_t *p)
{
    uint8_t out[IL_WIRE_BYTES] = {IL_WIRE_VERSION};
    memcpy(out + 1, p + 1, 13);
    uint32_t tx = ir_wire_u32(p + 10), rev = ir_wire_u32(p + 15);
    uint8_t op = p[1], id = p[14];
    il_record_t r = {0};
    il_error_t e = IL_INVALID;
    char name[IR_LIB_NAME];
    memcpy(name, p + 23, sizeof(name));
    bool valid =
        p[0] == IL_WIRE_VERSION && ir_wire_u32(p + 2) == ir_remote_boot() && ir_remote_matches(ir_wire_u32(p + 6));
    bool reserved = false;
    for (unsigned i = 56; i < 64; ++i)
        reserved |= p[i] != 0;
    int32_t remaining = (int32_t)(ir_wire_u32(p + 52) - (uint32_t)(esp_timer_get_time() / 1000));
    valid = valid && ir_wire_u32(p + 48) && remaining > 0 && remaining <= 2000;
    if (valid && !reserved)
    {
        xSemaphoreTake(mutex, portMAX_DELAY);
        switch (op)
        {
        case IL_OP_BEGIN: {
            bool already_learning = library.learning && library.pending_tx == tx;
            e = il_begin(&library, tx);
            if (e == IL_OK && library.learning && library.pending_tx == tx && !already_learning)
            {
                /* Claim/capture stays inside the existing RMT worker. */
                esp_err_t err = infrared_learn_begin(tx);
                if (err != ESP_OK)
                {
                    library.learning = false;
                    e = IL_BUSY;
                }
            }
            (void)il_status(&library, tx, &r);
            break;
        }
        case IL_OP_STATUS:
            if (library.learning)
            {
                bool done = false;
                esp_err_t err = infrared_learn_result(library.pending_tx, &captured, &done);
                if (done)
                {
                    uint32_t current = library.pending_tx;
                    if (err == ESP_OK)
                        e = il_capture(&library, current, &captured);
                    else
                    {
                        library.learning = false;
                        e = err == ESP_ERR_TIMEOUT ? IL_TIMEOUT : IL_ABORTED;
                    }
                }
            }
            {
                il_error_t status = il_status(&library, tx, &r);
                if (e == IL_INVALID || e == IL_OK)
                    e = status;
            }
            break;
        case IL_OP_SAVE:
            e = il_save(&library, tx, name, &r);
            break;
        case IL_OP_BIND:
            /* Explicit deterministic capability: this revision supports toggle only. */
            e = il_bind(&library, tx, id, rev, &r);
            break;
        case IL_OP_GET:
            e = library.ready ? IL_NOT_FOUND : IL_IO;
            if (library.ready && id < IR_LIB_MAX && library.records[id].id)
            {
                r = library.records[id];
                e = IL_OK;
            }
            break;
        case IL_OP_CANCEL:
            infrared_learn_cancel(tx);
            e = il_cancel(&library, tx);
            if (e == IL_OK)
            {
                (void)il_status(&library, tx, &r);
                if (!r.id)
                    r.state = IL_CANCELLED;
            }
            break;
        case IL_OP_RENAME:
            e = il_rename(&library, tx, id, rev, name, &r);
            break;
        case IL_OP_DELETE:
            e = il_delete(&library, tx, id, rev);
            r.id = id;
            break;
        case IL_OP_INFO:
            e = library.ready ? IL_OK : IL_IO;
            r.id = (uint8_t)(library.next_id - 1);
            r.count = IR_LIB_MAX;
            /* INFO CRC is an occupied-slot bitmap, not a waveform CRC. */
            for (unsigned i = 0; i < IR_LIB_MAX; ++i)
                if (library.records[i].id) r.crc |= 1u << i;
            break;
        default:
            break;
        }
        ir_wire_put32(out + 25, library.generation);
        ir_wire_put32(out + 29, library.high_tx);
        portENTER_CRITICAL(&ready_lock);
        published_ready = library.ready;
        portEXIT_CRITICAL(&ready_lock);
        xSemaphoreGive(mutex);
    }
    else
        e = IL_STALE;
    out[14] = (uint8_t)e;
    out[15] = r.state;
    out[16] = r.id;
    ir_wire_put32(out + 17, r.revision);
    ir_wire_put32(out + 21, r.crc);
    out[33] = (uint8_t)r.count;
    out[34] = (uint8_t)(r.count >> 8);
    ir_wire_put32(out + 35, ir_wire_u32(p + 48));
    memcpy(out + 39, r.name, IR_LIB_NAME);
    if (reply)
        (void)reply(out, sizeof(out));
}
static void worker(void *arg)
{
    (void)arg;
    xSemaphoreTake(mutex, portMAX_DELAY);
    il_error_t e = il_init(&library, read_bank, write_bank, NULL);
    portENTER_CRITICAL(&ready_lock);
    published_ready = e == IL_OK;
    portEXIT_CRITICAL(&ready_lock);
    xSemaphoreGive(mutex);
    ESP_LOGI("ir_library", "persistent library init=%u; no automatic emission", (unsigned)e);
    uint8_t p[IL_WIRE_BYTES];
    for (;;)
        if (xQueueReceive(jobs, p, portMAX_DELAY) == pdTRUE)
            process(p);
}
esp_err_t ir_library_service_init(il_reply_t cb)
{
    /* Init must succeed BEFORE SDK Bluetooth helper, which otherwise erases bad NVS. */
    if (nvs_flash_init() != ESP_OK)
        return ESP_FAIL;
    reply = cb;
    mutex = xSemaphoreCreateMutex();
    jobs = xQueueCreate(2, IL_WIRE_BYTES);
    if (!mutex || !jobs)
        return ESP_ERR_NO_MEM;
    return xTaskCreate(worker, "IRLibrary", 16384, NULL, 1, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}
void ir_library_service_receive(const uint8_t *p, size_t n)
{
    if (jobs && p && n == IL_WIRE_BYTES)
        (void)xQueueSend(jobs, p, 0);
}
bool ir_library_service_ready(void)
{
    portENTER_CRITICAL(&ready_lock);
    bool ok = published_ready;
    portEXIT_CRITICAL(&ready_lock);
    return ok;
}
bool ir_library_service_load(uint8_t id, uint32_t rev, uint32_t crc, ir_frame_t *f)
{
    if (!mutex || xSemaphoreTake(mutex, pdMS_TO_TICKS(20)) != pdTRUE)
        return false;
    bool ok = il_load(&library, id, rev, crc, f);
    xSemaphoreGive(mutex);
    return ok;
}
