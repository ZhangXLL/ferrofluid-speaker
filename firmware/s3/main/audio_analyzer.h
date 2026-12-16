#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/* 候选 DSP 参数【待调参】：先 FIR 抗混叠，再抽取，避免原采样率的粗频点。 */
#define AUDIO_FFT_SIZE 512
#define AUDIO_FFT_HOP 128
#define AUDIO_DECIMATION 8
#define AUDIO_FIR_TAPS 255
#define AUDIO_FIR_CUTOFF_HZ 400.0f
#define AUDIO_BAND_LOW_HZ 20.0f
#define AUDIO_BAND_HIGH_HZ 200.0f

typedef struct {
    float rms;             /* FFT模式为FIR后RMS；时域模式为原始PCM RMS。 */
    float low_rms;         /* FFT频带RMS或20Hz高通+200Hz低通后的10ms RMS。 */
    float peak;
    uint32_t sample_rate;
} audio_frame_metrics_t;

/* 单一分析任务拥有内部窗口；初始化和自测须在启动采集任务前执行。 */
esp_err_t audio_analyzer_init(void);
void audio_analyzer_reset(uint32_t sample_rate);
bool audio_analyzer_push_stereo(const int16_t *samples, size_t frames,
                               audio_frame_metrics_t *metrics);
esp_err_t audio_analyzer_run_self_test(void);
