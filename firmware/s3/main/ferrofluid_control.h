#pragma once
#include <stdint.h>
#include "audio_analyzer.h"

esp_err_t ferrofluid_control_init(void);
/* 每次故障推进代次，旧队列中的分析结果不能重新激活输出。 */
void ferrofluid_control_invalidate(void);
uint32_t ferrofluid_control_generation(void);
void ferrofluid_control_prompt_guard(int64_t until_us);
void ferrofluid_control_submit(const audio_frame_metrics_t *metrics,
                              int64_t capture_us, uint32_t generation);
