#include <assert.h>
#include <stdio.h>
#include <string.h>
#define PROMPT_HOST_TEST
static const unsigned char resource[] = {0,0,0x00,0x20,0x00,0xe0,0,0};
static const unsigned char *prompt_start = resource;
static const unsigned char *prompt_end = resource + sizeof(resource);
#include "../components/a2dp_sink_int_codec_utils/audio_sink_service_prompt.c"
#ifndef TTS_HOST_TEST
int64_t esp_timer_get_time(void) { return 0; }
#endif

static unsigned last_event, last_status, emitted_session, writes, waits, resets, sends;
static unsigned total_frames, zero_frames, mode, fail_write;
static void observe(uint32_t id, uint8_t event, uint8_t status)
{ emitted_session = id; last_event = event; last_status = status; }
SemaphoreHandle_t xSemaphoreCreateMutex(void) { return (void *)1; }
SemaphoreHandle_t xSemaphoreCreateBinary(void) { return (void *)2; }
int xSemaphoreTake(SemaphoreHandle_t sem, unsigned wait) { (void)sem; (void)wait; return 1; }
int xSemaphoreGive(SemaphoreHandle_t sem) { (void)sem; return 1; }
int xTaskCreate(void (*fn)(void *), const char *name, unsigned stack, void *arg, unsigned priority, void *handle)
{ (void)fn;(void)name;(void)stack;(void)arg;(void)priority;(void)handle;return 1; }
void vTaskDelete(void *task) { (void)task; }
void vTaskDelay(unsigned ticks) { waits += ticks; }
RingbufHandle_t xRingbufferCreate(unsigned bytes, int type) { (void)bytes;(void)type;return (void *)3; }
int vRingbufferReset(RingbufHandle_t ring) { (void)ring; ++resets; return ESP_OK; }
int xRingbufferSend(RingbufHandle_t ring, const void *pcm, size_t size, unsigned wait)
{ (void)ring;(void)pcm;(void)size;(void)wait;++sends;return 1; }
void *xRingbufferReceiveUpTo(RingbufHandle_t ring, size_t *size, unsigned wait, size_t max)
{ (void)ring;(void)size;(void)wait;(void)max;return NULL; }
void vRingbufferReturnItem(RingbufHandle_t ring, void *pcm) { (void)ring;(void)pcm; }
void vRingbufferGetInfo(RingbufHandle_t ring, void *a, void *b, void *c, void *d, size_t *bytes)
{ (void)ring;(void)a;(void)b;(void)c;(void)d;*bytes=0; }
esp_err_t i2s_new_channel(const i2s_chan_config_t *config, i2s_chan_handle_t *tx, void *rx)
{ (void)config;(void)rx;*tx=(void *)4;return ESP_OK; }
esp_err_t i2s_channel_init_std_mode(i2s_chan_handle_t tx, const i2s_std_config_t *config)
{ (void)tx;(void)config;return ESP_OK; }
esp_err_t i2s_channel_enable(i2s_chan_handle_t tx) { (void)tx;return ESP_OK; }
esp_err_t i2s_channel_disable(i2s_chan_handle_t tx) { (void)tx;return ESP_OK; }
esp_err_t i2s_channel_reconfig_std_clock(i2s_chan_handle_t tx, const i2s_std_clk_config_t *clock)
{ (void)tx;(void)clock;return ESP_OK; }
esp_err_t i2s_channel_write(i2s_chan_handle_t tx, const void *data, size_t size, size_t *written, uint32_t timeout)
{
    (void)tx;assert(timeout <= 100);++writes;*written=size;total_frames+=size/4;
#ifdef TTS_HOST_TEST
    tts_host_step();
#endif
    const int16_t *pcm = data;
    bool zero = true;
    for (size_t i=0;i<size/2;++i) if (pcm[i]) zero=false;
    zero_frames = zero ? zero_frames + size/4 : 0;
    assert(last_event < 3);
    assert(s_busy && !s_accept);
    if (writes == 2) {
        if (mode == 1) audio_sink_srv_stop();
        if (mode == 2) audio_sink_srv_close();
        if (mode == 3) {
            esp_a2d_mcc_t mcc = {.type=ESP_A2D_MCT_SBC,.cie.sbc_info={ESP_A2D_SBC_CIE_SF_48K,ESP_A2D_SBC_CIE_CH_MODE_MONO}};
            audio_sink_srv_codec_info_update(&mcc);
        }
    }
    return fail_write == writes ? ESP_FAIL : ESP_OK;
}

static void reset(void)
{
    s_mutex=(void *)1;s_ring=(void *)3;s_callback=observe;s_ready=true;
    s_pending=s_busy=s_session_valid=false;s_event=s_status=0;s_stream=s_accept=true;
    memset(s_recent,0,sizeof(s_recent));s_recent_next=0;
    s_rate=44100;s_channels=2;s_generation=0;
    last_event=last_status=emitted_session=writes=waits=resets=sends=total_frames=zero_frames=mode=fail_write=0;
}
int main(void)
{
    reset();
    assert(audio_sink_srv_prompt_request(123, 1) == ESP_OK);
    assert(s_busy && s_pending && !s_accept && last_event == 1);
    assert(audio_sink_srv_prompt_request(123, 1) == ESP_OK && last_event == 1);
    assert(audio_sink_srv_prompt_request(124, 1) == ESP_FAIL && last_status == 2);
    assert(s_session == 123 && s_busy);
    emit(123, 2, 0);
    assert(audio_sink_srv_prompt_request(123, 0) == ESP_OK && last_event == 2);
    emit(123, 3, 0);
    assert(!s_busy);
    assert(audio_sink_srv_prompt_request(123, 1) == ESP_OK && last_event == 3 && !s_busy);
    assert(audio_sink_srv_prompt_request(125, 0) == ESP_FAIL && !s_busy);
    assert(audio_sink_srv_prompt_request(126, 1) == ESP_OK && s_session == 126);
    assert(audio_sink_srv_prompt_request(123, 1) == ESP_OK && last_event == 3 && s_session == 126);

    for (mode=0;mode<4;++mode) {
        unsigned scenario=mode; reset(); mode=scenario;
        assert(audio_sink_srv_prompt_request(200, 1) == ESP_OK);
        int16_t last[2]={2000,-2000};
        assert(play_prompt(200, 44100, last) == ESP_OK);
        assert(last_event == 2 && waits >= 35 && zero_frames >= 960);
        emit(200, 3, 0);
        assert(!s_busy && last_event == 3);
        if (mode==1 || mode==2) assert(!s_stream);
        if (mode==3) assert(s_rate==48000 && s_channels==1);
    }
    reset(); fail_write=1;
    audio_sink_srv_prompt_request(300, 1);
    int16_t last[2]={0};
    assert(play_prompt(300, 44100, last) == ESP_FAIL);
    emit(300, 4, 3);assert(!s_busy && last_status==3);
    reset();
    uint8_t pcm[8]={0};
    assert(audio_sink_srv_data_output(pcm, sizeof(pcm)) == sizeof(pcm) && sends==1);
    audio_sink_srv_prompt_request(400, 1);
    assert(audio_sink_srv_data_output(pcm, sizeof(pcm)) == 0 && sends==1);
    emit(400, 3, 0);
    audio_sink_srv_stop();assert(audio_sink_srv_data_output(pcm, sizeof(pcm))==0);
    puts("播放代码：重复请求不重播、忙状态、只查询不启动、音乐抢占、暂停/断开/配置更新、DMA尾部、I2S失败通过");
    return 0;
}
