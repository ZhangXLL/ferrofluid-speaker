#include "voice_mic_i2s.h"

#include <inttypes.h>
#include <math.h>
#include <stdint.h>

#include "board_pins.h"
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "sdkconfig.h"
#include "voice_sr_test.h"

static const char *TAG = "voice_mic";
static bool s_active;

#if CONFIG_FERROFLUID_VOICE_MIC_ENABLED
enum {
    MIC_BLOCK_SAMPLES = CONFIG_FERROFLUID_VOICE_MIC_SAMPLE_RATE_HZ / 50, /* About 20 ms. */
    MIC_DMA_DESC_NUM = 8,
};

static i2s_chan_handle_t s_rx;
static TaskHandle_t s_capture_task;
static bool s_channel_enabled;
static portMUX_TYPE s_overflow_lock = portMUX_INITIALIZER_UNLOCKED;
static uint32_t s_dma_overflows;

static bool IRAM_ATTR on_dma_overflow(i2s_chan_handle_t handle,
                                      i2s_event_data_t *event,
                                      void *context)
{
    (void)handle;
    (void)event;
    (void)context;
    portENTER_CRITICAL_ISR(&s_overflow_lock);
    ++s_dma_overflows;
    portEXIT_CRITICAL_ISR(&s_overflow_lock);
    return false;
}

static uint32_t overflow_count(void)
{
    portENTER_CRITICAL(&s_overflow_lock);
    uint32_t count = s_dma_overflows;
    portEXIT_CRITICAL(&s_overflow_lock);
    return count;
}

static bool is_reserved_pin(int gpio)
{
    if (gpio == BOARD_BOOT_STRAP_GPIO || gpio == BOARD_USB_OTG_DM_GPIO ||
        gpio == BOARD_USB_OTG_DP_GPIO || gpio == BOARD_RGB_LED_GPIO ||
        gpio == BOARD_CANDIDATE_I2S_BCLK_GPIO || gpio == BOARD_CANDIDATE_I2S_WS_GPIO ||
        gpio == BOARD_CANDIDATE_I2S_DATA_IN_GPIO || gpio == BOARD_CANDIDATE_FERROFLUID_PWM_GPIO) {
        return true;
    }
    return CONFIG_FERROFLUID_STATUS_LED_GPIO >= 0 &&
           gpio == CONFIG_FERROFLUID_STATUS_LED_GPIO;
}

static esp_err_t validate_pins(void)
{
    const int bclk = CONFIG_FERROFLUID_VOICE_MIC_BCLK_GPIO;
    const int ws = CONFIG_FERROFLUID_VOICE_MIC_WS_GPIO;
    const int din = CONFIG_FERROFLUID_VOICE_MIC_DATA_GPIO;
    if (bclk == ws || bclk == din || ws == din) {
        ESP_LOGE(TAG, "BCLK/WS/DIN must use three different GPIOs");
        return ESP_ERR_INVALID_ARG;
    }
    if (!GPIO_IS_VALID_OUTPUT_GPIO(bclk) || !GPIO_IS_VALID_OUTPUT_GPIO(ws) ||
        !GPIO_IS_VALID_GPIO(din)) {
        ESP_LOGE(TAG, "invalid I2S1 pins: BCLK=%d WS=%d DIN=%d", bclk, ws, din);
        return ESP_ERR_INVALID_ARG;
    }
    if (is_reserved_pin(bclk) || is_reserved_pin(ws) || is_reserved_pin(din)) {
        ESP_LOGE(TAG, "I2S1 pin conflicts with an accepted board function: BCLK=%d WS=%d DIN=%d",
                 bclk, ws, din);
        return ESP_ERR_INVALID_ARG;
    }
    return ESP_OK;
}

/* INMP441 places signed 24-bit data in the high bits of a 32-bit I2S slot.
 * Taking the high 16 bits gives a bounded diagnostic PCM stream without
 * changing the music or future ESP-SR pipeline. */
static inline int16_t sample_to_pcm16(int32_t raw)
{
    return (int16_t)(raw >> 16);
}

static void capture_task(void *arg)
{
    (void)arg;
    int32_t samples[MIC_BLOCK_SAMPLES];
#if CONFIG_FERROFLUID_VOICE_SR_TEST_ENABLED
    int16_t pcm16[MIC_BLOCK_SAMPLES];
#endif
    uint64_t total_samples = 0;
    uint64_t interval_samples = 0;
    uint64_t sum_squares = 0;
    uint64_t zero_samples = 0;
    uint64_t clipped_samples = 0;
    uint32_t errors = 0;
    uint32_t timeouts = 0;
    int32_t peak = 0;
    int64_t log_us = esp_timer_get_time();

    for (;;) {
        size_t bytes = 0;
        esp_err_t err = i2s_channel_read(s_rx, samples, sizeof(samples), &bytes,
                                         pdMS_TO_TICKS(100));
        int64_t now = esp_timer_get_time();
        if (err == ESP_ERR_TIMEOUT) {
            ++timeouts;
        } else if (err != ESP_OK || bytes == 0 || bytes % sizeof(samples[0]) != 0) {
            ++errors;
        } else {
            size_t count = bytes / sizeof(samples[0]);
            total_samples += count;
            interval_samples += count;
            for (size_t i = 0; i < count; ++i) {
                int32_t pcm = sample_to_pcm16(samples[i]);
                int32_t magnitude = pcm < 0 ? -pcm : pcm;
                if (magnitude > peak) peak = magnitude;
                if (pcm == 0) ++zero_samples;
                if (magnitude >= 32760) ++clipped_samples;
                sum_squares += (uint64_t)(pcm * pcm);
#if CONFIG_FERROFLUID_VOICE_SR_TEST_ENABLED
                pcm16[i] = (int16_t)pcm;
#endif
            }
#if CONFIG_FERROFLUID_VOICE_SR_TEST_ENABLED
            voice_sr_test_push_pcm16(pcm16, count);
#endif
        }

        if (now - log_us >= CONFIG_FERROFLUID_VOICE_MIC_LOG_INTERVAL_MS * 1000LL) {
            float rms = interval_samples
                ? sqrtf((float)sum_squares / (float)interval_samples) / 32768.0f
                : 0.0f;
            ESP_LOGI(TAG, "INMP441 RX: samples=%" PRIu64
                     " rate=%d rms=%.5f peak=%.5f zero=%" PRIu64
                     " clipped=%" PRIu64 " errors=%lu timeouts=%lu dma_overflow=%lu",
                     total_samples, CONFIG_FERROFLUID_VOICE_MIC_SAMPLE_RATE_HZ,
                     (double)rms, (double)peak / 32768.0,
                     zero_samples, clipped_samples, (unsigned long)errors,
                     (unsigned long)timeouts, (unsigned long)overflow_count());
            interval_samples = 0;
            sum_squares = 0;
            zero_samples = 0;
            clipped_samples = 0;
            peak = 0;
            log_us = now;
        }

        if (err != ESP_OK) vTaskDelay(pdMS_TO_TICKS(10));
    }
}
#endif

bool voice_mic_i2s_is_active(void)
{
    return s_active;
}

esp_err_t voice_mic_i2s_init(void)
{
#if !CONFIG_FERROFLUID_VOICE_MIC_ENABLED
    ESP_LOGI(TAG, "INMP441 disabled; I2S1 and GPIO10/11/12 untouched");
    return ESP_OK;
#else
    if (s_active) return ESP_OK;
    esp_err_t err = validate_pins();
    if (err != ESP_OK) return err;

    i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    chan.dma_desc_num = MIC_DMA_DESC_NUM;
    chan.dma_frame_num = MIC_BLOCK_SAMPLES;
    err = i2s_new_channel(&chan, NULL, &s_rx);
    if (err != ESP_OK) goto fail;

    i2s_std_config_t config = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(CONFIG_FERROFLUID_VOICE_MIC_SAMPLE_RATE_HZ),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT,
                                                        I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = CONFIG_FERROFLUID_VOICE_MIC_BCLK_GPIO,
            .ws = CONFIG_FERROFLUID_VOICE_MIC_WS_GPIO,
            .dout = I2S_GPIO_UNUSED,
            .din = CONFIG_FERROFLUID_VOICE_MIC_DATA_GPIO,
        },
    };
#if CONFIG_FERROFLUID_VOICE_MIC_CHANNEL_RIGHT
    config.slot_cfg.slot_mask = I2S_STD_SLOT_RIGHT;
#else
    config.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;
#endif
    err = i2s_channel_init_std_mode(s_rx, &config);
    if (err != ESP_OK) goto fail;

    i2s_event_callbacks_t callbacks = { .on_recv_q_ovf = on_dma_overflow };
    err = i2s_channel_register_event_callback(s_rx, &callbacks, NULL);
    if (err != ESP_OK) goto fail;
    err = i2s_channel_enable(s_rx);
    if (err != ESP_OK) goto fail;
    s_channel_enabled = true;

    if (xTaskCreate(capture_task, "VoiceMic", 4096, NULL, 4, &s_capture_task) != pdPASS) {
        err = ESP_ERR_NO_MEM;
        goto fail;
    }
    s_active = true;
    ESP_LOGI(TAG, "INMP441 I2S1 master RX active: BCLK=%d WS=%d DIN=%d rate=%d channel=%s",
             CONFIG_FERROFLUID_VOICE_MIC_BCLK_GPIO,
             CONFIG_FERROFLUID_VOICE_MIC_WS_GPIO,
             CONFIG_FERROFLUID_VOICE_MIC_DATA_GPIO,
             CONFIG_FERROFLUID_VOICE_MIC_SAMPLE_RATE_HZ,
#if CONFIG_FERROFLUID_VOICE_MIC_CHANNEL_RIGHT
             "right"
#else
             "left"
#endif
    );
    return ESP_OK;

fail:
    if (s_capture_task) {
        vTaskDelete(s_capture_task);
        s_capture_task = NULL;
    }
    if (s_rx) {
        if (s_channel_enabled) i2s_channel_disable(s_rx);
        i2s_del_channel(s_rx);
        s_rx = NULL;
    }
    s_channel_enabled = false;
    s_active = false;
    return err;
#endif
}
