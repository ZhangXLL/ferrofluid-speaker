#ifndef NETWORK_CAPTURE_CONTINUITY_H
#define NETWORK_CAPTURE_CONTINUITY_H
#include <stdint.h>

/* ESP-SR's VAD can remain in silence for a quiet or rapidly starting utterance
 * even when the captured frame has clear microphone energy. Keep that
 * classification local to the existing capture loop; it is only a fallback
 * when VAD_SPEECH was false and never replaces continuity/error checks. */
static inline bool ncp_audio_speech(const int16_t *pcm, size_t bytes){
    if(!pcm || bytes<2 || (bytes%2))return false;
    size_t samples=bytes/2, loud=0;
    uint64_t sum=0;
    for(size_t i=0;i<samples;i++){
        int32_t value=pcm[i];if(value<0)value=-value;
        if(value>=600)loud++;
        sum+=(uint32_t)value;
    }
    return loud>=samples/20 && sum/samples>=140;
}

/* A receive timeout retains the partial input buffer; only lost/rejected
 * input breaks continuity. Counters before this capture are irrelevant. */
static inline const char *ncp_stream_gap(uint32_t drops,uint32_t errors,
                                       uint32_t baseline_drops,uint32_t baseline_errors){
    if(drops!=baseline_drops)return "audio_queue_drop";
    if(errors!=baseline_errors)return "audio_feed_error";
    return 0;
}
#endif
