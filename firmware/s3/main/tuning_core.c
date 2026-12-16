#include "tuning_core.h"
#include <math.h>
#include <string.h>

bool ff_tune_validate(const ff_tune_config* c, unsigned ceiling) {
    return c->revision > 0 && c->mode <= 3 && c->minimum <= c->maximum && c->maximum <= ceiling &&
           c->maximum <= 100 && c->millihz >= 100 && c->millihz <= 10000 && c->gate_ppm >= 1 &&
           c->gate_ppm <= 50000 && c->high_percent >= 10 && c->high_percent <= 90;
}

void ff_tune_set(ff_tune_state* s, const ff_tune_config* c, int64_t now) {
    memset(s, 0, sizeof(*s));
    s->config = *c;
    s->owned = s->enabled = true;
    s->origin_us = now;
    s->expires_us = now + 3000000;
}

bool ff_tune_live(const ff_tune_state* s, int64_t now) {
    return s->owned && s->enabled && now < s->expires_us;
}

bool ff_tune_ping(ff_tune_state* s, unsigned revision, int64_t now) {
    if (!ff_tune_live(s, now) || revision != s->config.revision)
        return false;
    s->expires_us = now + 3000000;
    return true;
}

void ff_tune_stop(ff_tune_state* s) {
    s->owned = true;
    s->enabled = s->sound = false;
    s->target = 0;
    s->expires_us = s->sound_until_us = 0;
}

uint16_t ff_tune_step(ff_tune_state* s, bool valid, float rms, int64_t now, uint32_t random) {
    if (!ff_tune_live(s, now) || !valid) {
        s->sound_until_us = 0;
        s->next_us = 0;
        s->sound = false;
        s->target = 0;
        return 0;
    }
    if (isfinite(rms) && rms * 1000000.0f >= s->config.gate_ppm)
        s->sound_until_us = now + 120000;
    s->sound = now < s->sound_until_us;
    if (!s->sound) {
        s->target = 0;
        s->next_us = 0;
        return 0;
    }
    const ff_tune_config* c = &s->config;
    int64_t period = 1000000000LL / c->millihz;
    uint16_t lo = c->minimum * 10, hi = c->maximum * 10;
    switch (c->mode) {
        case 0:
            s->target = lo;
            break;
        case 1:
            if (now >= s->next_us) {
                s->target = lo + (uint16_t)(((uint64_t)random * (hi - lo + 1)) >> 32);
                s->next_us = now + period;
            }
            break;
        case 2: {
            double phase = (double)((now - s->origin_us) % period) / period;
            s->target = lo + (uint16_t)((hi - lo) * (0.5 - 0.5 * cos(6.283185307179586 * phase)));
            break;
        }
        case 3:
            s->target = (now - s->origin_us) % period < period * c->high_percent / 100 ? hi : lo;
            break;
    }
    return s->target;
}

float ff_tune_rms(const int16_t* samples, size_t count) {
    if (!count)
        return 0;
    double sum = 0;
    for (size_t i = 0; i < count; ++i) {
        double sample = samples[i] / 32768.0;
        sum += sample * sample;
    }
    return (float)sqrt(sum / count);
}
