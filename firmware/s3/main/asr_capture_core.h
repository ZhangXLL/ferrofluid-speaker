#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define ASR_RATE 16000U
#define ASR_MAX_SAMPLES (ASR_RATE * 8U)
typedef enum {
  ASR_IDLE,
  ASR_ARMED,
  ASR_PROMPT,
  ASR_RECORDING,
  ASR_READY,
  ASR_READING,
  ASR_CLEARING
} asr_phase_t;
typedef struct {
  asr_phase_t phase;
  int16_t *pcm;
  size_t capacity, samples;
  int64_t deadline_ms, start_ms, last_speech_ms;
  size_t speech_samples;
  bool invalid_read;
  const char *reason;
} asr_capture_core_t;
void asr_core_init(asr_capture_core_t *, int16_t *, size_t);
bool asr_core_arm(asr_capture_core_t *, int64_t);
bool asr_core_wake(asr_capture_core_t *, int64_t);
bool asr_core_prompt(asr_capture_core_t *, bool, int64_t);
bool asr_core_prompt_buffer(asr_capture_core_t *, const int16_t *, size_t, bool, bool, int64_t);
void asr_core_feed(asr_capture_core_t *, const int16_t *, size_t, bool,
                   int64_t);
void asr_core_tick(asr_capture_core_t *, int64_t);
void asr_core_cancel(asr_capture_core_t *, const char *);
bool asr_core_lease(asr_capture_core_t *, int64_t);
bool asr_core_read_valid(asr_capture_core_t *, int64_t);
void asr_core_release(asr_capture_core_t *);
void asr_core_cleared(asr_capture_core_t *);
const char *asr_core_phase_name(asr_phase_t);
