#include "legacy_segment_output.h"

#include <algorithm>
#include <cstring>

#include "legacy_protocol.h"

namespace ferrofluid_lab {
namespace {

Result StageSegment(PcmPipeline& pipeline, Identity identity, const uint8_t* pcm, size_t bytes,
                    uint32_t sequence) {
    Frame frame;
    frame.identity = identity;
    for (size_t offset = 0; offset < bytes; offset += frame.samples * 2) {
        frame.sequence = sequence++;
        frame.samples = std::min(kSamplesPerFrame, (bytes - offset) / 2);
        for (size_t i = 0; i < frame.samples; ++i) {
            const uint16_t sample = static_cast<uint16_t>(pcm[offset + 2 * i]) |
                                    static_cast<uint16_t>(pcm[offset + 2 * i + 1]) << 8;
            std::memcpy(&frame.pcm[i], &sample, sizeof(sample));
        }
        auto result = pipeline.Receive(frame);
        if (result != Result::Ok) {
            return result;
        }
        for (const auto stage : {Stage::Decode, Stage::Output}) {
            const auto work = pipeline.Take(stage);
            if (!work) {
                return Result::Incomplete;
            }
            result = pipeline.Complete(*work);
            if (result != Result::Ok) {
                return result;
            }
        }
    }
    return Result::Ok;
}

}  // namespace

SegmentOutput PlayLegacySegment(PcmPipeline& pipeline, Identity identity, uint32_t tts_session,
                                const uint8_t* pcm, size_t bytes, bool final_segment,
                                LegacyPlay play, bool (*cancelled)(void)) {
    if (!tts_session || !pcm || !bytes || bytes > FF_LAB_PCM_MAX || bytes % 2 || !play) {
        return {};
    }
    if (!pipeline.OutputReady()) {
        return {Result::Closed};
    }
    const auto before = pipeline.Snapshot();
    if (before.received != before.output_confirmed || before.reply_ended) {
        return {Result::Incomplete};
    }
    auto result = StageSegment(pipeline, identity, pcm, bytes, before.received);
    if (result != Result::Ok) {
        return {result};
    }
    if (final_segment) {
        result = pipeline.EndReply(identity);
        if (result != Result::Ok) {
            return {result};
        }
    }
    bool quiet = false;
    const int error = play(tts_session, pcm, bytes, cancelled, &quiet);
    if (error == 0 && quiet) {
        const auto last = before.received + static_cast<uint32_t>((bytes + 1279) / 1280) - 1;
        result = final_segment ? pipeline.ConfirmOutputDrained(identity, last)
                               : pipeline.ConfirmSegmentDrained(identity, last);
    } else {
        // Original transport failure/quiet are independent. A confirmed stop
        // can retire the native turn, but it must never become Played.
        pipeline.Cancel(identity);
        if (quiet) {
            pipeline.ConfirmStopped(identity);
        }
        result = Result::Incomplete;
    }
    return {result, true, error, quiet};
}

}  // namespace ferrofluid_lab
