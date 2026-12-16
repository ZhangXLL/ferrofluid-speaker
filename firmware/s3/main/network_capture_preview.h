#pragma once
#include "asr_capture_core.h"
#include <string.h>

#define NCP_PREVIEW_BYTES 32768U

/* Caller holds the capture lock. Copy only committed samples; no read lease. */
static inline bool ncp_copy_preview(const asr_capture_core_t *capture,size_t offset,
                                   uint8_t *out,size_t *bytes){
    size_t total=capture->samples*sizeof(int16_t);
    if(capture->phase<ASR_ARMED||capture->phase>ASR_READY||offset>total)return false;
    *bytes=total-offset;if(*bytes>NCP_PREVIEW_BYTES)*bytes=NCP_PREVIEW_BYTES;
    memcpy(out,(const uint8_t *)capture->pcm+offset,*bytes);return true;
}
