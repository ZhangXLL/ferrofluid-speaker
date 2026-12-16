#include "ir_remote.h"
#include "ir_wire.h"
#ifndef IR_REMOTE_HOST_TEST
#include "sdkconfig.h"
#endif
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "ir_library_wire.h"
#endif
#include "infrared.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include <string.h>

enum { CACHE_SIZE=16 };
typedef struct { uint32_t boot,epoch,transaction,ticket,revision,crc;uint8_t code,status;bool used,done; } entry_t;
static portMUX_TYPE s_remote_lock=portMUX_INITIALIZER_UNLOCKED;
static entry_t s_cache[CACHE_SIZE];
static uint32_t s_boot,s_epoch,s_highest,s_ticket;
static bool s_ready;
static ir_remote_reply_t s_reply;

static void reply_result(uint32_t boot,uint32_t epoch,uint32_t transaction,uint8_t code,uint8_t status)
{
    uint8_t out[IR_WIRE_RESULT_BYTES]={IR_WIRE_VERSION};
    ir_wire_put32(out+1,boot);ir_wire_put32(out+5,epoch);ir_wire_put32(out+9,transaction);
    out[13]=code;out[14]=status;
    if (s_reply) (void)s_reply(out,sizeof(out));
}
static void completed(uint32_t epoch,uint32_t ticket,uint8_t code,esp_err_t error)
{
    uint8_t status=error==ESP_OK?IR_RESULT_SENT:error==ESP_ERR_TIMEOUT?IR_RESULT_TIMEOUT:
        IR_RESULT_ERROR;
    bool found=false;uint32_t boot=0,transaction=0;
    portENTER_CRITICAL(&s_remote_lock);
    for (unsigned i=0;i<CACHE_SIZE;++i) if (s_cache[i].used && !s_cache[i].done &&
        s_cache[i].epoch==epoch && s_cache[i].ticket==ticket && s_cache[i].code==code) {
        s_cache[i].done=true;s_cache[i].status=status;found=true;
        boot=s_cache[i].boot;transaction=s_cache[i].transaction;break;
    }
    portEXIT_CRITICAL(&s_remote_lock);
    if (found) reply_result(boot,epoch,transaction,code,status);
}
esp_err_t ir_remote_init(ir_remote_reply_t reply)
{
    if (!reply) return ESP_ERR_INVALID_ARG;
    esp_err_t err=infrared_init();
    if (err!=ESP_OK) return err;
    s_reply=reply;s_boot=esp_random();if (!s_boot) s_boot=1;
    s_ready=true;return ESP_OK;
}
uint32_t ir_remote_boot(void) { return s_ready?s_boot:0; }
void ir_remote_session(uint32_t epoch)
{
    if (!epoch) return;
    uint32_t previous=0;
    portENTER_CRITICAL(&s_remote_lock);
    /* Keep in-flight entries so old completion cannot act on a new request. */
    if (s_epoch!=epoch) {
        previous=s_epoch;
        /* A new HELLO rotates the challenge: captured old sessions cannot revive requests. */
        if (s_boot==UINT32_MAX) {s_ready=false;s_boot=0;}
        else {++s_boot;s_epoch=epoch;s_highest=0;}
    }
    portEXIT_CRITICAL(&s_remote_lock);
    if (previous) infrared_cancel_code_session(previous);
}
static void receive(const uint8_t *p,size_t bytes,uint32_t revision,uint32_t crc)
{
    if (!p || bytes!=IR_WIRE_REQUEST_BYTES || p[0]!=IR_WIRE_VERSION) return;
    uint32_t boot=ir_wire_u32(p+1),epoch=ir_wire_u32(p+5),transaction=ir_wire_u32(p+9);
    uint8_t code=p[13];unsigned ttl=(unsigned)p[14]|(unsigned)p[15]<<8;
    int32_t remaining=(int32_t)(ir_wire_u32(p+16)-(uint32_t)(esp_timer_get_time()/1000));
    uint32_t ticket=0;
    int slot=-1;bool duplicate=false,pending=false,rejected=false;uint8_t status=IR_RESULT_REJECTED;
    portENTER_CRITICAL(&s_remote_lock);
    if (!s_ready || boot!=s_boot || !epoch || epoch!=s_epoch || !transaction || (code!=1 && (code<16 || code>254 || !revision)) ||
        !ttl || ttl>IR_WIRE_MAX_TTL_MS || remaining<=0 || remaining>(int32_t)ttl) rejected=true;
    if (!rejected) {
        for (unsigned i=0;i<CACHE_SIZE;++i) {
            entry_t *entry=&s_cache[i];
            if (entry->used && entry->boot==boot && entry->epoch==epoch && entry->transaction==transaction) {
                if (entry->code!=code || entry->revision!=revision || entry->crc!=crc) rejected=true;
                else {duplicate=true;pending=!entry->done;status=entry->status;}
                break;
            }
        }
    }
    if (!rejected && !duplicate) {
        if (transaction<=s_highest || s_ticket==UINT32_MAX) rejected=true; /* Evicted requests never replay. */
        else {
            for (unsigned i=0;i<CACHE_SIZE;++i) if (!s_cache[i].used || s_cache[i].done) {slot=(int)i;break;}
            s_highest=transaction;
            if (slot<0) rejected=true;
            else {ticket=++s_ticket;s_cache[slot]=(entry_t){.used=true,.boot=boot,.epoch=epoch,.transaction=transaction,.ticket=ticket,.code=code,.revision=revision,.crc=crc};}
        }
    }
    portEXIT_CRITICAL(&s_remote_lock);
    if (rejected) {reply_result(boot,epoch,transaction,code,IR_RESULT_REJECTED);return;}
    if (duplicate) {if (!pending) reply_result(boot,epoch,transaction,code,status);return;}
    esp_err_t err;
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    if(code>=16)err=infrared_submit_revision(code,revision,crc,epoch,ticket,esp_timer_get_time()+(int64_t)remaining*1000,completed);else
#endif
    err=infrared_submit_code(code,epoch,ticket,esp_timer_get_time()+(int64_t)remaining*1000,completed);
    if (err!=ESP_OK) completed(epoch,ticket,code,err);
}

bool ir_remote_matches(uint32_t epoch)
{portENTER_CRITICAL(&s_remote_lock);bool ok=s_ready&&epoch&&s_epoch==epoch;portEXIT_CRITICAL(&s_remote_lock);return ok;}
void ir_remote_receive(const uint8_t *p,size_t n){receive(p,n,0,0);}
void ir_remote_receive_revision(const uint8_t *p,size_t n)
{
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    if(p&&n==IL_EXEC_BYTES)receive(p,IR_WIRE_REQUEST_BYTES,ir_wire_u32(p+20),ir_wire_u32(p+24));
#else
    (void)p;(void)n;
#endif
}
