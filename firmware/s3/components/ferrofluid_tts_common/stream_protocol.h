#pragma once
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

/* Additive commands; ordinary BEGIN/DATA/END retain their original semantics.
 * BEGIN advertises the byte budget, END supplies actual size and rolling CRC.
 * Both boards must advertise this capability before any streaming audio starts. */
enum { TTS_STREAM_BEGIN = 6, TTS_STREAM_END = 7 };
#define TTS_STREAM_CAPABILITY 0x32535446u

typedef struct {
    const uint8_t *pcm;
    size_t bytes;
    bool done, failed;
} tts_pcm_view_t;
typedef tts_pcm_view_t (*tts_pcm_source_t)(void *);
