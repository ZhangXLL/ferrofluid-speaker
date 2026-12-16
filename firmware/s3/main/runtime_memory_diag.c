#include "runtime_memory_diag.h"
#ifdef MEMORY_DIAG_HOST_TEST
#include "../tests/runtime_memory_diag_host.h"
#else
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#endif
#include <stdint.h>
#include <stdbool.h>
#include <stdatomic.h>

typedef struct {
    _Atomic(uintptr_t) owner;
    const char *stage,*kind,*failed_function,*first_failed_function;
    size_t bytes,failed_bytes,first_failed_bytes;
    uint32_t failed_caps,first_failed_caps,failures;
} memory_scope_t;
static memory_scope_t scopes[MEMORY_DIAG_COUNT];
static atomic_bool installed;
static const char *names[]={"mqtt","tts","tts_tls"};
/* No allocation, printing, heap queries, locks or retries in the hook.
 * Only the owning task writes its record; a joined-task fallback may read it. */
static void allocation_failed(size_t bytes,uint32_t caps,const char *function)
{
    if(xPortInIsrContext())return;
    uintptr_t task=(uintptr_t)xTaskGetCurrentTaskHandle();
    for(unsigned i=0;i<MEMORY_DIAG_COUNT;i++)if(atomic_load(&scopes[i].owner)==task&&task){
        if(!scopes[i].failures) {
            scopes[i].first_failed_bytes=bytes;scopes[i].first_failed_caps=caps;
            scopes[i].first_failed_function=function;
        }
        scopes[i].failed_bytes=bytes;scopes[i].failed_caps=caps;
        scopes[i].failed_function=function;
        if(scopes[i].failures!=UINT32_MAX)++scopes[i].failures;
    }
}
void runtime_memory_diag_init(void)
{
    bool expected=false;
    if(atomic_compare_exchange_strong(&installed,&expected,true)){
        esp_err_t e=heap_caps_register_failed_alloc_callback(allocation_failed);
        if(e!=ESP_OK){atomic_store(&installed,false);ESP_LOGW("mem_diag","allocation hook unavailable err=%d",e);}
    }
}
void runtime_memory_diag_snapshot(const char *scope,const char *stage)
{
    ESP_LOGI("mem_diag","scope=%s stage=%s sample=scope_boundary internal_free=%u internal_largest=%u psram_free=%u psram_largest=%u dma_free=%u dma_largest=%u",
        scope,stage,(unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_DMA),
        (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_DMA));
}
void runtime_memory_diag_begin(memory_diag_scope_t scope,const char *stage,size_t bytes,const char *kind)
{
    memory_scope_t *s=&scopes[scope];
    s->stage=stage;s->kind=kind;s->bytes=bytes;s->failures=0;s->failed_bytes=0;s->failed_caps=0;s->failed_function=NULL;
    s->first_failed_bytes=0;s->first_failed_caps=0;s->first_failed_function=NULL;
    ESP_LOGI("mem_diag","scope=%s stage=%s phase=before request_bytes=%u kind=%s",names[scope],stage,(unsigned)bytes,kind);
    runtime_memory_diag_snapshot(names[scope],stage);
    atomic_store(&s->owner,(uintptr_t)xTaskGetCurrentTaskHandle());
}
/* Query outside the failed-allocation hook. This is the requested capability
 * heap at scope END, not free/largest at the instant the allocation failed. */
static void failed_caps_snapshot(memory_diag_scope_t scope,const char *record,uint32_t caps)
{
    ESP_LOGI("mem_diag","scope=%s stage=%s sample=scope_end record=%s failed_caps=0x%x caps_free=%u caps_largest=%u",
        names[scope],scopes[scope].stage,record,(unsigned)caps,
        (unsigned)heap_caps_get_free_size(caps),(unsigned)heap_caps_get_largest_free_block(caps));
}
void runtime_memory_diag_end(memory_diag_scope_t scope,esp_err_t result)
{
    memory_scope_t *s=&scopes[scope];atomic_store(&s->owner,0);
    ESP_LOGI("mem_diag","scope=%s stage=%s phase=after result=%d failed_allocations=%u failed_bytes=%u failed_caps=0x%x allocator=%s",
        names[scope],s->stage,result,(unsigned)s->failures,(unsigned)s->failed_bytes,(unsigned)s->failed_caps,s->failed_function?s->failed_function:"none");
    if(s->failures) {
        ESP_LOGI("mem_diag","scope=%s stage=%s record=first failed_bytes=%u failed_caps=0x%x allocator=%s",
            names[scope],s->stage,(unsigned)s->first_failed_bytes,(unsigned)s->first_failed_caps,
            s->first_failed_function?s->first_failed_function:"none");
        failed_caps_snapshot(scope,"first",s->first_failed_caps);
        if(s->failed_caps!=s->first_failed_caps)failed_caps_snapshot(scope,"last",s->failed_caps);
    }
    runtime_memory_diag_snapshot(names[scope],s->stage);
}
