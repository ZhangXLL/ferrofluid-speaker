#include "pcm_pipeline.h"

#include <algorithm>

namespace ferrofluid_lab {

Result PcmPipeline::Begin(Identity identity) {
    std::lock_guard<std::mutex> lock(mutex_);
    return BeginLocked(identity, false);
}

Result PcmPipeline::BeginOutput(Identity identity) {
    std::lock_guard<std::mutex> lock(mutex_);
    return BeginLocked(identity, true);
}

Result PcmPipeline::BeginLocked(Identity identity, bool output_only) {
    if (identity.turn == 0 || identity == identity_) {
        return Result::Invalid;
    }
    if (statistics_.state == State::Active || statistics_.state == State::Cancelling ||
        HasWorkLocked()) {
        return Result::Busy;
    }
    identity_ = identity;
    output_only_ = output_only;
    ClearQueuesLocked();
    statistics_ = Statistics{};
    statistics_.state = State::Active;
    began_ = std::chrono::steady_clock::now();
    return Result::Ok;
}

Result PcmPipeline::Capture(const Frame& frame) { return Submit(frame, true); }

Result PcmPipeline::Receive(const Frame& frame) { return Submit(frame, false); }

Result PcmPipeline::Submit(const Frame& frame, bool capture) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (frame.identity != identity_) {
        return Result::Stale;
    }
    if (statistics_.state != State::Active ||
        (capture ? output_only_ || statistics_.capture_ended : statistics_.reply_ended)) {
        return Result::Closed;
    }
    if (frame.samples == 0 || frame.samples > kSamplesPerFrame) {
        return Result::Invalid;
    }
    auto& count = capture ? statistics_.captured : statistics_.received;
    if (frame.sequence != count) {
        return Result::Invalid;
    }
    if (capture && !statistics_.capture_valid) {
        return Result::Incomplete;
    }
    const size_t index = capture ? 0 : 2;
    if (!queues_[index].push_back(frame)) {
        ++statistics_.full_count[index];
        // A missing microphone frame must not become a valid truncated utterance.
        if (capture) {
            statistics_.capture_valid = false;
        }
        return Result::Full;
    }
    ++count;
    statistics_.high_water[index] = std::max(statistics_.high_water[index], queues_[index].size());
    if (!capture) {
        MarkLocked(Marker::FirstReplyQueued);
    }
    return Result::Ok;
}

Result PcmPipeline::EndCapture(Identity identity) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (identity != identity_) {
        return Result::Stale;
    }
    if (statistics_.state != State::Active || output_only_ || statistics_.capture_ended) {
        return Result::Closed;
    }
    statistics_.capture_ended = true;
    MarkLocked(Marker::CaptureEnded);
    if (UploadDrainedLocked()) {
        MarkLocked(Marker::UploadDrained);
    }
    return statistics_.capture_valid ? Result::Ok : Result::Incomplete;
}

Result PcmPipeline::EndReply(Identity identity) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (identity != identity_) {
        return Result::Stale;
    }
    if (statistics_.state != State::Active || statistics_.reply_ended) {
        return Result::Closed;
    }
    statistics_.reply_ended = true;
    return Result::Ok;
}

std::optional<Work> PcmPipeline::Take(Stage stage) {
    std::lock_guard<std::mutex> lock(mutex_);
    const auto index = static_cast<size_t>(stage);
    if (index >= queues_.size() || statistics_.state != State::Active || in_flight_[index] ||
        queues_[index].empty()) {
        return std::nullopt;
    }
    Work work{stage, next_ticket_++, std::move(queues_[index].front())};
    queues_[index].pop_front();
    in_flight_[index] = work;
    if (stage == Stage::Output) {
        MarkLocked(Marker::FirstOutputDequeued);
    }
    return work;
}

Result PcmPipeline::Complete(const Work& work) {
    std::lock_guard<std::mutex> lock(mutex_);
    const auto index = static_cast<size_t>(work.stage);
    if (index >= in_flight_.size() || !in_flight_[index] ||
        in_flight_[index]->ticket != work.ticket || work.frame.identity != identity_) {
        ++statistics_.stale_completions;
        return Result::Stale;
    }
    if (statistics_.state != State::Active) {
        in_flight_[index].reset();
        ++statistics_.stale_completions;
        return Result::Closed;
    }
    if (work.stage == Stage::Encode || work.stage == Stage::Decode) {
        auto& target = queues_[index + 1];
        if (!target.push_back(in_flight_[index]->frame)) {
            ++statistics_.full_count[index + 1];
            return Result::Full;
        }
        statistics_.high_water[index + 1] =
            std::max(statistics_.high_water[index + 1], target.size());
    } else if (work.stage == Stage::Network) {
        ++statistics_.uploaded;
    } else {
        ++statistics_.output_submitted;
    }
    in_flight_[index].reset();
    if (UploadDrainedLocked()) {
        MarkLocked(Marker::UploadDrained);
    }
    return Result::Ok;
}

Result PcmPipeline::Cancel(Identity identity) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (identity != identity_) {
        return Result::Stale;
    }
    if (statistics_.state != State::Active) {
        return Result::Closed;
    }
    statistics_.state = State::Cancelling;
    ClearQueuesLocked();
    MarkLocked(Marker::CancelRequested);
    return Result::Ok;
}

Result PcmPipeline::ConfirmStopped(Identity identity) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (identity != identity_) {
        return Result::Stale;
    }
    if (statistics_.state != State::Cancelling || HasWorkLocked()) {
        return Result::Busy;
    }
    statistics_.state = State::Cancelled;
    MarkLocked(Marker::StopConfirmed);
    return Result::Ok;
}

Result PcmPipeline::ConfirmOutputDrained(Identity identity, uint32_t last_sequence) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (identity != identity_) {
        return Result::Stale;
    }
    if (statistics_.state != State::Active) {
        return Result::Closed;
    }
    if (!OutputReadyLocked() || !OutputDrainedLocked() ||
        last_sequence != statistics_.received - 1) {
        return Result::Incomplete;
    }
    statistics_.state = State::Played;
    statistics_.output_confirmed = statistics_.received;
    MarkLocked(Marker::OutputDrainConfirmed);
    return Result::Ok;
}

Result PcmPipeline::ConfirmSegmentDrained(Identity identity, uint32_t last_sequence) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (identity != identity_) {
        return Result::Stale;
    }
    if (statistics_.state != State::Active || statistics_.reply_ended ||
        last_sequence < statistics_.output_confirmed) {
        return Result::Closed;
    }
    if (!OutputReadyLocked() || queues_[2].size() || queues_[3].size() || in_flight_[2] ||
        in_flight_[3] || statistics_.received == 0 || last_sequence != statistics_.received - 1 ||
        statistics_.output_submitted != statistics_.received) {
        return Result::Incomplete;
    }
    // A nonfinal segment does not end this reply or confirm the whole group.
    statistics_.output_confirmed = statistics_.received;
    return Result::Ok;
}

Result PcmPipeline::Record(Identity identity, Marker marker) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (identity != identity_) {
        return Result::Stale;
    }
    if (statistics_.state != State::Active) {
        return Result::Closed;
    }
    // Hardware/cloud observations are supplied by future adapters, never inferred.
    if (marker != Marker::LastSpeech && marker != Marker::AsrFinal &&
        marker != Marker::ToolDispatched && marker != Marker::FirstAudible) {
        return Result::Invalid;
    }
    MarkLocked(marker);
    return Result::Ok;
}

bool PcmPipeline::UploadDrained() const {
    std::lock_guard<std::mutex> lock(mutex_);
    return statistics_.state == State::Active && UploadDrainedLocked();
}

bool PcmPipeline::UploadDrainedLocked() const {
    return statistics_.capture_valid && statistics_.captured > 0 && statistics_.capture_ended &&
           queues_[0].empty() && queues_[1].empty() && !in_flight_[0] && !in_flight_[1];
}

bool PcmPipeline::OutputReady() const {
    std::lock_guard<std::mutex> lock(mutex_);
    return statistics_.state == State::Active && OutputReadyLocked();
}

bool PcmPipeline::OutputReadyLocked() const { return output_only_ || UploadDrainedLocked(); }

bool PcmPipeline::OutputDrainedLocked() const {
    return statistics_.reply_ended && statistics_.received > 0 && queues_[2].empty() &&
           queues_[3].empty() && !in_flight_[2] && !in_flight_[3] &&
           statistics_.output_submitted == statistics_.received;
}

bool PcmPipeline::HasWorkLocked() const {
    return std::any_of(in_flight_.begin(), in_flight_.end(),
                       [](const auto& work) { return work.has_value(); });
}

void PcmPipeline::ClearQueuesLocked() {
    for (auto& queue : queues_) {
        queue.clear();
    }
}

void PcmPipeline::MarkLocked(Marker marker) {
    auto& time = statistics_.timings_ms[static_cast<size_t>(marker)];
    if (!time) {
        time = std::chrono::duration_cast<std::chrono::milliseconds>(
                   std::chrono::steady_clock::now() - began_)
                   .count();
    }
}

Statistics PcmPipeline::Snapshot() const {
    std::lock_guard<std::mutex> lock(mutex_);
    auto snapshot = statistics_;
    for (size_t i = 0; i < queues_.size(); ++i) {
        snapshot.queued[i] = queues_[i].size();
        snapshot.in_flight[i] = in_flight_[i].has_value();
    }
    return snapshot;
}

}  // namespace ferrofluid_lab
