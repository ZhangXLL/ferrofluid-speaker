#pragma once

#include <array>
#include <chrono>
#include <cstdint>
#include <mutex>
#include <optional>

#include "fixed_queue.h"

namespace ferrofluid_lab {

constexpr size_t kSamplesPerFrame = 640;  // Lab PCM: 16 kHz, mono, S16, 40 ms.
constexpr size_t kQueueCapacity = 4;

struct Identity {
    uint64_t turn = 0;
    uint32_t generation = 0;
    bool operator==(const Identity& other) const {
        return turn == other.turn && generation == other.generation;
    }
    bool operator!=(const Identity& other) const { return !(*this == other); }
};

struct Frame {
    Identity identity;
    uint32_t sequence = 0;
    size_t samples = kSamplesPerFrame;
    std::array<int16_t, kSamplesPerFrame> pcm{};
};

enum class Stage : size_t { Encode, Network, Decode, Output, Count };
enum class Result { Ok, Full, Stale, Closed, Invalid, Busy, Incomplete };
enum class State { Idle, Active, Cancelling, Cancelled, Played };
enum class Marker : size_t {
    CaptureEnded,
    UploadDrained,
    LastSpeech,
    AsrFinal,
    ToolDispatched,
    FirstReplyQueued,
    FirstOutputDequeued,
    FirstAudible,
    OutputDrainConfirmed,
    CancelRequested,
    StopConfirmed,
    Count
};

struct Work {
    Stage stage;
    uint64_t ticket;
    Frame frame;
};

struct Statistics {
    State state = State::Idle;
    bool capture_valid = true;
    bool capture_ended = false;
    bool reply_ended = false;
    std::array<size_t, 4> queued{};
    std::array<size_t, 4> high_water{};
    std::array<size_t, 4> full_count{};
    std::array<bool, 4> in_flight{};
    uint32_t captured = 0;
    uint32_t uploaded = 0;
    uint32_t received = 0;
    uint32_t output_submitted = 0;
    uint32_t output_confirmed = 0;
    uint32_t stale_completions = 0;
    std::array<std::optional<int64_t>, static_cast<size_t>(Marker::Count)> timings_ms{};
};

// An isolated PCM scheduling prototype. No ASR, codec, network or hardware calls.
// Callers perform slow work after Take() returns, then acknowledge via Complete().
class PcmPipeline {
public:
    Result Begin(Identity identity);
    Result BeginOutput(Identity identity);
    Result Capture(const Frame& frame);
    Result Receive(const Frame& frame);
    Result EndCapture(Identity identity);
    Result EndReply(Identity identity);
    std::optional<Work> Take(Stage stage);
    Result Complete(const Work& work);
    Result Cancel(Identity identity);
    Result ConfirmStopped(Identity identity);
    Result ConfirmOutputDrained(Identity identity, uint32_t last_sequence);
    Result ConfirmSegmentDrained(Identity identity, uint32_t last_sequence);
    Result Record(Identity identity, Marker marker);
    bool UploadDrained() const;
    bool OutputReady() const;
    Statistics Snapshot() const;

private:
    Result BeginLocked(Identity identity, bool output_only);
    bool OutputReadyLocked() const;
    Result Submit(const Frame& frame, bool capture);
    bool UploadDrainedLocked() const;
    bool OutputDrainedLocked() const;
    void MarkLocked(Marker marker);
    void ClearQueuesLocked();
    bool HasWorkLocked() const;

    mutable std::mutex mutex_;
    std::array<FixedQueue<Frame, kQueueCapacity>, 4> queues_;
    std::array<std::optional<Work>, 4> in_flight_;
    Identity identity_;
    bool output_only_ = false;
    uint64_t next_ticket_ = 1;
    Statistics statistics_;
    std::chrono::steady_clock::time_point began_;
};

}  // namespace ferrofluid_lab
