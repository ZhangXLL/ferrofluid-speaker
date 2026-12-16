#define CONFIG_FERROFLUID_IR_LIBRARY_ENABLED 1
#define main baseline_main
#include "test_ir_remote.c"
#undef main
static uint32_t expected_revision,expected_crc;
esp_err_t infrared_submit_revision(uint8_t code,uint32_t rev,uint32_t crc,uint32_t epoch,uint32_t transaction,int64_t deadline,infrared_result_cb_t cb)
{assert(code==16&&rev==expected_revision&&crc==expected_crc);return infrared_submit_code(code,epoch,transaction,deadline,cb);}
int main(void)
{
    baseline_main();memset(s_cache,0,sizeof(s_cache));s_highest=0;ir_remote_session(55);
    uint8_t p[IL_EXEC_BYTES]={0};request(p,1);ir_wire_put32(p+5,55);p[13]=16;ir_wire_put32(p+20,2);ir_wire_put32(p+24,0x12345678);expected_revision=2;expected_crc=0x12345678;
    unsigned before=jobs;ir_remote_receive(p,IR_WIRE_REQUEST_BYTES);assert(jobs==before);
    ir_remote_receive_revision(p,sizeof(p));assert(jobs==before+1);complete();ir_remote_receive_revision(p,sizeof(p));assert(jobs==before+1);
    ir_wire_put32(p+20,3);ir_remote_receive_revision(p,sizeof(p));assert(jobs==before+1&&last[14]==IR_RESULT_REJECTED);
    ir_wire_put32(p+20,2);ir_wire_put32(p+24,0x99999999);ir_remote_receive_revision(p,sizeof(p));assert(jobs==before+1);
    ir_remote_session(56);ir_remote_receive_revision(p,sizeof(p));assert(jobs==before+1);
    puts("Dynamic IR remote passed: revision/CRC dedup, no legacy dynamic send, conflict and old session rejection");return 0;
}
