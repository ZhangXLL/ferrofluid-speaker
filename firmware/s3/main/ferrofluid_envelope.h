#pragma once
#include <stdbool.h>
#include <stdint.h>

typedef struct {
    float envelope;
} ferrofluid_envelope_t;

/* 纯数学函数：输入为归一化频带 RMS，输出为千分比占空比 (0..200)。 */
uint16_t ferrofluid_envelope_step(ferrofluid_envelope_t *state, float rms,
    bool valid, float dt_ms, float gate, float full_scale,
    float attack_ms, float release_ms, float gamma, uint16_t ceiling);
