#pragma once
#include <stdbool.h>
#include <stdint.h>

typedef struct {
    uint32_t id;
    int64_t deadline_ms, next_send_ms, tail_until_ms;
    unsigned attempts;
    uint8_t phase, event, status;
    bool accepted;
} prompt_session_t;

static inline void prompt_session_begin(prompt_session_t *s, uint32_t id, int64_t now)
{
    *s = (prompt_session_t){.id = id, .deadline_ms = now + 5000,
        .next_send_ms = now, .phase = 1};
}

static inline void prompt_session_event(prompt_session_t *s, uint32_t id,
                                         uint8_t event, uint8_t status, int64_t now)
{
    if (s->phase != 1 || s->id != id || event < 1 || event > 4) return;
    if (event < s->event) return;
    s->event = event; s->status = status;
    if (event <= 2 && status == 0) s->accepted = true;
    else if (event >= 3) { s->phase = 2; s->tail_until_ms = now + 400; }
}

static inline bool prompt_session_send_due(prompt_session_t *s, int64_t now)
{
    if (s->phase == 1 && now >= s->deadline_ms) {
        s->phase = 2; s->status = 4; s->tail_until_ms = now + 400;
    }
    if (s->phase != 1 || now < s->next_send_ms || (!s->accepted && s->attempts >= 3)) return false;
    ++s->attempts;
    s->next_send_ms = now + (s->accepted ? 500 : 250);
    return true;
}

static inline bool prompt_session_finished(prompt_session_t *s, int64_t now)
{
    if (s->phase == 1 && now >= s->deadline_ms) {
        s->phase = 2; s->status = 4; s->tail_until_ms = now + 400;
    }
    if (s->phase == 2 && now >= s->tail_until_ms) { s->phase = 3; return true; }
    return false;
}

/* Correlated physical playback terminal, before the existing tail settles.
 * This does not consume completion or relax the finished()/tail contract. */
static inline bool prompt_session_played(const prompt_session_t *s)
{
    return (s->phase == 2 || s->phase == 3) && s->event == 3 && s->status == 0;
}
