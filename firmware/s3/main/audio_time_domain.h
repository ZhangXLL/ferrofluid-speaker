#pragma once
#include "audio_analyzer.h"
/* 单一分析任务持有滤波状态；故障或采样率改变时清空。 */
void audio_time_reset(uint32_t rate);
bool audio_time_push(const int16_t *pcm, size_t frames, audio_frame_metrics_t *out);
esp_err_t audio_time_self_test(void);
