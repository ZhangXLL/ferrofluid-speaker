#include "audio_volume.h"
#include "freertos/FreeRTOS.h"
#include "freertos/portmacro.h"

#define UNITY_GAIN 32768
#define DEFAULT_GAIN (AUDIO_VOLUME_DEFAULT * UNITY_GAIN / AUDIO_VOLUME_MAX)

static portMUX_TYPE s_volume_lock = portMUX_INITIALIZER_UNLOCKED;
static uint8_t s_volume = AUDIO_VOLUME_DEFAULT;
static uint32_t s_updates;
/* Only the active output task accesses ramp state. */
static int32_t s_gain = DEFAULT_GAIN, s_target = DEFAULT_GAIN;
static int32_t s_step, s_direction;
static uint32_t s_remaining, s_duration, s_rate, s_remainder, s_error;

void audio_volume_set(uint8_t volume)
{
    if (volume > AUDIO_VOLUME_MAX) volume = AUDIO_VOLUME_MAX;
    portENTER_CRITICAL(&s_volume_lock);
    s_volume = volume;
    ++s_updates;
    portEXIT_CRITICAL(&s_volume_lock);
}

uint8_t audio_volume_get(void)
{
    portENTER_CRITICAL(&s_volume_lock);
    uint8_t volume = s_volume;
    portEXIT_CRITICAL(&s_volume_lock);
    return volume;
}

uint32_t audio_volume_get_updates(void)
{
    portENTER_CRITICAL(&s_volume_lock);
    uint32_t updates = s_updates;
    portEXIT_CRITICAL(&s_volume_lock);
    return updates;
}

void audio_volume_apply(int16_t *pcm, size_t frames, unsigned channels, uint32_t rate)
{
    if (!pcm || !frames || !channels || !rate) return;
    int32_t target = audio_volume_get() * UNITY_GAIN / AUDIO_VOLUME_MAX;
    if (target != s_target || rate != s_rate) {
        s_target = target;
        s_rate = rate;
        s_duration = rate / 100;
        if (!s_duration) s_duration = 1;
        s_remaining = s_duration;
        int32_t delta = s_target - s_gain;
        s_step = delta / (int32_t)s_duration;
        int32_t remainder = delta % (int32_t)s_duration;
        s_direction = remainder < 0 ? -1 : 1;
        s_remainder = remainder < 0 ? -remainder : remainder;
        s_error = 0;
    }
    for (size_t frame = 0; frame < frames; ++frame) {
        if (s_remaining) {
            /* Exact quotient/remainder interpolation: same samples as the old
             * 64-bit divide, with additions only in the per-frame ramp loop. */
            s_gain += s_step;
            s_error += s_remainder;
            if (s_error >= s_duration) {
                s_error -= s_duration;
                s_gain += s_direction;
            }
            if (!--s_remaining) s_gain = s_target;
        }
        for (unsigned ch = 0; ch < channels; ++ch) {
            size_t index = frame * channels + ch;
            pcm[index] = (int32_t)pcm[index] * s_gain / UNITY_GAIN;
        }
    }
}
