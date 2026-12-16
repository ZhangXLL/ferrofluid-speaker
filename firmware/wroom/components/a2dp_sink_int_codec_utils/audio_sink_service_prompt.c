#include "sdkconfig.h"
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
#include "audio_sink_service.h"
#include "audio_volume.h"
#include "prompt_pcm.h"
#include "driver/i2s_std.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "freertos/ringbuf.h"
#include "freertos/portmacro.h"
#if CONFIG_FERROFLUID_TTS_ENABLED
#include "esp_timer.h"
static tts_stream_t s_tts;
/* 讯飞源 PCM 固定 16kHz（TTS_RATE，SPI 协议格式不变）。PCM5102A 无 MCLK 时
 * 内部 PLL 在 16kHz/32fs（BCK 512kHz）下锁不稳，因此 WROOM 播放层把源升采样到
 * 48kHz 再输出：48000/16000=3 整数倍，BCK=1.536MHz，与已验证的 44.1kHz 音乐同
 * 一时钟区间；时长、音调不变。每次最多读 80 个源样本（160 字节），3× 后恰好 240
 * 输出帧，满足 write_pcm 的 240 帧上限。 */
#define TTS_OUTPUT_RATE 48000u
#define TTS_SRC_CHUNK 160u
#endif

#ifndef PROMPT_HOST_TEST
extern const uint8_t prompt_start[] asm("_binary_wozai_pcm_start");
extern const uint8_t prompt_end[] asm("_binary_wozai_pcm_end");
#endif
static SemaphoreHandle_t s_mutex, s_initialized;
static RingbufHandle_t s_ring;
static audio_prompt_event_cb_t s_callback;
static i2s_chan_handle_t s_tx;
static esp_err_t s_init_result;
static bool s_ready, s_stream, s_accept, s_pending, s_busy;
static uint32_t s_rate = 44100, s_channels = 2, s_generation;
static uint32_t s_session;
static uint8_t s_event, s_status;
static bool s_session_valid;
static struct { uint32_t id; uint8_t event, status; bool valid; } s_recent[4];
static unsigned s_recent_next;

/* Only short counter copies run under this lock; never log or touch I2S here. */
enum { DIAG_QUEUED, DIAG_LOCK, DIAG_NOT_READY, DIAG_BUSY, DIAG_GATED,
       DIAG_FORMAT, DIAG_FULL, DIAG_WAIT_RECOVERED, DIAG_INPUT_REASONS };
static portMUX_TYPE s_diag_lock = portMUX_INITIALIZER_UNLOCKED;
static struct {
    uint32_t packets[DIAG_INPUT_REASONS], bytes[DIAG_INPUT_REASONS];
} s_input_diag;
/* AudioOwner writes; the low-priority logger takes a spinlock-protected copy. */
static uint32_t s_music_frames, s_prefetch_frames, s_underruns;
static uint32_t s_discard_bytes, s_write_errors;
static uint32_t s_output_rate = 44100;

static void diag_add(uint32_t *counter, uint32_t count)
{
    portENTER_CRITICAL(&s_diag_lock);
    *counter += count;
    portEXIT_CRITICAL(&s_diag_lock);
}

static void diag_input(unsigned reason, size_t bytes)
{
    portENTER_CRITICAL(&s_diag_lock);
    ++s_input_diag.packets[reason];
    s_input_diag.bytes[reason] += bytes;
    portEXIT_CRITICAL(&s_diag_lock);
}

static void diag_log(void)
{
    uint32_t packets[DIAG_INPUT_REASONS], bytes[DIAG_INPUT_REASONS];
    portENTER_CRITICAL(&s_diag_lock);
    memcpy(packets, s_input_diag.packets, sizeof(packets));
    memcpy(bytes, s_input_diag.bytes, sizeof(bytes));
    uint32_t music_frames = s_music_frames, prefetch_frames = s_prefetch_frames;
    uint32_t underruns = s_underruns, discard_bytes = s_discard_bytes;
    uint32_t write_errors = s_write_errors, output_rate = s_output_rate;
    portEXIT_CRITICAL(&s_diag_lock);
    xSemaphoreTake(s_mutex, portMAX_DELAY);
    uint32_t rate = s_rate, channels = s_channels;
    bool ready = s_ready, stream = s_stream, busy = s_busy;
    size_t buffered = 0;
    vRingbufferGetInfo(s_ring, NULL, NULL, NULL, NULL, &buffered);
    xSemaphoreGive(s_mutex);
    ESP_LOGI("audio_diag", "格式: 蓝牙=%luHz/%lu声道 输出=%luHz/16位/双声道 Philips I2S BCK推算=%luHz 缓冲=%u字节 ready=%d stream=%d busy=%d",
             (unsigned long)rate, (unsigned long)channels, (unsigned long)output_rate,
             (unsigned long)(output_rate * 32), (unsigned)buffered, ready, stream, busy);
    ESP_LOGI("audio_diag", "累计入队=%lu包/%lu字节 丢包: 锁竞争=%lu 未就绪=%lu 提示占用=%lu 暂停或切换=%lu 格式=%lu 缓冲满=%lu 短等待恢复=%lu包",
             (unsigned long)packets[DIAG_QUEUED], (unsigned long)bytes[DIAG_QUEUED],
             (unsigned long)packets[DIAG_LOCK], (unsigned long)packets[DIAG_NOT_READY],
             (unsigned long)packets[DIAG_BUSY], (unsigned long)packets[DIAG_GATED],
             (unsigned long)packets[DIAG_FORMAT], (unsigned long)packets[DIAG_FULL],
             (unsigned long)packets[DIAG_WAIT_RECOVERED]);
    ESP_LOGI("audio_diag", "累计音乐输出=%lu帧 欠载=%lu次 等待预缓冲补零=%lu帧 切换清空=%lu字节 I2S写失败=%lu次 音量=%u/127 音量命令=%lu次",
             (unsigned long)music_frames, (unsigned long)underruns,
             (unsigned long)prefetch_frames, (unsigned long)discard_bytes,
             (unsigned long)write_errors, (unsigned)audio_volume_get(),
             (unsigned long)audio_volume_get_updates());
}

static void diag_task(void *arg)
{
    (void)arg;
    for (;;) {
        /* Logging at 115200 baud can block: never do it in AudioOwner/BT callbacks. */
        vTaskDelay(pdMS_TO_TICKS(5000));
        diag_log();
    }
}

static void emit(uint32_t session, uint8_t event, uint8_t status)
{
    xSemaphoreTake(s_mutex, portMAX_DELAY);
    for (unsigned i = 0; i < 4; ++i) {
        if (s_recent[i].valid && s_recent[i].id == session) {
            s_recent[i].event = event; s_recent[i].status = status;
        }
    }
    if (s_session_valid && s_session == session) {
        s_event = event;
        s_status = status;
        if (event >= 3) s_busy = false;
    }
    xSemaphoreGive(s_mutex);
    ESP_LOGI("local_prompt", "session=%lu event=%u status=%u",
             (unsigned long)session, event, status);
    if (s_callback) s_callback(session, event, status);
}

static esp_err_t write_pcm(const int16_t *pcm, size_t frames)
{
    /* AudioOwner is the sole caller. Keep scratch off its 4 KiB stack and
     * preserve source PCM: prompt/TTS fade tails must not be attenuated twice. */
    static int16_t output[240 * 2];
    if (frames > 240) return ESP_FAIL;
    memcpy(output, pcm, frames * 4);
    audio_volume_apply(output, frames, 2, s_output_rate);
    size_t written = 0;
    esp_err_t err = i2s_channel_write(s_tx, output, frames * 4, &written, 100);
    if (err != ESP_OK || written != frames * 4) diag_add(&s_write_errors, 1);
    return err == ESP_OK && written == frames * 4 ? ESP_OK : ESP_FAIL;
}

static esp_err_t silence(void)
{
    int16_t zero[240 * 2] = {0};
    // Two complete DMA rings ensure the last voice samples have left DMA.
    for (unsigned i = 0; i < 4; ++i) {
        if (write_pcm(zero, 240) != ESP_OK) return ESP_FAIL;
    }
    return ESP_OK;
}

static esp_err_t configure(uint32_t rate)
{
    esp_err_t err = i2s_channel_disable(s_tx);
    i2s_std_clk_config_t clock = I2S_STD_CLK_DEFAULT_CONFIG(rate);
    if (err == ESP_OK) err = i2s_channel_reconfig_std_clock(s_tx, &clock);
    if (err == ESP_OK) err = i2s_channel_enable(s_tx);
    if (err == ESP_OK) {
        portENTER_CRITICAL(&s_diag_lock);
        s_output_rate = rate;
        portEXIT_CRITICAL(&s_diag_lock);
    }
    return err;
}

static void discard_locked(void)
{
    // Only AudioOwner resets/consumes; it returns borrowed items before calling here.
    size_t buffered = 0;
    vRingbufferGetInfo(s_ring, NULL, NULL, NULL, NULL, &buffered);
    diag_add(&s_discard_bytes, buffered);
    (void)vRingbufferReset(s_ring);
}

static esp_err_t play_prompt(uint32_t session, uint32_t rate, const int16_t last[2])
{
    int16_t pcm[240 * 2];
    unsigned fade_frames = rate / 100;
    for (unsigned offset = 0; offset < fade_frames; offset += 240) {
        unsigned count = fade_frames - offset < 240 ? fade_frames - offset : 240;
        for (unsigned i = 0; i < count; ++i) {
            for (unsigned ch = 0; ch < 2; ++ch)
                pcm[i * 2 + ch] = (int32_t)last[ch] * (fade_frames - offset - i) / fade_frames;
        }
        if (write_pcm(pcm, count) != ESP_OK) return ESP_FAIL;
    }
    if (silence() != ESP_OK) return ESP_FAIL;
    emit(session, 2, 0);
    size_t samples = (prompt_end - prompt_start) / 2;
    uint32_t frames = (uint64_t)samples * rate / PROMPT_SOURCE_RATE;
    for (uint32_t offset = 0; offset < frames; offset += 240) {
        unsigned count = frames - offset < 240 ? frames - offset : 240;
        for (unsigned i = 0; i < count; ++i) {
            int16_t sample = prompt_pcm_sample(prompt_start, samples, rate, offset + i);
            pcm[i * 2] = sample;
            pcm[i * 2 + 1] = sample;
        }
        if (write_pcm(pcm, count) != ESP_OK) return ESP_FAIL;
    }
    if (silence() != ESP_OK) return ESP_FAIL;
    vTaskDelay(pdMS_TO_TICKS(35));
    return ESP_OK;
}

#if CONFIG_FERROFLUID_TTS_ENABLED
uint8_t audio_sink_srv_tts_request(const tts_packet_t *packet)
{
    if(!s_mutex)return TTS_E_AUDIO;
    xSemaphoreTake(s_mutex,portMAX_DELAY);
    uint8_t error=!s_ready?TTS_E_AUDIO:tts_stream_request(&s_tts,packet,esp_timer_get_time()/1000,
                                                       s_busy && !tts_stream_active(&s_tts));
    if(tts_stream_active(&s_tts)) {s_busy=true;s_accept=false;}
    xSemaphoreGive(s_mutex);return error;
}
void audio_sink_srv_tts_reply(tts_packet_t *packet, uint8_t error)
{
    if(!s_mutex) {memset(packet,0,sizeof(*packet));packet->type=TTS_REPLY;packet->error=TTS_E_AUDIO;return;}
    xSemaphoreTake(s_mutex,portMAX_DELAY);tts_stream_reply(&s_tts,packet,error);xSemaphoreGive(s_mutex);
}
static esp_err_t play_tts(uint32_t rate, const int16_t last[2])
{
    int16_t output[240*2],tail[2]={0}; uint8_t source[TTS_SRC_CHUNK]; esp_err_t err=ESP_OK;
    unsigned fade_frames=rate/100;
    for(unsigned offset=0;offset<fade_frames;offset+=240) {
        unsigned count=fade_frames-offset<240?fade_frames-offset:240;
        for(unsigned i=0;i<count;++i)for(unsigned ch=0;ch<2;++ch)
            output[i*2+ch]=(int32_t)last[ch]*(fade_frames-offset-i)/fade_frames;
        if((err=write_pcm(output,count))!=ESP_OK)return err;
    }
    if((err=silence())!=ESP_OK)return err;
    if(rate!=TTS_OUTPUT_RATE && (err=configure(TTS_OUTPUT_RATE))!=ESP_OK)return err;
    uint8_t final_error=0; uint32_t session=0;
    int64_t output_started=esp_timer_get_time()/1000;
    bool output_logged=false;unsigned dry_writes=0;uint32_t consumed=0;
    int32_t prev=0; bool have_prev=false; /* 跨块保留上一源样本，插值连续 */
    for(;;) {
        xSemaphoreTake(s_mutex,portMAX_DELAY);
        tts_stream_tick(&s_tts,esp_timer_get_time()/1000);
        session=s_tts.session;
        bool aborted=s_tts.aborting,finished=s_tts.ended && s_tts.consumed==s_tts.total;
        final_error=s_tts.error;
        uint32_t sample_offset=s_tts.consumed/2,total_samples=s_tts.total/2;
        size_t n=tts_stream_read(&s_tts,source,sizeof(source));
        uint32_t received=s_tts.received,buffered=s_tts.used;consumed=s_tts.consumed;
        xSemaphoreGive(s_mutex);
        if(aborted||finished)break;
        size_t count=n/2; /* 本块源样本数（16kHz） */
        unsigned out_frames=0; /* 升采样后输出帧数（48kHz），3× */
        for(size_t i=0;i<count;++i) {
            int32_t sample=(int16_t)tts_u16(source+i*2);
            uint32_t index=sample_offset+(uint32_t)i;
            /* 衰减包络仍按源样本域计算：首尾各 160 源样本淡入淡出。 */
            unsigned gain=index<160?index:160;
            if(total_samples-1-index<gain)gain=total_samples-1-index;
            int32_t cur=sample*(int32_t)gain/160;
            int32_t base=have_prev?prev:cur; /* 首样本无前值则持平，不从 0 跳变 */
            /* 3× 线性插值：相邻源样本间插入 1/3、2/3 两点。 */
            for(unsigned k=0;k<3;++k) {
                int32_t v=base+(cur-base)*(int32_t)k/3;
                output[out_frames*2]=output[out_frames*2+1]=(int16_t)v;
                ++out_frames;
            }
            prev=cur; have_prev=true;
        }
        if(!out_frames) {if(have_prev)++dry_writes;memset(output,0,sizeof(output));out_frames=240;}
        if((err=write_pcm(output,out_frames))!=ESP_OK)return err;
        if(n && !output_logged) {
            output_logged=true;
            ESP_LOGI("tts_stream","session=%lu stage=first_i2s_write elapsed_ms=%lld received=%lu buffered=%lu",
                (unsigned long)session,(long long)(esp_timer_get_time()/1000-output_started),
                (unsigned long)received,(unsigned long)buffered);
        }
        tail[0]=output[(out_frames-1)*2];tail[1]=output[(out_frames-1)*2+1];
    }
    /* 取消或断流也淡出，排空 DMA 后才允许恢复音乐。 */
    for(unsigned i=0;i<160;++i)for(unsigned ch=0;ch<2;++ch)output[i*2+ch]=(int32_t)tail[ch]*(160-i)/160;
    if((err=write_pcm(output,160))!=ESP_OK || (err=silence())!=ESP_OK)return err;
    vTaskDelay(pdMS_TO_TICKS(35));
    xSemaphoreTake(s_mutex,portMAX_DELAY);
    tts_stream_finish(&s_tts,final_error);s_busy=false;s_accept=false;discard_locked();
    xSemaphoreGive(s_mutex);
    ESP_LOGI("tts_stream","session=%lu stage=drained elapsed_ms=%lld consumed=%lu dry_ms=%u error=%u",
        (unsigned long)session,(long long)(esp_timer_get_time()/1000-output_started),
        (unsigned long)consumed,dry_writes*5,final_error);
    ESP_LOGI("tts_audio","session=%lu state=%s error=%u",(unsigned long)session,final_error?"失败/取消":"完成",final_error);
    return ESP_OK;
}
#endif

static void owner_task(void *arg)
{
    (void)arg;
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    channel.dma_desc_num = 4;
    channel.dma_frame_num = 120;
    channel.auto_clear = true;
    i2s_std_config_t config = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(44100),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {.mclk = I2S_GPIO_UNUSED, .bclk = CONFIG_EXAMPLE_I2S_BCK_PIN,
            .ws = CONFIG_EXAMPLE_I2S_LRCK_PIN, .dout = CONFIG_EXAMPLE_I2S_DATA_PIN,
            .din = I2S_GPIO_UNUSED},
    };
    esp_err_t err = i2s_new_channel(&channel, &s_tx, NULL);
    if (err == ESP_OK) err = i2s_channel_init_std_mode(s_tx, &config);
    if (err == ESP_OK) err = i2s_channel_enable(s_tx);
    xSemaphoreTake(s_mutex, portMAX_DELAY);
    s_init_result = err;
    s_ready = err == ESP_OK;
    xSemaphoreGive(s_mutex);
    xSemaphoreGive(s_initialized);
    if (err != ESP_OK) { vTaskDelete(NULL); return; }
    ESP_LOGI("audio_diag", "音频诊断已启用: AudioOwner BCK=%d LRCK=%d DIN=%d; 每5秒累计统计",
             CONFIG_EXAMPLE_I2S_BCK_PIN, CONFIG_EXAMPLE_I2S_LRCK_PIN, CONFIG_EXAMPLE_I2S_DATA_PIN);

    uint32_t current_rate = 44100, generation = UINT32_MAX;
    unsigned fade = 0;
    bool prefetch = true;
    int16_t last[2] = {0};
    int16_t pcm[240 * 2];
    for (;;) {
        xSemaphoreTake(s_mutex, portMAX_DELAY);
        bool pending = s_pending;
#if CONFIG_FERROFLUID_TTS_ENABLED
        bool tts_pending=tts_stream_active(&s_tts);
#else
        bool tts_pending=false;
#endif
        uint32_t session = s_session, rate = s_rate, channels = s_channels;
        bool changed = generation != s_generation;
        bool stream = s_stream;
        if (pending || tts_pending || changed) {
            s_accept = false;
            discard_locked();
            generation = s_generation;
            fade = 0;
            prefetch = true;
        }
        if (pending) s_pending = false;
        xSemaphoreGive(s_mutex);
        if (tts_pending) {
#if CONFIG_FERROFLUID_TTS_ENABLED
            err=play_tts(current_rate,last);
            current_rate=TTS_OUTPUT_RATE;last[0]=last[1]=0;generation=UINT32_MAX;
#endif
        } else if (pending) {
            err = play_prompt(session, current_rate, last);
            last[0] = last[1] = 0;
            xSemaphoreTake(s_mutex, portMAX_DELAY);
            discard_locked();
            // Force a fresh configuration/prefetch using the latest BT state.
            generation = UINT32_MAX;
            xSemaphoreGive(s_mutex);
            emit(session, err == ESP_OK ? 3 : 4, err == ESP_OK ? 0 : 3);
        } else if (changed) {
            err = silence();
            if (err == ESP_OK && rate != current_rate) err = configure(rate);
            current_rate = rate;
            last[0] = last[1] = 0;
        } else if (stream) {
            size_t bytes = 0;
            xSemaphoreTake(s_mutex, portMAX_DELAY);
            bool allowed = !s_busy && s_stream && generation == s_generation;
            if (allowed) s_accept = true;
            size_t buffered = 0;
            vRingbufferGetInfo(s_ring, NULL, NULL, NULL, NULL, &buffered);
            if (prefetch && buffered >= 4096) prefetch = false;
            uint8_t *data = allowed && !prefetch ? xRingbufferReceiveUpTo(s_ring, &bytes, 0, 240 * channels * 2) : NULL;
            /* Count a transition to rebuffering, not every zero-filled block. */
            if (allowed && !prefetch && !data) diag_add(&s_underruns, 1);
            xSemaphoreGive(s_mutex);
            if (bytes) {
                size_t frames = bytes / (channels * 2);
                /* Keep the Bluetooth producer's non-blocking state mutex short.
                 * The owner is the only consumer/resetter, so it may safely
                 * copy and return this borrowed item after releasing s_mutex. */
                for (size_t i = 0; i < frames; ++i) {
                    for (unsigned ch = 0; ch < 2; ++ch) {
                        int16_t sample;
                        memcpy(&sample, data + (i * channels + (channels == 1 ? 0 : ch)) * 2, 2);
                        /* Only the first 10 ms need the startup-fade division.
                         * Steady playback copies PCM without a runtime divide. */
                        pcm[i * 2 + ch] = fade < current_rate / 100
                            ? (int32_t)sample * fade / (current_rate / 100) : sample;
                    }
                    if (fade < current_rate / 100) ++fade;
                }
                vRingbufferReturnItem(s_ring, data);
                err = write_pcm(pcm, frames);
                if (err == ESP_OK) diag_add(&s_music_frames, frames);
                last[0] = pcm[(frames - 1) * 2]; last[1] = pcm[(frames - 1) * 2 + 1];
            } else {
                if (allowed) diag_add(&s_prefetch_frames, 240);
                memset(pcm, 0, sizeof(pcm));
                err = write_pcm(pcm, 240);
                fade = 0; last[0] = last[1] = 0;
                prefetch = true;
            }
        } else {
            memset(pcm, 0, sizeof(pcm));
            err = write_pcm(pcm, 240);
        }
        if (err != ESP_OK) {
            xSemaphoreTake(s_mutex, portMAX_DELAY);
            s_ready = false; s_accept = false;
            bool busy = s_busy;
            session = s_session;
#if CONFIG_FERROFLUID_TTS_ENABLED
            bool tts_fault=tts_stream_active(&s_tts);
            if(tts_fault) {tts_stream_finish(&s_tts,TTS_E_AUDIO);s_busy=false;busy=false;}
#endif
            xSemaphoreGive(s_mutex);
            if (busy) emit(session, 4, 3);
            (void)i2s_channel_disable(s_tx);
            ESP_LOGE("local_prompt", "I2S fault latched; reboot required");
            vTaskDelete(NULL); return;
        }
    }
}

esp_err_t audio_sink_srv_prompt_init(audio_prompt_event_cb_t callback)
{
    if (s_mutex) return ESP_ERR_INVALID_STATE;
    s_callback = callback;
    s_mutex = xSemaphoreCreateMutex();
    s_initialized = xSemaphoreCreateBinary();
    s_ring = xRingbufferCreate(RINGBUF_HIGHEST_WATER_LEVEL, RINGBUF_TYPE_BYTEBUF);
    if (!s_mutex || !s_initialized || !s_ring) return ESP_ERR_NO_MEM;
#if CONFIG_FREERTOS_NUMBER_OF_CORES > 1
    /* Bluetooth decoding/controller are pinned to CPU0 in this WROOM config.
     * Keep PCM processing on CPU1; I2S writes still block on DMA normally. */
    if (xTaskCreatePinnedToCore(owner_task, "AudioOwner", 4096, NULL,
                              configMAX_PRIORITIES - 3, NULL, 1) != pdPASS)
#else
    if (xTaskCreate(owner_task, "AudioOwner", 4096, NULL, configMAX_PRIORITIES - 3, NULL) != pdPASS)
#endif
        return ESP_ERR_NO_MEM;
    if (!xSemaphoreTake(s_initialized, pdMS_TO_TICKS(2000))) return ESP_ERR_TIMEOUT;
    if (s_init_result == ESP_OK && xTaskCreate(diag_task, "AudioDiag", 3072, NULL, 1, NULL) != pdPASS)
        ESP_LOGE("audio_diag", "诊断任务创建失败，音频任务继续运行");
    return s_init_result;
}

esp_err_t audio_sink_srv_prompt_request(uint32_t session, uint8_t prompt)
{
    uint8_t event = 4, status = 3;
    xSemaphoreTake(s_mutex, portMAX_DELAY);
    bool duplicate = false;
    for (unsigned i = 0; i < 4; ++i) {
        if (s_recent[i].valid && s_recent[i].id == session) {
            event = s_recent[i].event; status = s_recent[i].status; duplicate = true; break;
        }
    }
    if (duplicate) { /* Replay cached status only. */ }
    else if (prompt != 1) status = 1;
    else if (s_busy) status = 2;
    else if (s_ready) {
        s_session = session; s_session_valid = true;
        s_event = event = 1; s_status = status = 0;
        s_busy = s_pending = true; s_accept = false;
        unsigned slot = s_recent_next++ % 4;
        s_recent[slot].id = session; s_recent[slot].valid = true;
        s_recent[slot].event = 1; s_recent[slot].status = 0;
    }
    xSemaphoreGive(s_mutex);
    if (s_callback) s_callback(session, event, status);
    return status == 0 ? ESP_OK : ESP_FAIL;
}

void audio_sink_srv_open(void) {}
void audio_sink_srv_close(void) { audio_sink_srv_stop(); }
static void set_stream(bool active)
{
    if (!s_mutex) return;
    xSemaphoreTake(s_mutex, portMAX_DELAY);
    if (s_stream != active) { s_stream = active; ++s_generation; s_accept = false; }
    xSemaphoreGive(s_mutex);
}
void audio_sink_srv_start(void) { set_stream(true); }
void audio_sink_srv_stop(void) { set_stream(false); }
void audio_sink_srv_codec_info_update(esp_a2d_mcc_t *mcc)
{
    if (!s_mutex || mcc->type != ESP_A2D_MCT_SBC) return;
    uint32_t rate = 16000;
    if (mcc->cie.sbc_info.samp_freq & ESP_A2D_SBC_CIE_SF_32K) rate = 32000;
    else if (mcc->cie.sbc_info.samp_freq & ESP_A2D_SBC_CIE_SF_44K) rate = 44100;
    else if (mcc->cie.sbc_info.samp_freq & ESP_A2D_SBC_CIE_SF_48K) rate = 48000;
    xSemaphoreTake(s_mutex, portMAX_DELAY);
    s_rate = rate;
    s_channels = mcc->cie.sbc_info.ch_mode & ESP_A2D_SBC_CIE_CH_MODE_MONO ? 1 : 2;
    ++s_generation; s_accept = false;
    xSemaphoreGive(s_mutex);
}
size_t audio_sink_srv_data_output(const uint8_t *data, size_t size)
{
    if (!s_mutex) { diag_input(DIAG_NOT_READY, size); return 0; }
    bool waited = false;
    if (xSemaphoreTake(s_mutex, 0) != pdTRUE) {
        /* A transient overlap with the other core must not drop a whole PCM
         * packet. Never wait indefinitely in BTC: one tick is 10 ms in the
         * shipping config. No PCM conversion or I2S write holds this mutex. */
        if (xSemaphoreTake(s_mutex, 1) != pdTRUE) { diag_input(DIAG_LOCK, size); return 0; }
        waited = true;
    }
    unsigned reason;
    if (!s_ready) reason = DIAG_NOT_READY;
    else if (s_busy) reason = DIAG_BUSY;
    else if (!s_accept || !s_stream) reason = DIAG_GATED;
    else if (!data || !size || size % (s_channels * 2)) reason = DIAG_FORMAT;
    else if (xRingbufferSend(s_ring, data, size, 0) != pdTRUE) reason = DIAG_FULL;
    else reason = DIAG_QUEUED;
    xSemaphoreGive(s_mutex);
    diag_input(reason, size);
    if (waited && reason == DIAG_QUEUED) diag_input(DIAG_WAIT_RECOVERED, size);
    return reason == DIAG_QUEUED ? size : 0;
}
#endif
