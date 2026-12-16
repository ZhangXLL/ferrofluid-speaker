#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Media only. No dispatcher, capture, network, allocation or credential API.
 * Caller serializes state and performs all TTS/network work outside its lock. */
#define PG_SEGMENTS 16
#define PG_TEXT_BYTES 192
#define PG_WALL_MS 600000
#define PG_SEGMENT_MS 60000
typedef enum { PG_EMPTY, PG_READY, PG_PLAYING, PG_PLAYED, PG_COMPLETED,
               PG_STOPPING, PG_CANCELLED, PG_UNKNOWN, PG_ERROR } pg_state_t;
typedef struct {
    char id[65], text[PG_TEXT_BYTES+1];
    uint32_t tts_session, pcm_bytes;
    pg_state_t state;
} pg_segment_t;
typedef struct {
    char group[33], run[97], capture[33];
    unsigned count, used, played;
    int64_t deadline, segment_deadline;
    unsigned duration_ms;
    bool used_capture,continuous;
    uint32_t answer_session,answer_pcm;
    pg_state_t state;
    pg_segment_t segments[PG_SEGMENTS];
} playback_group_t;

void pg_init(playback_group_t *g);
bool pg_live(const playback_group_t *g, int64_t now);
bool pg_begin(playback_group_t *g,const char *id,const char *run,const char *capture,
              unsigned count,unsigned duration_ms,int64_t now);
/* returns 1=new dispatch permit, 0=identical duplicate, -1=deny */
int pg_segment(playback_group_t *g,const char *id,unsigned index,const char *text,
               int64_t now,bool busy,bool guard);
void pg_submitted(playback_group_t *g,uint32_t session,bool accepted);
void pg_update(playback_group_t *g,int64_t now,uint32_t session,bool complete,
               bool success,bool cancelled,bool busy,bool guard,uint32_t pcm_bytes);
bool pg_finish(playback_group_t *g,int64_t now,bool busy,bool guard);
void pg_stop(playback_group_t *g);
const char *pg_status(pg_state_t s);

int pg_answer_segment(playback_group_t *,const char *,unsigned,const char *,int64_t);
