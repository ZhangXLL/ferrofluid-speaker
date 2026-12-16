#pragma once

#include <stddef.h>
#include <stdint.h>

#define AUDIO_VOLUME_MAX 127
#define AUDIO_VOLUME_DEFAULT 64

/* May be called by the Bluetooth callback; no audio I/O or allocation. */
void audio_volume_set(uint8_t volume);
uint8_t audio_volume_get(void);
/* A command counter allows the low-priority diagnostic task to report updates
 * without printing from the Bluetooth callback. Counter wraps naturally. */
uint32_t audio_volume_get_updates(void);

/* Single audio-owner task only. PCM is signed 16-bit, interleaved, in place.
 * Every channel in one frame uses the same gain. Changes ramp over 10 ms.
 * No amplification: max volume is bit-exact unity after the ramp. */
void audio_volume_apply(int16_t *pcm, size_t frames, unsigned channels, uint32_t rate);
