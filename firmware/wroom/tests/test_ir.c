#include <assert.h>
#include <setjmp.h>
#include <stdio.h>
#include <string.h>
#define INFRARED_HOST_TEST
#include "../main/infrared.c"

int command_host_lock_depth;
typedef struct { size_t bytes;bool full;unsigned char data[32]; } test_queue_t;
static test_queue_t queues[3];
static unsigned qcount,tx_count,disable_rx,disable_tx,receive_count;
static bool rx_on,tx_on;
static int64_t now_us=1000000;
static int receive_scenario,wait_scenario;
static esp_err_t new_tx_result=ESP_OK,disable_tx_result=ESP_OK;
static jmp_buf worker_exit;
static rmt_rx_event_callbacks_t callback;
static rmt_tx_event_callbacks_t tx_callback;
static rmt_symbol_word_t captured[TX_SYMBOLS];
static size_t captured_count;
static unsigned pin_resets;
static unsigned secondary_resets,mirror_connections,rx_allocations,tx_allocations;
static unsigned pin_signal[40];
static esp_err_t get_io_result=ESP_OK;
static void unlocked(void) {assert(command_host_lock_depth==0);}
int64_t esp_timer_get_time(void) {return now_us;}
const char *esp_err_to_name(esp_err_t e) {return e==ESP_OK?"ESP_OK":"error";}
void vTaskDelay(unsigned ms) {now_us+=ms*1000LL;}
esp_err_t gpio_set_level(int pin,unsigned level) {assert((pin==32 || (CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED && pin==18))&&level==0);return ESP_OK;}
esp_err_t gpio_reset_pin(int pin) {assert(pin==32 || (CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED && pin==18));++pin_resets;if(pin==18)++secondary_resets;return ESP_OK;}
esp_err_t gpio_set_direction(int pin,int mode) {assert((pin==32 || (CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED && pin==18))&&mode==GPIO_MODE_OUTPUT);return ESP_OK;}
esp_err_t gpio_get_io_config(int pin,gpio_io_config_t *out) {assert(pin==32);out->sig_out=pin_signal[pin];return get_io_result;}
void esp_rom_gpio_connect_out_signal(uint32_t pin,uint32_t signal,bool invert,bool oe_invert)
{
    assert(!invert&&!oe_invert);
    if(signal==SIG_GPIO_OUT_IDX) {assert(pin==32 || (CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED&&pin==18));pin_signal[pin]=0;}
    else {assert(pin==18&&signal==pin_signal[32]&&signal);pin_signal[pin]=signal;++mirror_connections;}
}
QueueHandle_t xQueueCreate(unsigned count,size_t bytes)
{assert(count==1&&bytes<=32&&qcount<3);queues[qcount].bytes=bytes;return &queues[qcount++];}
int xQueueSend(QueueHandle_t q,const void *data,unsigned wait)
{(void)wait;unlocked();test_queue_t *queue=q;if(queue->full)return 0;memcpy(queue->data,data,queue->bytes);queue->full=true;return pdTRUE;}
int xQueueSendFromISR(QueueHandle_t q,const void *data,BaseType_t *wake)
{*wake=pdFALSE;return xQueueSend(q,data,0);}
int xQueueReceive(QueueHandle_t q,void *data,unsigned wait)
{
    unlocked();test_queue_t *queue=q;
    if (queue->full) {memcpy(data,queue->data,queue->bytes);queue->full=false;return pdTRUE;}
    if (q==s_jobs) longjmp(worker_exit,1);
    now_us+=wait*1000LL;
    if(q==s_tx_events && wait_scenario==2) infrared_console("ir_cancel");
    if(receive_scenario==3) {infrared_console("ir_cancel");receive_scenario=0;}
    return pdFALSE;
}
void xQueueReset(QueueHandle_t q) {unlocked();((test_queue_t *)q)->full=false;}
void vQueueDelete(QueueHandle_t q) {(void)q;unlocked();}
int xTaskCreate(void (*fn)(void *),const char *name,unsigned stack,void *arg,unsigned prio,void *out)
{assert(fn==worker&&!strcmp(name,"ir_worker")&&stack==4096&&!arg&&prio==2&&!out);return pdPASS;}
esp_err_t rmt_new_rx_channel(const rmt_rx_channel_config_t *c,rmt_channel_handle_t *out)
{unlocked();assert(c->gpio_num==33&&c->resolution_hz==1000000&&c->mem_block_symbols==320);++rx_allocations;*out=(void *)33;return ESP_OK;}
esp_err_t rmt_new_tx_channel(const rmt_tx_channel_config_t *c,rmt_channel_handle_t *out)
{unlocked();assert(c->gpio_num==32&&c->trans_queue_depth==1&&c->mem_block_symbols==64);++tx_allocations;if(new_tx_result==ESP_OK){*out=(void *)32;pin_signal[32]=91;}return new_tx_result;}
esp_err_t rmt_apply_carrier(rmt_channel_handle_t ch,const rmt_carrier_config_t *c)
{assert(ch==(void *)32&&c->frequency_hz==38000&&c->duty_cycle>0.32f&&c->duty_cycle<0.34f);return ESP_OK;}
esp_err_t rmt_rx_register_event_callbacks(rmt_channel_handle_t ch,const rmt_rx_event_callbacks_t *c,void *arg)
{assert(ch==(void *)33&&!arg);callback=*c;return ESP_OK;}
esp_err_t rmt_tx_register_event_callbacks(rmt_channel_handle_t ch,const rmt_tx_event_callbacks_t *c,void *arg)
{assert(ch==(void *)32&&!arg);tx_callback=*c;return ESP_OK;}
esp_err_t rmt_new_copy_encoder(const rmt_copy_encoder_config_t *c,rmt_encoder_handle_t *out)
{(void)c;*out=(void *)1;return ESP_OK;}
esp_err_t rmt_enable(rmt_channel_handle_t ch) {unlocked();if(ch==(void *)33)rx_on=true;else tx_on=true;return ESP_OK;}
esp_err_t rmt_disable(rmt_channel_handle_t ch)
{unlocked();if(ch==(void *)33){rx_on=false;++disable_rx;}else {++disable_tx;if(disable_tx_result!=ESP_OK)return disable_tx_result;tx_on=false;}return ESP_OK;}
static void make_nec(ir_frame_t *frame,uint32_t bits)
{
    ir_frame_reset(frame);assert(ir_frame_append(frame,0,9000));assert(ir_frame_append(frame,1,4500));
    for(unsigned i=0;i<32;++i) {assert(ir_frame_append(frame,0,560));assert(ir_frame_append(frame,1,(bits&(1UL<<i))?1690:560));}
    assert(ir_frame_append(frame,0,560));assert(ir_frame_finish(frame));
}
esp_err_t rmt_receive(rmt_channel_handle_t ch,void *buffer,size_t bytes,const rmt_receive_config_t *c)
{
    unlocked();assert(ch==(void *)33&&rx_on&&buffer==s_rx_symbols&&bytes==sizeof(s_rx_symbols));
    assert(c->signal_range_min_ns==1000&&c->signal_range_max_ns==15000000);++receive_count;
    if(receive_scenario==2 || receive_scenario==3)return ESP_OK;
    ir_frame_t frame;make_nec(&frame,0xCB34ED12UL);
    memset(buffer,0,bytes);
    for(size_t i=0;i<frame.count;++i) {
        rmt_symbol_word_t *v=&s_rx_symbols[i/2];
        if(i%2){v->duration1=frame.pulses[i].duration_us;v->level1=!frame.pulses[i].mark;}
        else {v->duration0=frame.pulses[i].duration_us;v->level0=!frame.pulses[i].mark;}
    }
    rmt_rx_done_event_data_t event={.num_symbols=(frame.count+1)/2,.flags={.is_last=true}};
    if(receive_scenario==1) {event.num_symbols=RX_SYMBOLS;receive_scenario=0;}
    callback.on_recv_done(ch,&event,NULL);return ESP_OK;
}
esp_err_t rmt_transmit(rmt_channel_handle_t ch,rmt_encoder_handle_t enc,const void *buffer,size_t bytes,const rmt_transmit_config_t *c)
{
    unlocked();assert(ch==(void *)32&&enc==(void *)1&&tx_on&&!rx_on);
    if(CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED)assert(pin_signal[18]==pin_signal[32]&&pin_signal[18]==91);
    assert(c->loop_count==0&&!c->flags.eot_level&&c->flags.queue_nonblocking);
    captured_count=bytes/sizeof(rmt_symbol_word_t);assert(captured_count<=TX_SYMBOLS);
    memcpy(captured,buffer,bytes);++tx_count;
    if (!wait_scenario) {rmt_tx_done_event_data_t event={0};tx_callback.on_trans_done(ch,&event,NULL);}
    return ESP_OK;
}
esp_err_t rmt_tx_wait_all_done(rmt_channel_handle_t ch,int ms)
{unlocked();assert(ch==(void *)32&&ms==0&&!wait_scenario);return ESP_OK;}
esp_err_t rmt_encoder_reset(rmt_encoder_handle_t e) {unlocked();assert(e);return ESP_OK;}
esp_err_t rmt_del_encoder(rmt_encoder_handle_t e) {(void)e;return ESP_OK;}
esp_err_t rmt_del_channel(rmt_channel_handle_t c) {(void)c;return ESP_OK;}
static void run_job(void) {if(!setjmp(worker_exit))worker(NULL);assert(!s_busy&&!command_host_lock_depth);}
static void request(const char *cmd) {assert(infrared_console(cmd));run_job();}
static unsigned remote_completions;
static esp_err_t remote_result;
static void remote_done(uint32_t epoch,uint32_t transaction,uint8_t code,esp_err_t result)
{assert(epoch==7&&transaction==9&&code>0&&!s_busy);++remote_completions;remote_result=result;}
int main(void)
{
    ir_frame_t f;uint8_t a,c;
    make_nec(&f,0xCB34ED12UL);assert(ir_frame_nec(&f,&a,&c)&&a==0x12&&c==0x34);
    f.pulses[3].duration_us=2500;assert(!ir_frame_nec(&f,&a,&c));
    make_nec(&f,0x0034ED12UL);assert(!ir_frame_nec(&f,&a,&c));
    ir_frame_reset(&f);assert(ir_frame_append(&f,1,15000)&&f.count==0);
    assert(ir_frame_append(&f,0,560)&&f.pulses[0].mark==1);
    assert(ir_frame_append(&f,0,560)&&f.count==1&&f.pulses[0].duration_us==1120);
    assert(!ir_frame_append(&f,0,1)&&!ir_frame_append(&f,0,32767));
    assert(!ir_frame_finish(&f));
    ir_frame_reset(&f);for(unsigned i=0;i<IR_MAX_PULSES;++i)assert(ir_frame_append(&f,i%2,100));
    assert(!ir_frame_append(&f,0,100));
    ir_frame_reset(&f);for(unsigned i=0;i<6;++i)assert(ir_frame_append(&f,i%2,30000));
    assert(!ir_frame_append(&f,0,30000));
    assert(!decode_capture(RX_SYMBOLS));
    /* More than one classic ESP32 block: complete raw capture must not be
     * silently reduced to the 64-symbol default; a full user buffer is rejected. */
    memset(s_rx_symbols,0,sizeof(s_rx_symbols));
    for(unsigned i=0;i<200;++i) {
        s_rx_symbols[i].duration0=100;s_rx_symbols[i].level0=0;
        s_rx_symbols[i].duration1=100;s_rx_symbols[i].level1=1;
    }
    assert(decode_capture(200)&&s_candidate.count==399&&s_candidate.total_us==39900);
    s_rx_symbols[100].duration0=0;
    assert(!decode_capture(200)); /* Reject data after an early terminator. */
    make_nec(&f,0xCB34ED12UL);
    uint32_t original_us=f.total_us;
    assert(ir_frame_append(&f,1,15000)&&ir_frame_finish(&f));
    assert(f.count==67&&f.total_us==original_us);
    /* Fixed-seed malformed pulse streams: successful frames stay bounded and alternating. */
    uint32_t seed=12345;
    for(unsigned trial=0;trial<300;++trial) {
        ir_frame_reset(&f);
        for(unsigned i=0;i<600;++i) {
            seed=1664525UL*seed+1013904223UL;
            if(!ir_frame_append(&f,(seed>>31)&1,80+((seed>>9)%5000)))break;
        }
        if(ir_frame_finish(&f)) {
            uint32_t sum=0;assert(f.count<=IR_MAX_PULSES&&f.pulses[0].mark&&f.pulses[f.count-1].mark);
            for(size_t i=0;i<f.count;++i) {
                assert(f.pulses[i].duration_us>=80&&f.pulses[i].duration_us<=30000);
                if(i)assert(f.pulses[i].mark!=f.pulses[i-1].mark);sum+=f.pulses[i].duration_us;
            }
            assert(sum==f.total_us&&sum<=IR_MAX_FRAME_US);
        }
    }
    new_tx_result=ESP_FAIL;assert(infrared_init()==ESP_FAIL&&!s_jobs&&!s_rx&&!s_initialized);
    qcount=0;memset(queues,0,sizeof(queues));new_tx_result=ESP_OK;
    assert(infrared_init()==ESP_OK&&!rx_on&&tx_on&&tx_count==0);
    assert(!infrared_console("ir_send extra"));
    request("ir_send");assert(s_result==ESP_ERR_INVALID_STATE&&tx_count==0);
    receive_scenario=1;request("ir_learn");assert(s_result==ESP_OK&&s_have_frame&&!rx_on&&s_saved_count==67&&s_learns==1&&receive_count==2);
    assert(infrared_console("ir_learn"));assert(s_busy);
    assert(infrared_console("ir_send"));assert(tx_count==0);
    receive_scenario=3;run_job();assert(s_result==ESP_ERR_INVALID_STATE&&s_saved_count==67&&!rx_on);
    receive_scenario=2;request("ir_learn");assert(s_result==ESP_ERR_TIMEOUT&&s_have_frame&&!rx_on);
    receive_scenario=0;request("ir_send");assert(s_result==ESP_OK&&s_sent==1&&tx_count==1&&captured_count==34);
    assert(captured[0].level0==1&&captured[0].duration0==9000&&captured[0].level1==0&&captured[0].duration1==4500);
    assert(captured[33].duration0==560&&captured[33].level0==1&&captured[33].duration1==100&&captured[33].level1==0);
    request("ir_send");assert(s_result==ESP_ERR_INVALID_STATE&&tx_count==1);
    ir_frame_t learned=s_frame;
    now_us+=COOLDOWN_US;
    assert(infrared_submit_code(1,7,9,now_us+1000000,remote_done)==ESP_OK);
    run_job();assert(remote_completions==1&&remote_result==ESP_OK&&s_sent==2);
    assert(!memcmp(&s_frame,&learned,sizeof(learned))&&s_code_frame.count==67&&s_code_frame.total_us==68148);
    assert(infrared_submit_code(99,7,9,now_us+1000000,remote_done)==ESP_OK);
    run_job();assert(remote_completions==2&&remote_result==ESP_ERR_NOT_FOUND);
    assert(infrared_submit_code(1,7,9,now_us,remote_done)==ESP_ERR_TIMEOUT);
    now_us+=COOLDOWN_US;
    assert(infrared_submit_code(1,7,9,now_us+1000000,remote_done)==ESP_OK);
    unsigned tx_before=tx_count;infrared_cancel_code_session(7);run_job();
    assert(remote_completions==3&&remote_result==ESP_ERR_INVALID_STATE&&tx_count==tx_before);
    tx_count=1;s_sent=1;
    now_us+=COOLDOWN_US;wait_scenario=1;request("ir_send");assert(s_result==ESP_ERR_TIMEOUT&&tx_count==2&&tx_on&&s_sent==1);
    now_us+=COOLDOWN_US;wait_scenario=2;request("ir_send");assert(s_result==ESP_ERR_INVALID_STATE&&s_sent==1&&tx_on);
    now_us+=COOLDOWN_US;wait_scenario=0;disable_tx_result=ESP_FAIL;unsigned resets=pin_resets;
    request("ir_send");assert(s_fault&&s_result==ESP_FAIL&&pin_resets==resets+1+CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED);
    assert(!pin_signal[32]);
    if(CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED)assert(!pin_signal[18]&&secondary_resets>=3);
    else assert(!secondary_resets&&!mirror_connections);
    unsigned before=tx_count;assert(infrared_console("ir_send"));assert(!s_busy&&tx_count==before);
    disable_tx_result=ESP_OK;s_fault=false;request("ir_clear");assert(!s_have_frame&&!s_saved_count);
    assert(infrared_console("ir_status"));
    puts("IR host passed: NEC/raw polarity, bounds/truncation, init cleanup, learn/retry/timeout/cancel, busy rejection, single TX, cooldown and fault latch");
    return 0;
}
