#include <assert.h>
#include <stdio.h>
#include <string.h>
#define IR_REMOTE_HOST_TEST
#include "../main/ir_remote.c"
int command_host_lock_depth;
static int64_t now=1000000;
static unsigned jobs,replies,cancels;
void infrared_cancel_code_session(uint32_t epoch) {assert(!command_host_lock_depth&&epoch);++cancels;}
static uint8_t last[IR_WIRE_RESULT_BYTES];
static infrared_result_cb_t done;
static uint32_t job_epoch,job_transaction;static uint8_t job_code;
uint32_t esp_random(void) {return 100;}
int64_t esp_timer_get_time(void) {return now;}
esp_err_t infrared_init(void) {return ESP_OK;}
esp_err_t infrared_submit_code(uint8_t code,uint32_t epoch,uint32_t transaction,int64_t deadline,infrared_result_cb_t cb)
{assert(!command_host_lock_depth&&deadline>now);++jobs;done=cb;job_epoch=epoch;job_transaction=transaction;job_code=code;return ESP_OK;}
static esp_err_t reply(const uint8_t *p,size_t size)
{assert(!command_host_lock_depth&&size==sizeof(last));memcpy(last,p,size);++replies;return ESP_OK;}
static void complete(void) {done(job_epoch,job_transaction,job_code,ESP_OK);}
static void request(uint8_t *p,uint32_t txn)
{memset(p,0,IR_WIRE_REQUEST_BYTES);p[0]=1;ir_wire_put32(p+1,ir_remote_boot());ir_wire_put32(p+5,7);ir_wire_put32(p+9,txn);p[13]=1;p[14]=0xe8;p[15]=3;ir_wire_put32(p+16,(uint32_t)(now/1000)+1000);}
int main(void)
{
    assert(ir_remote_init(reply)==ESP_OK);ir_remote_session(7);
    uint8_t p[IR_WIRE_REQUEST_BYTES];request(p,1);
    ir_remote_receive(p,sizeof(p));assert(jobs==1&&replies==0);
    ir_remote_receive(p,sizeof(p));assert(jobs==1&&replies==0);
    complete();assert(replies==1&&last[14]==IR_RESULT_SENT);
    ir_remote_receive(p,sizeof(p));assert(jobs==1&&replies==2&&last[14]==IR_RESULT_SENT);
    p[13]=2;ir_remote_receive(p,sizeof(p));assert(jobs==1&&last[14]==IR_RESULT_REJECTED);
    for(unsigned i=2;i<40;++i){request(p,i);ir_remote_receive(p,sizeof(p));complete();}
    unsigned count=jobs;request(p,1);ir_remote_receive(p,sizeof(p));assert(jobs==count&&last[14]==IR_RESULT_REJECTED);
    request(p,40);ir_wire_put32(p+16,(uint32_t)(now/1000)-1);ir_remote_receive(p,sizeof(p));assert(jobs==count);
    request(p,40);ir_wire_put32(p+16,(uint32_t)(now/1000)+2000);ir_remote_receive(p,sizeof(p));assert(jobs==count);
    request(p,40);ir_remote_session(8);ir_remote_session(7);ir_remote_receive(p,sizeof(p));assert(jobs==count);
    assert(cancels==2);
    request(p,1);ir_remote_receive(p,sizeof(p));assert(jobs==count+1);complete();
    request(p,2);ir_wire_put32(p+1,0);ir_remote_receive(p,sizeof(p));assert(jobs==count+1);
    ir_remote_receive(p,sizeof(p)-1);assert(jobs==count+1);
    /* An old in-flight completion cannot complete a new session's same wire transaction. */
    request(p,2);ir_remote_receive(p,sizeof(p));
    infrared_result_cb_t old_done=done;uint32_t old_ticket=job_transaction;
    uint32_t old_boot=ir_remote_boot();
    ir_remote_session(9);ir_remote_session(7);
    request(p,2);ir_remote_receive(p,sizeof(p));
    unsigned before=replies;old_done(7,old_ticket,1,ESP_OK);
    assert(replies==before+1&&ir_wire_u32(last+1)==old_boot);
    complete();assert(ir_wire_u32(last+1)==ir_remote_boot()&&last[14]==IR_RESULT_SENT);
    old_done(7,old_ticket,1,ESP_OK);assert(replies==before+2);
    puts("IR remote passed: pending/terminal duplicates, conflicts, eviction highwater, old nonce/session, expired wire deadline, malformed payload; no replay");return 0;
}
