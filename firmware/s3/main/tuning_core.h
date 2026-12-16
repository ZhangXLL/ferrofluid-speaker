#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
    unsigned revision, mode, minimum, maximum, millihz, gate_ppm, high_percent;
} ff_tune_config;

typedef struct {
    ff_tune_config config;
    bool owned, enabled, sound;
    int64_t expires_us, origin_us, next_us, sound_until_us;
    uint16_t target;
} ff_tune_state;

bool ff_tune_validate(const ff_tune_config* config, unsigned ceiling);
void ff_tune_set(ff_tune_state* state, const ff_tune_config* config, int64_t now);
bool ff_tune_ping(ff_tune_state* state, unsigned revision, int64_t now);
void ff_tune_stop(ff_tune_state* state);
bool ff_tune_live(const ff_tune_state* state, int64_t now);
uint16_t ff_tune_step(ff_tune_state* state, bool valid, float rms, int64_t now, uint32_t random);
float ff_tune_rms(const int16_t* samples, size_t count);
