#pragma once

#include <stdint.h>
#include <stddef.h>

#define PROMPT_SOURCE_RATE 16000U

static inline int16_t prompt_pcm_sample(const uint8_t *pcm, size_t count,
                                        uint32_t rate, uint32_t output_index)
{
    if (!count || !rate) return 0;
    uint64_t position = (uint64_t)output_index * PROMPT_SOURCE_RATE;
    size_t index = (size_t)(position / rate);
    if (index >= count) return 0;
    int32_t first = (int16_t)((uint16_t)pcm[index * 2] | (uint16_t)pcm[index * 2 + 1] << 8);
    size_t next = index + 1 < count ? index + 1 : index;
    int32_t second = (int16_t)((uint16_t)pcm[next * 2] | (uint16_t)pcm[next * 2 + 1] << 8);
    int32_t value = first + (int32_t)(((int64_t)(second - first) * (int64_t)(position % rate)) / (int64_t)rate);
    uint32_t total = (uint32_t)((uint64_t)count * rate / PROMPT_SOURCE_RATE);
    if (output_index >= total) return 0;
    uint32_t fade = rate / 100U;
    uint32_t edge = output_index < total - output_index ? output_index : total - output_index;
    if (fade && edge < fade) value = (int32_t)((int64_t)value * edge / fade);
    return (int16_t)value;
}
