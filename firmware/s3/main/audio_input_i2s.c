#include "audio_input_i2s.h"

#include <inttypes.h>
#include <math.h>
#include "audio_analyzer.h"
#include "tuning_port.h"
#include "ferrofluid_control.h"
#include "board_pins.h"
#include "sdkconfig.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "driver/i2s_std.h"
#include "driver/pulse_cnt.h"

static const char *TAG = "audio_i2s";
static bool s_active;

#if CONFIG_FERROFLUID_I2S_PCM_INPUT_ENABLED
enum { BLOCK_FRAMES = 256, QUEUE_BLOCKS = 8 };
typedef struct {
    int16_t samples[BLOCK_FRAMES * 2];
    size_t frames;
    int64_t captured_us;
    uint32_t rate, generation;
} pcm_block_t;

static i2s_chan_handle_t s_rx;
static pcnt_unit_handle_t s_clock_counter;
static pcnt_channel_handle_t s_clock_channel;
static bool s_counter_enabled, s_counter_started;
static QueueHandle_t s_pcm_queue;
static TaskHandle_t s_analysis_task;
static portMUX_TYPE s_overflow_lock = portMUX_INITIALIZER_UNLOCKED;
static uint32_t s_dma_overflows;

/* ISR 仅计数；错误处理、FFT、日志和 GPIO 更新均在任务中执行。 */
static bool IRAM_ATTR on_dma_overflow(i2s_chan_handle_t handle,
                                    i2s_event_data_t *event, void *context)
{
    portENTER_CRITICAL_ISR(&s_overflow_lock);
    ++s_dma_overflows;
    portEXIT_CRITICAL_ISR(&s_overflow_lock);
    return false;
}

/* 在任务侧读取ISR计数，避免与中断更新竞争。 */
static uint32_t overflow_count(void)
{
    portENTER_CRITICAL(&s_overflow_lock);
    uint32_t count = s_dma_overflows;
    portEXIT_CRITICAL(&s_overflow_lock);
    return count;
}

/* 每个 LRCK 上升沿代表一帧。硬件累加可避免任务调度造成采样率误判。 */
static esp_err_t init_clock_counter(void)
{
    pcnt_unit_config_t unit = {
        .low_limit = -1, .high_limit = 30000, .flags.accum_count = true,
    };
    ESP_RETURN_ON_ERROR(pcnt_new_unit(&unit, &s_clock_counter), TAG, "clock counter");
    pcnt_chan_config_t ch = {
        .edge_gpio_num = BOARD_CANDIDATE_I2S_WS_GPIO, .level_gpio_num = -1,
    };
    ESP_RETURN_ON_ERROR(pcnt_new_channel(s_clock_counter, &ch, &s_clock_channel), TAG, "clock channel");
    ESP_RETURN_ON_ERROR(pcnt_channel_set_edge_action(s_clock_channel,
        PCNT_CHANNEL_EDGE_ACTION_INCREASE, PCNT_CHANNEL_EDGE_ACTION_HOLD), TAG, "clock edges");
    ESP_RETURN_ON_ERROR(pcnt_unit_add_watch_point(s_clock_counter, 30000), TAG, "clock accumulator");
    ESP_RETURN_ON_ERROR(pcnt_unit_enable(s_clock_counter), TAG, "clock enable");
    s_counter_enabled = true;
    ESP_RETURN_ON_ERROR(pcnt_unit_clear_count(s_clock_counter), TAG, "clock clear");
    ESP_RETURN_ON_ERROR(pcnt_unit_start(s_clock_counter), TAG, "clock start");
    s_counter_started = true;
    return ESP_OK;
}

/* SBC 支持的采样率；容许 3% 测量误差，不把未知时钟用于 PWM。 */
static uint32_t classify_rate(float measured)
{
    const uint32_t rates[] = {16000, 32000, 44100, 48000};
    for (size_t i = 0; i < sizeof(rates) / sizeof(rates[0]); ++i)
        if (fabsf(measured - rates[i]) < rates[i] * 0.03f) return rates[i];
    return 0;
}

/* 单一任务拥有 FFT 窗口。丢帧代次、采样率变化或过期队列都会重建窗口。 */
static void analyze_task(void *arg)
{
    pcm_block_t block;
    uint32_t generation = UINT32_MAX, rate = 0;
    for (;;) {
        if (xQueueReceive(s_pcm_queue, &block, pdMS_TO_TICKS(100)) != pdTRUE) {
            ferrofluid_control_invalidate();
            audio_analyzer_reset(rate);
            continue;
        }
        if (block.generation != ferrofluid_control_generation() ||
            esp_timer_get_time() - block.captured_us > 100000) {
            /* 旧代次只丢弃；当前代次过期则立即让控制链失效。 */
            if (block.generation == ferrofluid_control_generation())
                ferrofluid_control_invalidate();
            audio_analyzer_reset(rate);
            continue;
        }
        if (block.generation != generation || block.rate != rate) {
            generation = block.generation;
            rate = block.rate;
            audio_analyzer_reset(rate);
        }
        audio_frame_metrics_t metrics;
        if (audio_analyzer_push_stereo(block.samples, block.frames, &metrics)) {
            if (ff_tuning_owned()) metrics.rms = ff_tune_rms(block.samples, block.frames * 2);
            ferrofluid_control_submit(&metrics, block.captured_us, block.generation);
        }
    }
}

/* 搬运任务仅读取和投递，不等待 FFT。超时、溢出或帧不齐均作废当前数据。 */
static void capture_task(void *arg)
{
    pcm_block_t block;
    uint64_t total_frames = 0;
    uint32_t errors = 0, timeouts = 0, queue_drops = 0, seen_overflows = 0;
    uint32_t rate = 0, candidate = 0, confirmations = 0;
    /* 每个测量周期清计数，避免长时间运行累加器溢出。 */
    int64_t clock_us = esp_timer_get_time(), log_us = clock_us;
    for (;;) {
        size_t bytes = 0;
        esp_err_t err = i2s_channel_read(s_rx, block.samples, sizeof(block.samples), &bytes, 50);
        int64_t now = esp_timer_get_time();
        uint32_t overflows = overflow_count();
        bool bad = err != ESP_OK || bytes == 0 || bytes % 4 != 0 || overflows != seen_overflows;
        if (err == ESP_ERR_TIMEOUT) ++timeouts;
        else if (err != ESP_OK || (bytes % 4) != 0) ++errors;
        seen_overflows = overflows;
        if (bad) {
            rate = candidate = confirmations = 0;
            ferrofluid_control_invalidate();
            xQueueReset(s_pcm_queue);
        }
        if (now - clock_us >= 250000) {
            int edges = 0;
            if (pcnt_unit_get_count(s_clock_counter, &edges) != ESP_OK) {
                rate = candidate = confirmations = 0;
                ferrofluid_control_invalidate();
            } else {
                float measured = edges * 1000000.0f / (now - clock_us);
                uint32_t detected = classify_rate(measured);
                if (pcnt_unit_clear_count(s_clock_counter) != ESP_OK) detected = 0;
                if (detected != rate) {
                    if (rate) {
                        rate = 0;
                        ferrofluid_control_invalidate();
                    }
                    if (detected && detected == candidate) ++confirmations;
                    else { candidate = detected; confirmations = 1; }
                    if (detected && confirmations >= 2) {
                        rate = detected;
                        ferrofluid_control_invalidate();
                        ESP_LOGI(TAG, "LRCK locked: %lu Hz (measured %.1f)", (unsigned long)rate, (double)measured);
                    }
                }
            }
            clock_us = esp_timer_get_time();
        }
        if (!bad) {
            total_frames += bytes / 4;
            if (rate) {
                block.frames = bytes / 4;
                block.captured_us = now;
                block.rate = rate;
                block.generation = ferrofluid_control_generation();
                if (xQueueSend(s_pcm_queue, &block, 0) != pdTRUE) {
                    ++queue_drops;
                    ferrofluid_control_invalidate();
                    xQueueReset(s_pcm_queue);
                }
            }
        }
        if (now - log_us >= CONFIG_FERROFLUID_I2S_PCM_LOG_INTERVAL_MS * 1000LL) {
            ESP_LOGI(TAG, "PCM RX: frames=%" PRIu64 " bytes=%" PRIu64
                " rate=%lu errors=%lu timeouts=%lu dma_overflow=%lu queue_drop=%lu",
                total_frames, total_frames * 4, (unsigned long)rate, (unsigned long)errors,
                (unsigned long)timeouts, (unsigned long)overflows, (unsigned long)queue_drops);
            log_us = now;
        }
        /* 无时钟时 read 已等待 50ms；其它错误也避免忙循环。 */
        if (err != ESP_OK) vTaskDelay(pdMS_TO_TICKS(10));
    }
}
#endif

/* 返回初始化成功状态，不代表线上PCM格式或电气质量已通过验收。 */
bool audio_input_i2s_is_active(void)
{
    return s_active;
}

/* S3 BCLK/WS/DIN 均为输入，MCLK/DOUT 不分配，WROOM 保持唯一主机。 */
esp_err_t audio_input_i2s_init(void)
{
#if !CONFIG_FERROFLUID_I2S_PCM_INPUT_ENABLED
    ESP_LOGW(TAG, "PCM input disabled; GPIO4/5/7 untouched");
    return ESP_OK;
#else
    if (s_active) return ESP_OK;
    if (CONFIG_FERROFLUID_STATUS_LED_GPIO == 4 || CONFIG_FERROFLUID_STATUS_LED_GPIO == 5 ||
        CONFIG_FERROFLUID_STATUS_LED_GPIO == 7) return ESP_ERR_INVALID_ARG;
    s_pcm_queue = xQueueCreate(QUEUE_BLOCKS, sizeof(pcm_block_t));
    if (!s_pcm_queue) return ESP_ERR_NO_MEM;
    i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_SLAVE);
    chan.dma_desc_num = 8;
    chan.dma_frame_num = BLOCK_FRAMES;
    esp_err_t err = i2s_new_channel(&chan, NULL, &s_rx);
    if (err != ESP_OK) goto fail;
    i2s_std_config_t config = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(CONFIG_FERROFLUID_I2S_SAMPLE_RATE_HZ),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED, .bclk = BOARD_CANDIDATE_I2S_BCLK_GPIO,
            .ws = BOARD_CANDIDATE_I2S_WS_GPIO, .dout = I2S_GPIO_UNUSED,
            .din = BOARD_CANDIDATE_I2S_DATA_IN_GPIO,
        },
    };
    err = i2s_channel_init_std_mode(s_rx, &config);
    if (err != ESP_OK) goto fail;
    i2s_event_callbacks_t callbacks = { .on_recv_q_ovf = on_dma_overflow };
    err = i2s_channel_register_event_callback(s_rx, &callbacks, NULL);
    if (err != ESP_OK) goto fail;
    err = init_clock_counter();
    if (err != ESP_OK) goto fail;
    if (xTaskCreate(analyze_task, "PcmFFT", 6144, NULL, 5, &s_analysis_task) != pdPASS) {
        err = ESP_ERR_NO_MEM;
        goto fail;
    }
    err = i2s_channel_enable(s_rx);
    if (err != ESP_OK) goto fail;
    if (xTaskCreate(capture_task, "PcmCapture", 4096, NULL, 6, NULL) != pdPASS) {
        i2s_channel_disable(s_rx);
        err = ESP_ERR_NO_MEM;
        goto fail;
    }
    s_active = true;
    ESP_LOGI(TAG, "Philips I2S RX slave: BCLK=4 WS=5 DIN=7; WROOM=26/25/27; LRCK auto-detect");
    return ESP_OK;
fail:
    ferrofluid_control_invalidate();
    if (s_analysis_task) { vTaskDelete(s_analysis_task); s_analysis_task = NULL; }
    if (s_rx) { i2s_del_channel(s_rx); s_rx = NULL; }
    if (s_clock_counter) {
        if (s_counter_started) pcnt_unit_stop(s_clock_counter);
        if (s_counter_enabled) pcnt_unit_disable(s_clock_counter);
        s_counter_started = s_counter_enabled = false;
        if (s_clock_channel) { pcnt_del_channel(s_clock_channel); s_clock_channel = NULL; }
        pcnt_del_unit(s_clock_counter);
        s_clock_counter = NULL;
    }
    vQueueDelete(s_pcm_queue);
    s_pcm_queue = NULL;
    return err;
#endif
}
