#pragma once
#include "stream_protocol.h"
#include "tts_wire.h"

enum {TTS_ANSWER_BEGIN=8,TTS_ANSWER_BOUNDARY=9,TTS_ANSWER_SEGMENTS=16,
      TTS_ANSWER_WALL_MS=240000,TTS_ANSWER_PCM_MAX=16*TTS_PCM_MAX};
#define TTS_ANSWER_CAPABILITY 0x33535446u
typedef tts_pcm_view_t (*tts_answer_source_t)(void *,unsigned);
typedef void (*tts_answer_release_t)(void *,unsigned);
