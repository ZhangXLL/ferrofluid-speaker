#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "infrared.h"
#include "ir_frame.h"
#include "board_pins.h"
#ifdef INFRARED_HOST_TEST
#include "../tests/infrared_host.h"
#else
#include "sdkconfig.h"
#include "driver/gpio.h"
#include "driver/rmt_rx.h"
#include "driver/rmt_tx.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#endif

enum { RX_SYMBOLS=257, TX_SYMBOLS=IR_MAX_PULSES/2+1, LEARN_MS=10000, TX_TIMEOUT_MS=350, COOLDOWN_US=500000 };
typedef enum { JOB_LEARN, JOB_SEND, JOB_DUMP, JOB_CLEAR } job_t;
typedef struct { size_t count; bool last; } rx_event_t;
static const char *TAG="infrared";
static portMUX_TYPE s_lock=portMUX_INITIALIZER_UNLOCKED;
static QueueHandle_t s_jobs,s_rx_events;
static rmt_channel_handle_t s_rx,s_tx;
static rmt_encoder_handle_t s_encoder;
static bool s_busy,s_cancel,s_fault,s_initialized,s_rx_enabled,s_tx_enabled;
static bool s_have_frame;
static size_t s_saved_count;
static uint32_t s_saved_us,s_learns,s_sent;
static int64_t s_last_send_us;
static esp_err_t s_result=ESP_OK;
static const char *s_state="未初始化";
static ir_frame_t s_frame,s_candidate;
static rmt_symbol_word_t s_rx_symbols[RX_SYMBOLS],s_tx_symbols[TX_SYMBOLS];

static void state(const char *name,esp_err_t result)
{
    portENTER_CRITICAL(&s_lock);s_state=name;s_result=result;portEXIT_CRITICAL(&s_lock);
    ESP_LOGI(TAG,"状态=%s result=%s",name,esp_err_to_name(result));
}
static bool cancelled(void)
{
    portENTER_CRITICAL(&s_lock);bool value=s_cancel;portEXIT_CRITICAL(&s_lock);return value;
}
static void fault(void)
{portENTER_CRITICAL(&s_lock);s_fault=true;portEXIT_CRITICAL(&s_lock);}
static void force_tx_low(void)
{
    /* Detach RMT from the pad if the driver cannot confirm a clean stop. */
    (void)gpio_reset_pin(BOARD_IR_TX_GPIO);
    (void)gpio_set_level(BOARD_IR_TX_GPIO,0);
    (void)gpio_set_direction(BOARD_IR_TX_GPIO,GPIO_MODE_OUTPUT);
}
static bool rx_done(rmt_channel_handle_t channel,const rmt_rx_done_event_data_t *event,void *user)
{
    (void)channel;(void)user;
    rx_event_t note={event->num_symbols,event->flags.is_last};
    BaseType_t wake=pdFALSE;
    /* No parsing/printing/allocation/rearming in ISR; one transaction at a time. */
    xQueueSendFromISR(s_rx_events,&note,&wake);
    return wake==pdTRUE;
}
static esp_err_t stop_rx(void)
{
    if (!s_rx_enabled) return ESP_OK;
    esp_err_t err=rmt_disable(s_rx);
    if (err==ESP_OK) s_rx_enabled=false;else fault();
    return err;
}
static bool decode_capture(size_t count)
{
    if (!count || count>=RX_SYMBOLS) return false; /* Full buffer may be truncated. */
    ir_frame_reset(&s_candidate);
    bool ended=false;
    for (size_t i=0;i<count;++i) {
        rmt_symbol_word_t v=s_rx_symbols[i];
        unsigned durations[]={v.duration0,v.duration1},levels[]={v.level0,v.level1};
        for (unsigned j=0;j<2;++j) {
            if (!durations[j]) {ended=true;continue;}
            if (ended || !ir_frame_append(&s_candidate,levels[j],durations[j])) return false;
        }
    }
    return ir_frame_finish(&s_candidate);
}
static esp_err_t learn(void)
{
    state("学习中（10秒内短按原遥控器）",ESP_OK);
    xQueueReset(s_rx_events);
    esp_err_t result=rmt_enable(s_rx);
    if (result!=ESP_OK) return result;
    s_rx_enabled=true;
    /* Hardware filter runs from source clock (not 1MHz symbol clock).
     * Use 1us here; the frame parser separately rejects pulses below 80us. */
    const rmt_receive_config_t config={.signal_range_min_ns=1000,.signal_range_max_ns=15000000};
    int64_t deadline=esp_timer_get_time()+LEARN_MS*1000LL;
    while (esp_timer_get_time()<deadline && !cancelled()) {
        result=rmt_receive(s_rx,s_rx_symbols,sizeof(s_rx_symbols),&config);
        if (result!=ESP_OK) break;
        rx_event_t event={0};bool received=false;
        while (esp_timer_get_time()<deadline && !cancelled()) {
            if (xQueueReceive(s_rx_events,&event,pdMS_TO_TICKS(20))==pdTRUE) {received=true;break;}
        }
        if (!received) {result=cancelled()?ESP_ERR_INVALID_STATE:ESP_ERR_TIMEOUT;break;}
        if (!event.last || !decode_capture(event.count)) {
            ESP_LOGW(TAG,"忽略无效/重复短帧/超长或截断帧：symbols=%u",(unsigned)event.count);
            result=ESP_ERR_INVALID_RESPONSE;continue;
        }
        /* Preserve old learned frame on every failed/cancelled capture. */
        if (cancelled()) {result=ESP_ERR_INVALID_STATE;break;}
        s_frame=s_candidate;
        portENTER_CRITICAL(&s_lock);
        s_have_frame=true;s_saved_count=s_frame.count;s_saved_us=s_frame.total_us;++s_learns;
        portEXIT_CRITICAL(&s_lock);
        uint8_t address,command;
        if (ir_frame_nec(&s_frame,&address,&command))
            ESP_LOGI(TAG,"识别标准NEC address=0x%02x command=0x%02x；回放仍采用原始时序",address,command);
        ESP_LOGI(TAG,"已学习一帧：pulses=%u duration_us=%lu；未发射，使用ir_send手动回放",
            (unsigned)s_frame.count,(unsigned long)s_frame.total_us);
        result=ESP_OK;break;
    }
    if (result==ESP_OK && (cancelled() || esp_timer_get_time()>=deadline))
        result=cancelled()?ESP_ERR_INVALID_STATE:ESP_ERR_TIMEOUT;
    esp_err_t stop=stop_rx();
    xQueueReset(s_rx_events);
    return stop==ESP_OK?result:stop;
}
static esp_err_t send_frame(void)
{
    if (!s_have_frame || !s_frame.count) return ESP_ERR_INVALID_STATE;
    int64_t now=esp_timer_get_time();
    if (s_last_send_us && now-s_last_send_us<COOLDOWN_US) return ESP_ERR_INVALID_STATE;
    if (cancelled()) return ESP_ERR_INVALID_STATE;
    /* Convert active-low receiver mark to active-high carrier gating. */
    memset(s_tx_symbols,0,sizeof(s_tx_symbols));
    for (size_t i=0;i<s_frame.count;++i) {
        rmt_symbol_word_t *v=&s_tx_symbols[i/2];
        if (i%2) {v->duration1=s_frame.pulses[i].duration_us;v->level1=s_frame.pulses[i].mark;}
        else {v->duration0=s_frame.pulses[i].duration_us;v->level0=s_frame.pulses[i].mark;}
    }
    size_t count=(s_frame.count+1)/2;
    /* Final short OFF, not a zero-length mark; eot_level is also LOW. */
    if (s_frame.count%2) {s_tx_symbols[count-1].duration1=100;s_tx_symbols[count-1].level1=0;}
    const rmt_transmit_config_t config={.loop_count=0,.flags={.eot_level=0,.queue_nonblocking=1}};
    state("发送单帧（无自动重复）",ESP_OK);
    esp_err_t result=rmt_transmit(s_tx,s_encoder,s_tx_symbols,count*sizeof(s_tx_symbols[0]),&config);
    if (result!=ESP_OK) return result;
    s_last_send_us=now;
    int64_t deadline=now+TX_TIMEOUT_MS*1000LL;
    while (true) {
        result=rmt_tx_wait_all_done(s_tx,20);
        if (result!=ESP_ERR_TIMEOUT || cancelled() || esp_timer_get_time()>=deadline) break;
    }
    bool cancel=cancelled();
    /* Stop/reset even after successful TX: payload can safely be reused. */
    esp_err_t stop=rmt_disable(s_tx);
    if (stop!=ESP_OK) {fault();force_tx_low();return stop;}
    s_tx_enabled=false;
    esp_err_t reset=rmt_encoder_reset(s_encoder);
    esp_err_t enable=rmt_enable(s_tx);
    s_tx_enabled=enable==ESP_OK;
    if (reset!=ESP_OK || enable!=ESP_OK) {fault();force_tx_low();return reset!=ESP_OK?reset:enable;}
    if (cancel) return ESP_ERR_INVALID_STATE;
    if (result==ESP_OK) {
        portENTER_CRITICAL(&s_lock);++s_sent;portEXIT_CRITICAL(&s_lock);
        ESP_LOGI(TAG,"单帧已发送；不代表目标设备已执行，请观察实物");
    }
    return result;
}
static void dump_frame(void)
{
    printf("IR RAW：单位us，+为载波mark，-为space；carrier=%dHz（配置值，非测量） pulses=%u\n",
        CONFIG_FERROFLUID_IR_CARRIER_HZ,(unsigned)s_frame.count);
    for (size_t i=0;i<s_frame.count;++i)
        printf("%c%u%s",s_frame.pulses[i].mark?'+':'-',s_frame.pulses[i].duration_us,
            i+1==s_frame.count || i%12==11?"\n":" 	");
}
static void worker(void *arg)
{
    (void)arg;job_t job;
    for (;;) {
        xQueueReceive(s_jobs,&job,portMAX_DELAY);
        esp_err_t result=ESP_OK;
        switch(job) {
        case JOB_LEARN:result=learn();break;
        case JOB_SEND:result=send_frame();break;
        case JOB_DUMP:dump_frame();break;
        case JOB_CLEAR:
            ir_frame_reset(&s_frame);
            portENTER_CRITICAL(&s_lock);s_have_frame=false;s_saved_count=0;s_saved_us=0;portEXIT_CRITICAL(&s_lock);break;
        }
        state(cancelled()?"已取消":result==ESP_OK?"完成":"失败",result);
        portENTER_CRITICAL(&s_lock);s_busy=false;portEXIT_CRITICAL(&s_lock);
    }
}
static void cleanup(void)
{
    if (s_rx_enabled) {rmt_disable(s_rx);s_rx_enabled=false;}
    if (s_tx_enabled) {rmt_disable(s_tx);s_tx_enabled=false;}
    if (s_encoder) {rmt_del_encoder(s_encoder);s_encoder=NULL;}
    if (s_rx) {rmt_del_channel(s_rx);s_rx=NULL;}
    if (s_tx) {rmt_del_channel(s_tx);s_tx=NULL;}
    if (s_rx_events) {vQueueDelete(s_rx_events);s_rx_events=NULL;}
    if (s_jobs) {vQueueDelete(s_jobs);s_jobs=NULL;}
    force_tx_low();
}
esp_err_t infrared_init(void)
{
    if (s_initialized) return ESP_ERR_INVALID_STATE;
    s_jobs=xQueueCreate(1,sizeof(job_t));s_rx_events=xQueueCreate(1,sizeof(rx_event_t));
    esp_err_t err=ESP_ERR_NO_MEM;
    if (!s_jobs || !s_rx_events) goto failed;
    const rmt_rx_channel_config_t rx={.gpio_num=BOARD_IR_RX_GPIO,.clk_src=RMT_CLK_SRC_DEFAULT,
        .resolution_hz=1000000,.mem_block_symbols=48};
    const rmt_tx_channel_config_t tx={.gpio_num=BOARD_IR_TX_GPIO,.clk_src=RMT_CLK_SRC_DEFAULT,
        .resolution_hz=1000000,.mem_block_symbols=48,.trans_queue_depth=1};
    err=rmt_new_rx_channel(&rx,&s_rx);if(err!=ESP_OK)goto failed;
    err=rmt_new_tx_channel(&tx,&s_tx);if(err!=ESP_OK)goto failed;
    const rmt_carrier_config_t carrier={.frequency_hz=CONFIG_FERROFLUID_IR_CARRIER_HZ,.duty_cycle=0.33f};
    err=rmt_apply_carrier(s_tx,&carrier);if(err!=ESP_OK)goto failed;
    const rmt_rx_event_callbacks_t callbacks={.on_recv_done=rx_done};
    err=rmt_rx_register_event_callbacks(s_rx,&callbacks,NULL);if(err!=ESP_OK)goto failed;
    rmt_copy_encoder_config_t copy;
    memset(&copy,0,sizeof(copy)); /* IDF6 declares this config as an empty struct. */
    err=rmt_new_copy_encoder(&copy,&s_encoder);if(err!=ESP_OK)goto failed;
    err=rmt_enable(s_tx);if(err!=ESP_OK)goto failed;s_tx_enabled=true;
    if (xTaskCreate(worker,"ir_worker",4096,NULL,2,NULL)!=pdPASS) {err=ESP_ERR_NO_MEM;goto failed;}
    portENTER_CRITICAL(&s_lock);s_initialized=true;portEXIT_CRITICAL(&s_lock);
    state("就绪（未学习、未发射）",ESP_OK);return ESP_OK;
failed:cleanup();state("初始化失败",err);return err;
}
static void print_status(void)
{
    portENTER_CRITICAL(&s_lock);
    bool ready=s_initialized,busy=s_busy,failed=s_fault,saved=s_have_frame;
    const char *name=s_state;esp_err_t result=s_result;
    size_t count=s_saved_count;uint32_t us=s_saved_us,learns=s_learns,sent=s_sent;
    portEXIT_CRITICAL(&s_lock);
    printf("IR 状态=%s ready=%u busy=%u fault=%u learned=%u pulses=%u duration_us=%lu learn_count=%lu sent_count=%lu result=%s\n",
        name,ready,busy,failed,saved,(unsigned)count,(unsigned long)us,(unsigned long)learns,(unsigned long)sent,esp_err_to_name(result));
}
bool infrared_console(const char *line)
{
    if (!strcmp(line,"ir_status")) {print_status();return true;}
    if (!strcmp(line,"ir_cancel")) {
        portENTER_CRITICAL(&s_lock);if(s_busy)s_cancel=true;portEXIT_CRITICAL(&s_lock);return true;
    }
    job_t job;
    if (!strcmp(line,"ir_learn")) job=JOB_LEARN;
    else if (!strcmp(line,"ir_send")) job=JOB_SEND;
    else if (!strcmp(line,"ir_dump")) job=JOB_DUMP;
    else if (!strcmp(line,"ir_clear")) job=JOB_CLEAR;
    else return false;
    portENTER_CRITICAL(&s_lock);
    bool allowed=s_initialized && !s_busy && !s_fault;
    if (allowed) {s_busy=true;s_cancel=false;}
    portEXIT_CRITICAL(&s_lock);
    esp_err_t err=allowed?ESP_OK:ESP_ERR_INVALID_STATE;
    if (allowed && xQueueSend(s_jobs,&job,0)!=pdTRUE) {
        portENTER_CRITICAL(&s_lock);s_busy=false;portEXIT_CRITICAL(&s_lock);err=ESP_ERR_TIMEOUT;
    }
    printf("IR 请求=%s（最终结果看ir_status/infrared日志）\n",esp_err_to_name(err));return true;
}
