#pragma once
#include "stream_protocol.h"
#include "tts_wire.h"
#include <math.h>

#define TTS_LOCAL_BYTES 64000u
typedef struct {
    uint8_t *pcm;
    size_t produced;
    int64_t started_ms;
} tts_local_source_t;

/* Generate only the PCM whose release time has arrived, in 10ms blocks.
 * The buffer prefix is immutable once returned to the SPI owner. */
static tts_pcm_view_t tts_local_step(tts_local_source_t *source,int64_t now_ms)
{
    int64_t elapsed=now_ms-source->started_ms;
    size_t released=elapsed>=2000?TTS_LOCAL_BYTES:(size_t)(elapsed/10)*320;
    for(size_t i=source->produced/2;i<released/2;++i) {
        int16_t value=(int16_t)(8000.0*sin(6.28318530717958647692*440.0*(double)i/16000.0));
        tts_put16(source->pcm+i*2,(uint16_t)value);
    }
    source->produced=released;
    return (tts_pcm_view_t){.pcm=source->pcm,.bytes=released,.done=released==TTS_LOCAL_BYTES};
}
