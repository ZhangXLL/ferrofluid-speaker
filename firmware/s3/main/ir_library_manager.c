#include "ir_library_manager.h"
#include "command_dispatcher.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "ir_library_wire.h"
#include "sdkconfig.h"
#include "uart_link.h"
#include "esp_timer.h"
#ifdef ESP_PLATFORM
#include "esp_heap_caps.h"
#endif
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef struct
{
    uint8_t id, state;
    uint32_t revision, crc;
    char name[25];
} directory_t;
typedef struct {
    directory_t records[IR_DIRECTORY_MAX];
    uint8_t replies[IR_DIRECTORY_MAX][64];
} directory_storage_t;
static directory_storage_t *directory_storage;
#define directory (directory_storage->records)
#define cache (directory_storage->replies)
static uint32_t peer_boot;
static portMUX_TYPE lock = portMUX_INITIALIZER_UNLOCKED;
static QueueHandle_t jobs;

static uint8_t info_cache[64];
static bool ready;
static uint8_t capacity;
typedef struct { char line[128]; ir_manager_request_t query; ir_manager_callback_t callback; void *context; } manager_job_t;
static void invalidate(void);
static bool request(uint8_t,uint32_t,uint8_t,uint32_t,const char *,uint8_t *);
static bool refresh(void);
static void structured(const manager_job_t *job)
{
    ir_manager_result_t result={.query=job->query,.transport=ESP_FAIL};
    ir_manager_request_t q=job->query;
    if((q.deadline_us && esp_timer_get_time()>=q.deadline_us) || (q.allowed&&!q.allowed(q.lease_context)))goto done;
    if(q.op==IL_OP_INFO || (q.op==IL_OP_BEGIN && !q.tx)) {
        if(!refresh())goto done;
        if(q.op==IL_OP_INFO){memcpy(result.reply,info_cache,64);result.transport=ESP_OK;goto snapshot;}
        uint32_t high=ir_wire_u32(info_cache+29);
        if(high==UINT32_MAX)goto done;
        q.tx=high+1;
    }
    if((q.deadline_us && esp_timer_get_time()>=q.deadline_us) || (q.allowed&&!q.allowed(q.lease_context)))goto done;
    if(q.op==IR_MANAGER_COMMIT) {
        if(!request(IL_OP_SAVE,q.tx,0,0,q.name,result.reply))goto done;
        result.transport=ESP_OK;
        if(result.reply[14] || result.reply[15]!=3)goto done;
        uint8_t id=result.reply[16];uint32_t rev=ir_wire_u32(result.reply+17);
        if((q.deadline_us && esp_timer_get_time()>=q.deadline_us) || (q.allowed&&!q.allowed(q.lease_context))){result.transport=ESP_ERR_TIMEOUT;goto done;}
        invalidate();
        uint8_t binding[64];
        if(!request(IL_OP_BIND,q.tx,id,rev,NULL,binding)){result.transport=ESP_ERR_TIMEOUT;goto done;}
        memcpy(result.reply,binding,64);
        if(!result.reply[14] && result.reply[15]==4 && !refresh()){result.transport=ESP_FAIL;goto done;}
    } else {
        if(q.op==IL_OP_CANCEL)invalidate();
        if(!request(q.op,q.tx,q.id,q.revision,q.name[0]?q.name:NULL,result.reply))goto done;
        result.transport=ESP_OK;
        if((q.op==IL_OP_CANCEL || q.op==IL_OP_RENAME || q.op==IL_OP_DELETE) && !result.reply[14]){
            if(!refresh()){result.transport=ESP_FAIL;goto done;}
        }
    }
snapshot:
    portENTER_CRITICAL(&lock);
    result.directory_valid=ready;result.capacity=capacity;
    for(unsigned i=0;i<IR_DIRECTORY_MAX;i++){
        result.records[i].id=directory[i].id;result.records[i].state=directory[i].state;
        result.records[i].revision=directory[i].revision;result.records[i].crc=directory[i].crc;
        memcpy(result.records[i].name,directory[i].name,25);
    }
    portEXIT_CRITICAL(&lock);
done:
    job->callback(&result,job->context);
}
static void invalidate(void)
{
    portENTER_CRITICAL(&lock);
    ready = false;
    memset(directory, 0, sizeof(directory));
    portEXIT_CRITICAL(&lock);
}
static bool request(uint8_t op, uint32_t tx, uint8_t id, uint32_t rev, const char *name, uint8_t *out)
{
    uint8_t p[64] = {IL_WIRE_VERSION, op};
    ir_wire_put32(p + 10, tx);
    p[14] = id;
    ir_wire_put32(p + 15, rev);
    if (name)
        memcpy(p + 23, name, strlen(name));
    esp_err_t e = ferrofluid_uart_library_request(p, out);
    if (e != ESP_OK)
    {
        printf("IR管理 transport=%s；结果不明时用同事务status查询，禁止补发动作\n", esp_err_to_name(e));
        return false;
    }
    return true;
}
static bool refresh(void)
{
    invalidate();
    memset(cache, 0, sizeof(cache));
    uint8_t info[64];
    if (!request(IL_OP_INFO, 0, 0, 0, NULL, info) || info[14])
        return false;
    uint32_t generation = ir_wire_u32(info + 25), boot = ferrofluid_uart_library_boot();
    unsigned slots = info[33] | info[34] << 8;
    bool legacy = slots == 0;
    if (legacy) slots = 4;
    uint32_t occupied = ir_wire_u32(info + 21);
    if (slots > IR_DIRECTORY_MAX || (!legacy && (occupied >> slots))) return false;
    unsigned n = 0;
    for (unsigned id = 0; id < slots; ++id)
    {
        if (!legacy && !(occupied & (1u << id))) continue;
        /* GET addresses a fixed record slot, never a reusable action ID. */

        uint8_t r[64];
        if (!request(IL_OP_GET, 0, (uint8_t)id, 0, NULL, r))
            return false;
        if (ir_wire_u32(r + 25) != generation || ferrofluid_uart_library_boot() != boot)
            return false;
        if (r[14] == 6 && legacy)
            continue;
        if (r[14] || n >= IR_DIRECTORY_MAX)
            return false;
        memcpy(cache[n++], r, 64);
    }
    portENTER_CRITICAL(&lock);
    for (unsigned i = 0; i < n; ++i)
    {
        directory[i].id = cache[i][16];
        directory[i].state = cache[i][15];
        directory[i].revision = ir_wire_u32(cache[i] + 17);
        directory[i].crc = ir_wire_u32(cache[i] + 21);
        memcpy(directory[i].name, cache[i] + 39, 25);
    }
    capacity = (uint8_t)slots;
    peer_boot = boot;
    ready = true;
    portEXIT_CRITICAL(&lock);
    memcpy(info_cache, info, sizeof(info_cache));
    return true;
}
static void print_reply(const uint8_t *r)
{
    printf("IR管理 op=%u tx=%lu error=%u state=%u code_id=%u revision=%lu crc=%08lx generation=%lu high_tx=%lu "
           "pulses=%u name=%s；carrier=38000Hz/33%%(配置，非测量)\n",
           r[1], (unsigned long)ir_wire_u32(r + 10), r[14], r[15], r[16], (unsigned long)ir_wire_u32(r + 17),
           (unsigned long)ir_wire_u32(r + 21), (unsigned long)ir_wire_u32(r + 25), (unsigned long)ir_wire_u32(r + 29),
           (unsigned)(r[33] | r[34] << 8), (const char *)r + 39);
}
static bool number(const char *s, uint32_t *v)
{
    if (!s || !*s)
        return false;
    uint64_t n = 0;
    for (; *s; ++s)
    {
        if (*s < '0' || *s > '9')
            return false;
        n = n * 10 + (unsigned)(*s - '0');
        if (n > UINT32_MAX)
            return false;
    }
    *v = (uint32_t)n;
    return true;
}
static void process(char *line)
{
    char *args[7] = {0};
    unsigned count = 0;
    char *p = line;
    /* UTF-8 names are one token; spaces and arbitrary scripts are not accepted. */
    while (*p && count < 7)
    {
        args[count++] = p;
        char *space = strchr(p, ' ');
        if (!space)
            break;
        *space = 0;
        p = space + 1;
    }
    uint8_t r[64];
    uint32_t tx = 0, id = 0, rev = 0;
    uint8_t op = 0;
    const char *name = NULL;
    bool valid = false;
    if (count == 1 && (!strcmp(args[0], "list") || !strcmp(args[0], "recover")))
    {
        if (refresh())
        {
            printf("IR只读恢复成功；code1=内置台灯toggle；无自动发射\n");
            printf("IR目录 capacity=%u generation=%lu high_tx=%lu next_id=%u；新事务必须大于high_tx\n",
                   (unsigned)capacity, (unsigned long)ir_wire_u32(info_cache + 25), (unsigned long)ir_wire_u32(info_cache + 29),
                   (unsigned)info_cache[16] + 1);
            for (unsigned i = 0; i < IR_DIRECTORY_MAX; ++i)
                if (cache[i][16])
                    print_reply(cache[i]);
        }
        else
            printf("IR恢复未完成，动态调用关闭；请重试recover\n");
        return;
    }
    if (count == 2 && number(args[1], &tx))
    {
        op = !strcmp(args[0], "learn")    ? IL_OP_BEGIN
             : !strcmp(args[0], "status") ? IL_OP_STATUS
             : !strcmp(args[0], "cancel") ? IL_OP_CANCEL
                                          : 0;
        valid = op && tx;
    }
    if (count >= 3 && !strcmp(args[0], "save") && number(args[1], &tx))
    {
        op = IL_OP_SAVE;
        name = args[2];
        valid = tx && count == 3 && strlen(name) <= 24;
    }
    if (count == 5 && !strcmp(args[0], "bind") && number(args[1], &tx) && number(args[2], &id) &&
        number(args[3], &rev) && !strcmp(args[4], "toggle"))
    {
        op = IL_OP_BIND;
        valid = tx && id >= 16 && id <= 254;
    }
    if (count == 6 && !strcmp(args[0], "rename") && number(args[1], &tx) && number(args[2], &id) &&
        number(args[3], &rev) && !strcmp(args[4], "confirm"))
    {
        op = IL_OP_RENAME;
        name = args[5];
        valid = tx && id >= 16 && id <= 254 && strlen(name) <= 24;
    }
    if (count == 5 && !strcmp(args[0], "delete") && number(args[1], &tx) && number(args[2], &id) &&
        number(args[3], &rev) && !strcmp(args[4], "confirm"))
    {
        op = IL_OP_DELETE;
        valid = tx && id >= 16 && id <= 254;
    }
    if (count == 2 && !strcmp(args[0], "call") && number(args[1], &id) && id >= 16 && id <= 254)
    {
        char target[16];
        snprintf(target, sizeof(target), "ir_%lu", (unsigned long)id);
        printf(
            "IR调用提交=%s；只发送一次，实际设备状态unknown\n",
            esp_err_to_name(command_dispatcher_submit_target(COMMAND_SOURCE_CONSOLE, COMMAND_DEVICE_TOGGLE, target)));
        return;
    }
    if (!valid)
    {
        printf("IR用法: irlib list|recover|learn TX|status TX|cancel TX|save TX 名称|bind TX ID REV toggle|call "
               "ID|rename TX ID REV confirm 名称|delete TX ID REV confirm；名称UTF-8<=24字节、无空格\n");
        return;
    }
    if (op != IL_OP_STATUS && op != IL_OP_BEGIN && op != IL_OP_SAVE)
        invalidate();
    if (request(op, tx, (uint8_t)id, rev, name, r))
    {
        print_reply(r);
        if (op == IL_OP_BIND || op == IL_OP_RENAME || op == IL_OP_DELETE)
            (void)refresh();
    }
}
static void worker(void *arg)
{
    (void)arg;
    manager_job_t job;
    for (;;)
    {
        uint32_t current = ferrofluid_uart_library_boot();
        if (current != peer_boot)
        {
            invalidate();
            peer_boot = current;
            if (current)
                (void)refresh();
        }
        if (xQueueReceive(jobs, &job, pdMS_TO_TICKS(1000)) == pdTRUE) {
            if(job.callback)structured(&job);else process(job.line);
        }
    }
}
esp_err_t ir_library_manager_init(void)
{
#ifdef ESP_PLATFORM
    directory_storage = heap_caps_calloc(1, sizeof(*directory_storage), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
#else
    directory_storage = calloc(1, sizeof(*directory_storage));
#endif
    if (!directory_storage) return ESP_ERR_NO_MEM;
    jobs = xQueueCreate(2, sizeof(manager_job_t));
    if (!jobs)
        return ESP_ERR_NO_MEM;
    return xTaskCreate(worker, "IRDirectory", 4096, NULL, 2, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}
bool ir_library_manager_console(const char *line)
{
    if (strncmp(line, "irlib ", 6))
        return false;
    manager_job_t job={0};
    if (strlen(line + 6) >= sizeof(job.line) || !jobs)
        printf("IR管理未就绪/命令太长\n");
    else
    {
        memcpy(job.line, line + 6, strlen(line + 6));
        if (xQueueSend(jobs, &job, 0) != pdTRUE)
            printf("IR管理忙，队列已满\n");
    }
    return true;
}
esp_err_t ir_library_manager_submit(const ir_manager_request_t *q,ir_manager_callback_t callback,void *context)
{
    if(!q || !callback || !jobs || !q->request_id[0] || !memchr(q->request_id,0,sizeof(q->request_id)) ||
       !memchr(q->name,0,sizeof(q->name)))return ESP_ERR_INVALID_ARG;
    if(q->op!=IL_OP_INFO && q->op!=IL_OP_BEGIN && q->op!=IL_OP_STATUS && q->op!=IL_OP_CANCEL &&
       q->op!=IL_OP_RENAME && q->op!=IL_OP_DELETE && q->op!=IL_OP_BIND && q->op!=IR_MANAGER_COMMIT)return ESP_ERR_INVALID_ARG;
    manager_job_t job={.query=*q,.callback=callback,.context=context};
    return xQueueSend(jobs,&job,0)==pdTRUE?ESP_OK:ESP_ERR_TIMEOUT;
}
bool ir_library_manager_resolve(const char *target, uint8_t *id, uint32_t *rev, uint32_t *crc)
{
    if (!target || strncmp(target, "ir_", 3))
        return false;
    uint32_t n;
    if (!number(target + 3, &n) || n < 16 || n > 254)
        return false;
    bool found = false;
    uint32_t boot = ferrofluid_uart_library_boot();
    portENTER_CRITICAL(&lock);
    if (ready && boot && boot == peer_boot)
        for (unsigned i = 0; i < IR_DIRECTORY_MAX; ++i)
            if (directory[i].id == n && directory[i].state == 4)
            {
                *id = (uint8_t)n;
                *rev = directory[i].revision;
                *crc = directory[i].crc;
                found = true;
                break;
            }
    portEXIT_CRITICAL(&lock);
    return found;
}
