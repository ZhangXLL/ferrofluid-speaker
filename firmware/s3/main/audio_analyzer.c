#include "audio_analyzer.h"

#include <math.h>
#include <string.h>
#include "dsps_fft2r.h"
#include "esp_log.h"
#include "sdkconfig.h"
#include "audio_time_domain.h"
#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#endif

static const char *TAG = "audio_fft";
static float s_ring[AUDIO_FFT_SIZE * 2];
static float s_fir_history[AUDIO_FIR_TAPS][2], s_fir_coeff[AUDIO_FIR_TAPS];
static size_t s_fir_write, s_decimation_phase, s_warmup;
#if defined(_MSC_VER)
__declspec(align(16)) static float s_fft[AUDIO_FFT_SIZE * 2];
#else
static float s_fft[AUDIO_FFT_SIZE * 2] __attribute__((aligned(16)));
#endif
static float s_window[AUDIO_FFT_SIZE];
static float s_window_power;
static size_t s_write, s_count, s_hop;
static uint32_t s_rate;
static bool s_initialized;

/* 清除重叠窗口；断流、采样率改变或丢帧后必须重新收满一窗。 */
void audio_analyzer_reset(uint32_t sample_rate)
{
    audio_time_reset(sample_rate);
    s_write = s_count = s_hop = 0;
    s_fir_write = s_decimation_phase = 0;
    s_warmup = AUDIO_FIR_TAPS;
    memset(s_fir_history, 0, sizeof(s_fir_history));
    /* 每次流重建后按实际 LRCK 重算低通；单位直流增益，不能直接隔点取样。 */
    if (sample_rate >= 16000) {
        float sum = 0;
        for (int i = 0; i < AUDIO_FIR_TAPS; ++i) {
            int n = i - (AUDIO_FIR_TAPS - 1) / 2;
            float fc = AUDIO_FIR_CUTOFF_HZ / sample_rate;
            float sinc = n == 0 ? 2 * fc : sinf(2 * (float)M_PI * fc * n) / ((float)M_PI * n);
            s_fir_coeff[i] = sinc * (0.5f - 0.5f * cosf(2 * (float)M_PI * i / (AUDIO_FIR_TAPS - 1)));
            sum += s_fir_coeff[i];
        }
        for (int i = 0; i < AUDIO_FIR_TAPS; ++i) s_fir_coeff[i] /= sum;
    }
    s_rate = sample_rate;
}

/* 采用官方 ESP-DSP FFT 内核，预计算周期 Hann 窗及功率校正系数。 */
esp_err_t audio_analyzer_init(void)
{
    if (s_initialized) return ESP_OK;
    esp_err_t err = dsps_fft2r_init_fc32(NULL, AUDIO_FFT_SIZE);
    if (err != ESP_OK) return err;
    for (size_t i = 0; i < AUDIO_FFT_SIZE; ++i) {
        s_window[i] = 0.5f - 0.5f * cosf(2.0f * (float)M_PI * i / AUDIO_FFT_SIZE);
        s_window_power += s_window[i] * s_window[i];
    }
    s_initialized = true;
    audio_analyzer_reset(44100);
    return ESP_OK;
}

/* 分别分析 L/R 后平均功率，避免 (L+R)/2 导致反相低音相互抵消。 */
static bool analyze_window(audio_frame_metrics_t *out)
{
    float band_power = 0, time_power = 0, peak = 0;
    for (size_t ch = 0; ch < 2; ++ch) {
        float mean = 0;
        for (size_t i = 0; i < AUDIO_FFT_SIZE; ++i)
            mean += s_ring[2 * ((s_write + i) % AUDIO_FFT_SIZE) + ch];
        mean /= AUDIO_FFT_SIZE;
        for (size_t i = 0; i < AUDIO_FFT_SIZE; ++i) {
            float raw = s_ring[2 * ((s_write + i) % AUDIO_FFT_SIZE) + ch];
            float x = raw - mean;
            time_power += x * x;
            peak = fmaxf(peak, fabsf(raw));
            s_fft[2 * i] = x * s_window[i];
            s_fft[2 * i + 1] = 0;
        }
        if (dsps_fft2r_fc32(s_fft, AUDIO_FFT_SIZE) != ESP_OK ||
            dsps_bit_rev_fc32(s_fft, AUDIO_FFT_SIZE) != ESP_OK) return false;
        /* 单边功率乘 2；除以 N*sum(window^2)，恢复输入 RMS 标度。 */
        for (size_t k = 1; k < AUDIO_FFT_SIZE / 2; ++k) {
            float hz = (float)k * s_rate / (AUDIO_DECIMATION * AUDIO_FFT_SIZE);
            if (hz >= AUDIO_BAND_LOW_HZ && hz <= AUDIO_BAND_HIGH_HZ) {
                float re = s_fft[2 * k], im = s_fft[2 * k + 1];
                band_power += 2 * (re * re + im * im);
            }
        }
    }
    *out = (audio_frame_metrics_t){
        .rms = sqrtf(time_power / (2 * AUDIO_FFT_SIZE)),
        .low_rms = sqrtf(band_power / (2 * AUDIO_FFT_SIZE * s_window_power)),
        .peak = peak, .sample_rate = s_rate,
    };
    return isfinite(out->low_rms) && isfinite(out->rms);
}

/* 输入交错 PCM16：每帧写 FIR 环；只在抽取时刻卷积，左右独立保留。
 * 滤波器预热后收满 512 个降采样点，每 128 点更新；无 ISR 重运算。 */
bool audio_analyzer_push_stereo(const int16_t *samples, size_t frames,
                               audio_frame_metrics_t *metrics)
{
    if (!s_initialized || !samples || !metrics || s_rate < 16000) return false;
#if CONFIG_FERROFLUID_TIME_DOMAIN
    return audio_time_push(samples, frames, metrics);
#endif
    bool ready = false;
    for (size_t i = 0; i < frames; ++i) {
        s_fir_history[s_fir_write][0] = samples[2 * i] / 32768.0f;
        s_fir_history[s_fir_write][1] = samples[2 * i + 1] / 32768.0f;
        s_fir_write = (s_fir_write + 1) % AUDIO_FIR_TAPS;
        if (s_warmup) { --s_warmup; continue; }
        if (++s_decimation_phase < AUDIO_DECIMATION) continue;
        s_decimation_phase = 0;
        float left = 0, right = 0;
        size_t index = s_fir_write;
        for (size_t tap = 0; tap < AUDIO_FIR_TAPS; ++tap) {
            index = index == 0 ? AUDIO_FIR_TAPS - 1 : index - 1;
            left += s_fir_coeff[tap] * s_fir_history[index][0];
            right += s_fir_coeff[tap] * s_fir_history[index][1];
        }
        s_ring[2 * s_write] = left;
        s_ring[2 * s_write + 1] = right;
        s_write = (s_write + 1) % AUDIO_FFT_SIZE;
        if (s_count < AUDIO_FFT_SIZE) {
            if (++s_count < AUDIO_FFT_SIZE) continue;
        } else if (++s_hop < AUDIO_FFT_HOP) continue;
        s_hop = 0;
        ready = analyze_window(metrics);
    }
    return ready;
}

/* 真实正弦、直流和反相双声道测试，只使用内存，不写 GPIO。 */
esp_err_t audio_analyzer_run_self_test(void)
{
    esp_err_t err = audio_analyzer_init();
    if (err != ESP_OK) return err;
#if CONFIG_FERROFLUID_TIME_DOMAIN
    return audio_time_self_test();
#endif
    const uint32_t rates[] = {16000, 32000, 44100, 48000};
    int16_t block[256 * 2];
    for (size_t r = 0; r < sizeof(rates) / sizeof(rates[0]); ++r) {
        float low = 0;
        for (int test = 0; test < 4; ++test) {
            audio_analyzer_reset(rates[r]);
            audio_frame_metrics_t m = {0};
            bool ready = false;
            for (size_t offset = 0; offset < AUDIO_FFT_SIZE * AUDIO_DECIMATION * 2; offset += 256) {
                for (size_t i = 0; i < 256; ++i) {
                    float hz = test == 1 ? 1000.0f : 100.0f;
                    int16_t x = test == 2 ? 10000 :
                        (int16_t)(12000 * sinf(2 * (float)M_PI * hz * (offset + i) / rates[r]));
                    block[2 * i] = x;
                    block[2 * i + 1] = test == 3 ? -x : x;
                }
                ready = audio_analyzer_push_stereo(block, 256, &m) || ready;
#ifdef ESP_PLATFORM
                /* FFT对照自测同样是连续合成运算，定期阻塞让IDLE喂看门狗。
                 * 不改变分析器实时处理路径，也不放宽或关闭看门狗。 */
                if ((offset / 256 + 1) % 16 == 0) vTaskDelay(1);
#endif
            }
            if (!ready) return ESP_FAIL;
            if (test == 0) low = m.low_rms;
            if ((test == 0 && (low < 0.20f || low > 0.30f)) ||
                (test == 1 && m.low_rms > low * 0.02f) ||
                (test == 2 && m.low_rms > 0.00001f) ||
                (test == 3 && fabsf(m.low_rms - low) > 0.001f)) return ESP_FAIL;
        }
    }
    audio_analyzer_reset(44100);
    ESP_LOGI(TAG, "FFT self-test passed: 100 Hz / 1 kHz / DC / opposite stereo, 16/32/44.1/48 kHz");
    return ESP_OK;
}
