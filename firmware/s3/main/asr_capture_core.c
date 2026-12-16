#include "asr_capture_core.h"
#include <string.h>

static void finish(asr_capture_core_t *s, const char *reason) {
  s->reason = reason;
  s->phase = ASR_CLEARING;
}
void asr_core_init(asr_capture_core_t *s, int16_t *pcm, size_t n) {
  *s = (asr_capture_core_t){.pcm = pcm, .capacity = n, .reason = "idle"};
}
bool asr_core_arm(asr_capture_core_t *s, int64_t now) {
  if (s->phase != ASR_IDLE || !s->pcm || s->capacity != ASR_MAX_SAMPLES)
    return false;
  s->samples = s->speech_samples = 0;
  s->invalid_read = false;
  s->phase = ASR_ARMED;
  s->deadline_ms = now + 30000;
  s->reason = "waiting_wake";
  return true;
}
bool asr_core_wake(asr_capture_core_t *s, int64_t now) {
  asr_core_tick(s, now);
  if (s->phase != ASR_ARMED)
    return false;
  s->phase = ASR_PROMPT;
  s->deadline_ms = now + 6000;
  s->reason = "waiting_prompt";
  return true;
}
bool asr_core_prompt(asr_capture_core_t *s, bool success, int64_t now) {
  asr_core_tick(s, now);
  if (s->phase != ASR_PROMPT)
    return false;
  if (!success) {
    finish(s, "prompt_failed");
    return false;
  }
  s->phase = ASR_RECORDING;
  s->start_ms = now;
  if (!s->speech_samples) s->last_speech_ms = now;
  s->deadline_ms = now + 8000;
  s->reason = "recording";
  return true;
}
bool asr_core_prompt_buffer(asr_capture_core_t *s, const int16_t *pcm,
                            size_t n, bool speech, bool played, int64_t now) {
  asr_core_tick(s, now);
  if (s->phase != ASR_PROMPT || !played) return false;
  /* At most one second, in the existing 8s allocation. Never record while
   * playback is active; publication/download still require prompt+tail done. */
  if (!pcm || !n || n > 4096 || s->samples + n > ASR_RATE) {
    finish(s, "prompt_buffer_limit");
    return false;
  }
  memcpy(s->pcm + s->samples, pcm, n * sizeof(int16_t));
  s->samples += n;
  if (speech) { s->speech_samples += n; s->last_speech_ms = now; }
  return true;
}
static void ready(asr_capture_core_t *s, int64_t now, const char *reason) {
  if (s->speech_samples < ASR_RATE / 5) {
    finish(s, "no_speech");
    return;
  }
  s->phase = ASR_READY;
  s->deadline_ms = now + 20000;
  s->reason = reason;
}
void asr_core_feed(asr_capture_core_t *s, const int16_t *pcm, size_t n,
                   bool speech, int64_t now) {
  asr_core_tick(s, now);
  if (s->phase != ASR_RECORDING)
    return;
  if (!pcm || !n || n > 4096) {
    finish(s, "audio_frame_invalid");
    return;
  }
  size_t room = s->capacity - s->samples, copy = n < room ? n : room;
  memcpy(s->pcm + s->samples, pcm, copy * sizeof(*pcm));
  s->samples += copy;
  if (speech) {
    s->speech_samples += copy;
    s->last_speech_ms = now;
  }
  if (s->samples == s->capacity)
    ready(s, now, "sample_limit");
  else if (s->speech_samples && now - s->last_speech_ms >= 700)
    ready(s, now, "vad_end");
}
void asr_core_tick(asr_capture_core_t *s, int64_t now) {
  if (s->phase == ASR_RECORDING) {
    if (now >= s->deadline_ms)
      ready(s, now, "time_limit");
    else if (!s->speech_samples && now - s->start_ms >= 3000)
      finish(s, "no_speech");
  } else if (s->phase == ASR_READING && now >= s->deadline_ms) {
    s->invalid_read = true;
    s->reason = "download_expired";
  } else if ((s->phase == ASR_ARMED || s->phase == ASR_PROMPT ||
              s->phase == ASR_READY) &&
             now >= s->deadline_ms) {
    finish(s, s->phase == ASR_ARMED    ? "wake_timeout"
              : s->phase == ASR_PROMPT ? "prompt_timeout"
                                       : "recording_expired");
  }
}
void asr_core_cancel(asr_capture_core_t *s, const char *reason) {
  if (s->phase == ASR_IDLE || s->phase == ASR_CLEARING)
    return;
  if (s->phase == ASR_READING) {
    s->invalid_read = true;
    s->reason = reason;
  } else
    finish(s, reason);
}
bool asr_core_lease(asr_capture_core_t *s, int64_t now) {
  asr_core_tick(s, now);
  if (s->phase != ASR_READY)
    return false;
  s->phase = ASR_READING;
  s->deadline_ms = now + 10000;
  s->reason = "downloading";
  return true;
}
bool asr_core_read_valid(asr_capture_core_t *s, int64_t now) {
  asr_core_tick(s, now);
  return s->phase == ASR_READING && !s->invalid_read;
}
void asr_core_release(asr_capture_core_t *s) {
  if (s->phase == ASR_READING)
    finish(s, s->invalid_read ? s->reason : "consumed");
}
void asr_core_cleared(asr_capture_core_t *s) {
  if (s->phase != ASR_CLEARING)
    return;
  s->samples = s->speech_samples = 0;
  s->phase = ASR_IDLE;
  s->invalid_read = false;
}
const char *asr_core_phase_name(asr_phase_t p) {
  static const char *names[] = {"idle",  "armed",   "prompt",  "recording",
                                "ready", "reading", "clearing"};
  return (unsigned)p < sizeof(names) / sizeof(names[0]) ? names[p] : "invalid";
}
