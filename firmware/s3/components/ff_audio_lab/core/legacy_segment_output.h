#pragma once

#include "pcm_pipeline.h"

namespace ferrofluid_lab {

// Matches the original tts_spi_play signature; ESP_OK is zero.
using LegacyPlay = int (*)(uint32_t, const uint8_t*, size_t, bool (*)(void), bool*);

struct SegmentOutput {
    Result result = Result::Invalid;
    bool transport_called = false;
    int transport_error = 0;
    bool quiescent = false;
};

// Run on the original TTS worker only. The caller retains its immutable full
// PCM buffer and original authority/guard until this synchronous call returns.
// This seam creates neither a second full-segment buffer nor a transport task.
SegmentOutput PlayLegacySegment(PcmPipeline& pipeline, Identity identity, uint32_t tts_session,
                                const uint8_t* pcm, size_t bytes, bool final_segment,
                                LegacyPlay play, bool (*cancelled)(void));

}  // namespace ferrofluid_lab
