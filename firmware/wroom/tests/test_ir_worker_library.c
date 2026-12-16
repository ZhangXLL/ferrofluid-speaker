#define CONFIG_FERROFLUID_IR_LIBRARY_ENABLED 1
#define main baseline_main
#include "test_ir.c"
#undef main
static ir_frame_t library_frame;
bool ir_library_service_load(uint8_t id,uint32_t rev,uint32_t crc,ir_frame_t *f)
{if(id!=16||rev!=2||crc!=1234)return false;*f=library_frame;return true;}
int main(void)
{
 baseline_main();receive_scenario=1;assert(infrared_learn_begin(1)==ESP_OK);assert(infrared_learn_begin(1)==ESP_OK);run_job();
 assert(s_management_done&&s_management_tx==1);unsigned before=tx_count;
 assert(infrared_submit_code(1,7,10,now_us+1000000,remote_done)==ESP_ERR_INVALID_STATE);
 bool done=false;assert(infrared_learn_result(1,&library_frame,&done)==ESP_OK&&done&&library_frame.count==67&&!s_management_tx);
 now_us+=COOLDOWN_US;assert(infrared_submit_revision(16,2,1234,7,9,now_us+1000000,remote_done)==ESP_OK);infrared_learn_cancel(0);run_job();assert(remote_result==ESP_OK&&tx_count==before+1);
 now_us+=COOLDOWN_US;assert(infrared_submit_revision(16,1,1234,7,9,now_us+1000000,remote_done)==ESP_OK);run_job();assert(remote_result==ESP_ERR_NOT_FOUND&&tx_count==before+1);
 receive_scenario=3;assert(infrared_learn_begin(2)==ESP_OK);run_job();assert(infrared_learn_result(2,&library_frame,&done)==ESP_ERR_INVALID_STATE&&done);
 puts("IR worker library passed: real managed capture, duplicate begin, claim blocks transmit, precise revision load and cancelled capture");return 0;
}
