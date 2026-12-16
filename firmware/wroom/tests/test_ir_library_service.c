#include "../main/ir_library_service.c"
#include <assert.h>
#include <stdio.h>
#include <string.h>
int command_host_lock_depth;
static uint8_t banks[2][IR_LIB_BYTES], answer[64];
static bool present[2], capture_done;
static unsigned learn_calls, writes;
static size_t free_entries = 1000;
static ir_frame_t input;
int64_t esp_timer_get_time(void)
{
    return 1000000;
}
uint32_t ir_remote_boot(void)
{
    return 123;
}
bool ir_remote_matches(uint32_t e)
{
    return e == 456;
}
QueueHandle_t xQueueCreate(unsigned a, unsigned b)
{
    (void)a;
    (void)b;
    return (void *)1;
}
int xQueueSend(QueueHandle_t a, const void *b, unsigned c)
{
    (void)a;
    (void)b;
    (void)c;
    return pdTRUE;
}
int xQueueReceive(QueueHandle_t a, void *b, unsigned c)
{
    (void)a;
    (void)b;
    (void)c;
    return 0;
}
SemaphoreHandle_t xSemaphoreCreateMutex(void)
{
    return (void *)1;
}
int xSemaphoreTake(SemaphoreHandle_t a, unsigned b)
{
    (void)a;
    (void)b;
    return pdTRUE;
}
int xSemaphoreGive(SemaphoreHandle_t a)
{
    (void)a;
    return pdTRUE;
}
int xTaskCreate(void (*f)(void *), const char *n, unsigned s, void *a, unsigned p, TaskHandle_t *h)
{
    (void)f;
    (void)n;
    (void)s;
    (void)a;
    (void)p;
    (void)h;
    return pdPASS;
}
esp_err_t nvs_flash_init(void)
{
    return ESP_OK;
}
esp_err_t nvs_open(const char *n, int m, nvs_handle_t *h)
{
    assert(!strcmp(n, "ir_library_v1"));
    (void)m;
    *h = 1;
    return ESP_OK;
}
static unsigned bank_index(const char *k)
{
    return !strcmp(k, "bank1");
}
esp_err_t nvs_get_blob(nvs_handle_t h, const char *k, void *b, size_t *n)
{
    (void)h;
    unsigned i = bank_index(k);
    if (!present[i])
        return ESP_ERR_NVS_NOT_FOUND;
    assert(*n >= IR_LIB_BYTES);
    memcpy(b, banks[i], IR_LIB_BYTES);
    *n = IR_LIB_BYTES;
    return ESP_OK;
}
esp_err_t nvs_set_blob(nvs_handle_t h, const char *k, const void *b, size_t n)
{
    (void)h;
    assert(n == IR_LIB_BYTES);
    unsigned i = bank_index(k);
    memcpy(banks[i], b, n);
    present[i] = true;
    ++writes;
    return ESP_OK;
}
esp_err_t nvs_commit(nvs_handle_t h)
{
    (void)h;
    return ESP_OK;
}
void nvs_close(nvs_handle_t h)
{
    (void)h;
}
esp_err_t nvs_get_stats(const char *n, nvs_stats_t *s)
{
    (void)n;
    s->free_entries = free_entries;
    return ESP_OK;
}
esp_err_t infrared_learn_begin(uint32_t tx)
{
    assert(tx);
    ++learn_calls;
    return ESP_OK;
}
esp_err_t infrared_learn_result(uint32_t tx, ir_frame_t *f, bool *done)
{
    (void)tx;
    *done = capture_done;
    if (*done)
        *f = input;
    return ESP_OK;
}
void infrared_learn_cancel(uint32_t tx)
{
    (void)tx;
}
static esp_err_t reply_cb(const uint8_t *b, size_t n)
{
    assert(n == 64);
    memcpy(answer, b, n);
    return ESP_OK;
}
static void send(unsigned op, uint32_t tx, uint8_t id, uint32_t rev, const char *name)
{
    uint8_t p[64] = {IL_WIRE_VERSION, (uint8_t)op};
    ir_wire_put32(p + 2, 123);
    ir_wire_put32(p + 6, 456);
    ir_wire_put32(p + 10, tx);
    p[14] = id;
    ir_wire_put32(p + 15, rev);
    if (name)
        memcpy(p + 23, name, strlen(name));
    ir_wire_put32(p + 48, 1);
    ir_wire_put32(p + 52, 2000);
    process(p);
}
int main(void)
{
    assert(ir_library_service_init(reply_cb) == ESP_OK);
    assert(il_init(&library, read_bank, write_bank, NULL) == IL_OK);
    ir_frame_reset(&input);
    assert(ir_frame_append(&input, 0, 9000));
    assert(ir_frame_append(&input, 1, 4500));
    for (unsigned i = 0; i < 32; ++i)
    {
        assert(ir_frame_append(&input, 0, 560));
        assert(ir_frame_append(&input, 1, 560));
    }
    assert(ir_frame_append(&input, 0, 560));
    assert(ir_frame_finish(&input));
    send(IL_OP_BEGIN, 1, 0, 0, NULL);
    assert(answer[14] == IL_OK && answer[15] == IL_LEARNING && learn_calls == 1);
    send(IL_OP_BEGIN, 1, 0, 0, NULL);
    assert(answer[14] == IL_OK && learn_calls == 1);
    capture_done = true;
    send(IL_OP_STATUS, 1, 0, 0, NULL);
    assert(answer[15] == IL_TEMP);
    send(IL_OP_SAVE, 1, 0, 0, "台灯");
    assert(answer[14] == IL_OK && answer[15] == IL_STAGED);
    uint32_t crc = ir_wire_u32(answer + 21);
    ir_frame_t out;
    assert(!ir_library_service_load(16, 1, crc, &out));
    send(IL_OP_BIND, 1, 16, 1, NULL);
    assert(answer[14] == IL_OK && ir_library_service_load(16, 2, crc, &out));
    send(IL_OP_CANCEL, 1, 0, 0, NULL);
    assert(answer[14] == IL_OK && answer[15] == IL_ACTIVE);
    unsigned before = writes;
    uint8_t stale[64] = {IL_WIRE_VERSION, IL_OP_DELETE};
    process(stale);
    assert(answer[14] == IL_STALE && writes == before);
    free_entries = 100;
    send(IL_OP_RENAME, 2, 16, 2, "new");
    assert(answer[14] == IL_IO && !ir_library_service_ready());
    send(IL_OP_GET, 0, 0, 0, NULL);
    assert(answer[14] == IL_IO && answer[16] == 0);
    assert(!ir_library_service_load(16, 2, crc, &out));
    free_entries = 1000;
    assert(il_init(&library, read_bank, write_bank, NULL) == IL_OK);
    assert(ir_library_service_load(16, 2, crc, &out));
    puts("IR service passed: real request handling, duplicate learn, staged authorization, stale envelope, NVS reserve "
         "and failed-store GET/load closed");
    return 0;
}
