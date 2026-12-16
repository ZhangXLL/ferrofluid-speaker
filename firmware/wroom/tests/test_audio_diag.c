#include <assert.h>
#include <stdio.h>
#include <string.h>
#define PROMPT_HOST_TEST
static const unsigned char resource[] = {0, 0};
static const unsigned char *prompt_start = resource;
static const unsigned char *prompt_end = resource + sizeof(resource);
#include "../components/a2dp_sink_int_codec_utils/audio_sink_service_prompt.c"

static unsigned deny_lock, full, write_count, zeros_after_music, deleted;
static int mutex_held;
static unsigned music_writes;
static size_t queue_bytes, queue_offset;
static int16_t queue_pcm[2400];
static int64_t fake_us;
int64_t esp_timer_get_time(void) { return fake_us; }
SemaphoreHandle_t xSemaphoreCreateMutex(void) { return (void *)1; }
SemaphoreHandle_t xSemaphoreCreateBinary(void) { return (void *)2; }
int xSemaphoreTake(SemaphoreHandle_t sem, unsigned wait)
{ if (sem != s_mutex) return 1; if (deny_lock == 2 || (deny_lock && wait == 0)) return 0; assert(!mutex_held); mutex_held=1; return 1; }
int xSemaphoreGive(SemaphoreHandle_t sem) { if (sem == s_mutex) { assert(mutex_held); mutex_held=0; } return 1; }
int xTaskCreate(void (*fn)(void *), const char *name, unsigned stack, void *arg, unsigned priority, void *handle)
{ (void)fn;(void)name;(void)stack;(void)arg;(void)priority;(void)handle;return 1; }
void vTaskDelete(void *task) { (void)task; ++deleted; }
void vTaskDelay(unsigned ticks) { (void)ticks; }
RingbufHandle_t xRingbufferCreate(unsigned bytes, int type) { (void)bytes;(void)type;return (void *)3; }
int vRingbufferReset(RingbufHandle_t ring)
{ (void)ring; queue_bytes=queue_offset=0; return ESP_OK; }
int xRingbufferSend(RingbufHandle_t ring, const void *pcm, size_t size, unsigned wait)
{
    (void)ring;(void)wait;
    if (full || size > sizeof(queue_pcm) - queue_bytes) return 0;
    if (pcm != (uint8_t *)queue_pcm + queue_bytes)
        memcpy((uint8_t *)queue_pcm + queue_bytes, pcm, size);
    queue_bytes += size; return 1;
}
void *xRingbufferReceiveUpTo(RingbufHandle_t ring, size_t *size, unsigned wait, size_t max)
{
    (void)ring;(void)wait;assert(mutex_held);
    *size=queue_bytes < max ? queue_bytes : max;
    return *size ? (uint8_t *)queue_pcm + queue_offset : NULL;
}
void vRingbufferReturnItem(RingbufHandle_t ring, void *pcm)
{
    (void)ring;assert(!mutex_held);assert(pcm==(uint8_t *)queue_pcm+queue_offset);
    size_t used=queue_bytes<960 ? queue_bytes : 960;
    queue_offset+=used;queue_bytes-=used;
}
void vRingbufferGetInfo(RingbufHandle_t ring, void *a, void *b, void *c, void *d, size_t *bytes)
{ (void)ring;(void)a;(void)b;(void)c;(void)d;*bytes=queue_bytes; }
esp_err_t i2s_new_channel(const i2s_chan_config_t *config, i2s_chan_handle_t *tx, void *rx)
{ (void)config;(void)rx;*tx=(void *)4;return ESP_OK; }
esp_err_t i2s_channel_init_std_mode(i2s_chan_handle_t tx, const i2s_std_config_t *config)
{ (void)tx;assert(config->clk_cfg.rate==44100);return ESP_OK; }
esp_err_t i2s_channel_enable(i2s_chan_handle_t tx) { (void)tx;return ESP_OK; }
esp_err_t i2s_channel_disable(i2s_chan_handle_t tx) { (void)tx;return ESP_OK; }
esp_err_t i2s_channel_reconfig_std_clock(i2s_chan_handle_t tx, const i2s_std_clk_config_t *clock)
{ (void)tx;(void)clock;return ESP_OK; }
esp_err_t i2s_channel_write(i2s_chan_handle_t tx, const void *data, size_t size, size_t *written, uint32_t timeout)
{
    (void)tx;assert(!mutex_held);assert(timeout==100);assert(size==960);*written=size;++write_count;
    fake_us+=6000;
    if (write_count==5) {
        /* Four initial silence writes, then one normal prefetch silence block. */
        assert(s_underruns==0);
        assert(audio_sink_srv_data_output((const uint8_t *)queue_pcm,sizeof(queue_pcm))==sizeof(queue_pcm));
    } else if (write_count>=6 && write_count<=10) {
        const int16_t *pcm=data;
        assert(pcm[479]>=0 && pcm[479]<=1000);++music_writes;
        if (write_count==6) {
            assert(pcm[479]==272); /* Existing startup fade, then 64/127 gain. */
            audio_volume_set(0);
        }
        if (write_count==7) assert(pcm[479]>0 && pcm[479]<503);
        if (write_count==8) {
            for (unsigned i=402;i<480;++i) assert(pcm[i]==0);
            audio_volume_set(127);
        }
        if (write_count==9) assert(pcm[479]>0 && pcm[479]<1000);
        if (write_count==10) assert(pcm[479]==1000);
    } else if (write_count>10) {
        for (size_t i=0;i<size/2;++i) assert(((const int16_t *)data)[i]==0);
        ++zeros_after_music;assert(s_underruns==1);
        if (zeros_after_music==2) return ESP_FAIL; /* Exit real owner loop. */
    }
    return ESP_OK;
}

int main(void)
{
    uint8_t packet[8]={0};
    assert(!audio_sink_srv_data_output(packet,8));
    s_mutex=(void *)1;s_ring=(void *)3;s_ready=s_accept=s_stream=true;
    deny_lock=2;assert(!audio_sink_srv_data_output(packet,8));deny_lock=0;
    s_ready=false;assert(!audio_sink_srv_data_output(packet,8));s_ready=true;
    s_busy=true;assert(!audio_sink_srv_data_output(packet,8));s_busy=false;
    s_accept=false;assert(!audio_sink_srv_data_output(packet,8));s_accept=true;
    assert(!audio_sink_srv_data_output(packet,7));
    assert(!audio_sink_srv_data_output(NULL,8));
    assert(!audio_sink_srv_data_output(packet,0));
    full=1;assert(!audio_sink_srv_data_output(packet,8));full=0;
    deny_lock=1;assert(audio_sink_srv_data_output(packet,8)==8);deny_lock=0;
    assert(s_input_diag.packets[DIAG_NOT_READY]==2);
    assert(s_input_diag.packets[DIAG_LOCK]==1);
    assert(s_input_diag.packets[DIAG_BUSY]==1);
    assert(s_input_diag.packets[DIAG_GATED]==1);
    assert(s_input_diag.packets[DIAG_FORMAT]==3);
    assert(s_input_diag.packets[DIAG_FULL]==1);
    assert(s_input_diag.packets[DIAG_QUEUED]==1 && s_input_diag.bytes[DIAG_QUEUED]==8);
    assert(s_input_diag.packets[DIAG_WAIT_RECOVERED]==1 && s_input_diag.bytes[DIAG_WAIT_RECOVERED]==8);
    discard_locked();assert(s_discard_bytes==8 && queue_bytes==0);
    memset(&s_input_diag,0,sizeof(s_input_diag));
    s_discard_bytes=0;
    for (unsigned i=0;i<2400;++i) queue_pcm[i]=1000;
    owner_task(NULL);
    assert(music_writes==5 && s_music_frames==1200);
    assert(s_underruns==1 && s_prefetch_frames==720);
    assert(s_write_errors==1 && deleted==1 && !s_ready && !s_accept);
    assert(s_input_diag.packets[DIAG_QUEUED]==1 && s_input_diag.bytes[DIAG_QUEUED]==4800);
    for (unsigned i=0;i<2400;++i) assert(queue_pcm[i]==1000); /* No source mutation. */
    puts("音频诊断：短等待恢复入队/超时丢包、锁外处理与I2S写入、清空计数、预缓冲/连续音乐/欠载/写失败通过");
    return 0;
}
