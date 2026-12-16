#define CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED 1
#define CONFIG_FERROFLUID_IR_LIBRARY_ENABLED 1
#define main baseline_main
#include "test_ir.c"
#undef main

static ir_frame_t library_frame;
bool ir_library_service_load(uint8_t id,uint32_t rev,uint32_t crc,ir_frame_t *frame)
{if(id!=16||rev!=2||crc!=1234)return false;*frame=library_frame;return true;}

int main(void)
{
    get_io_result=ESP_FAIL;
    assert(infrared_init()==ESP_FAIL&&!s_initialized&&!s_tx&&!s_rx);
    assert(!pin_signal[18]&&!pin_signal[32]&&!mirror_connections);
    get_io_result=ESP_OK;qcount=0;memset(queues,0,sizeof(queues));
    baseline_main();
    cleanup();s_initialized=false;qcount=0;memset(queues,0,sizeof(queues));
    unsigned rx_before=rx_allocations,tx_before=tx_allocations,mirrors_before=mirror_connections;
    assert(infrared_init()==ESP_OK);
    assert(rx_allocations==rx_before+1&&tx_allocations==tx_before+1&&mirror_connections==mirrors_before+1);
    assert(pin_signal[32]==pin_signal[18]&&pin_signal[18]==91);
    receive_scenario=0;assert(infrared_learn_begin(10)==ESP_OK);
    unsigned before=tx_count;run_job();bool done=false;
    assert(infrared_learn_result(10,&library_frame,&done)==ESP_OK&&done&&library_frame.count==67&&tx_count==before);
    for(unsigned i=0;i<3;++i) {
        now_us+=COOLDOWN_US;
        unsigned completions=remote_completions,sent=s_sent;
        assert(infrared_submit_revision(16,2,1234,7,9,now_us+1000000,remote_done)==ESP_OK);
        run_job();
        assert(tx_count==before+i+1&&s_sent==sent+1&&remote_completions==completions+1&&remote_result==ESP_OK);
        assert(pin_signal[32]==pin_signal[18]&&pin_signal[18]==91&&mirror_connections==mirrors_before+1);
    }
    now_us+=COOLDOWN_US;wait_scenario=1;
    assert(infrared_submit_revision(16,2,1234,7,9,now_us+1000000,remote_done)==ESP_OK);run_job();
    assert(remote_result==ESP_ERR_TIMEOUT&&tx_count==before+4);
    assert(pin_signal[18]==pin_signal[32]&&mirror_connections==mirrors_before+1);
    cleanup();assert(!pin_signal[18]&&!pin_signal[32]);
    puts("Dual IR passed: one RX/one TX channel, actual signal fanout, managed learning without TX, one frame/count/callback per command, repeated disable/enable, timeout without retry, both outputs detached on fault/cleanup, init query failure");
    return 0;
}
