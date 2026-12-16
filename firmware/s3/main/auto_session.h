#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "playback_group.h"

#define AS_ACTION_MS 180000
#define AS_MEDIA_MS 240000
#define AS_TURNS 5
#define AS_OPERATIONS 32
typedef enum { AS_NONE, AS_LOCAL, AS_CLOUD } as_owner_t;
typedef enum { AS_CLOSED, AS_OPEN, AS_CAPTURED, AS_LISTENING, AS_UNKNOWN,
               AS_RELEASED, AS_EXPIRED, AS_REJECTED } as_state_t;
typedef enum { AS_PORT_OK, AS_PORT_REJECTED, AS_PORT_UNKNOWN } as_port_result_t;
typedef enum { AS_OP_OPEN, AS_OP_CAPTURE, AS_OP_LISTEN, AS_OP_RELEASE } as_op_t;

/* Constructed once by the authenticated network codec. No credentials live here. */
typedef struct {
    char boot_id[33], wake_id[33], host_id[33], endpoint_key[65];
    uint32_t owner_epoch, sequence;
} as_wake_t;
typedef struct {
    as_wake_t wake;
    char request_id[65], session_id[33], capture_id[33];
    uint32_t turn;
} as_request_t;
typedef struct { char session_id[33], capture_id[33]; } as_dialog_ids_t;
typedef struct { bool released, capture_consumed; } as_dialog_status_t;
typedef struct {
    /* Network provider atomically validates binding and durably consumes wake. */
    as_port_result_t (*claim_wake)(void *, const as_wake_t *);
    as_port_result_t (*open)(void *, const as_wake_t *, int64_t, as_dialog_ids_t *);
    as_port_result_t (*status)(void *, const as_dialog_ids_t *, as_dialog_status_t *);
    as_port_result_t (*capture_once)(void *, const as_dialog_ids_t *);
    as_port_result_t (*listen)(void *, const as_dialog_ids_t *, char next_capture[33]);
    as_port_result_t (*release)(void *, const as_dialog_ids_t *);
    void *context;
} as_ports_t;
typedef struct {
    char request_id[65], capture_id[33];
    as_op_t op;
    as_state_t result;
    uint32_t turn;
} as_operation_t;
typedef struct {
    bool enabled, capture_used, listen_attempted, release_attempted;
    char boot_id[33];
    as_owner_t owner;
    as_state_t state;
    as_wake_t wake;
    as_dialog_ids_t dialog;
    int64_t expires_ms;
    unsigned used, turn;
    as_operation_t operations[AS_OPERATIONS];
    as_ports_t ports;
    playback_group_t *media;
} auto_session_t;

/* Caller serializes this core with existing dialog/media owner state. */
void as_init(auto_session_t *, const char boot_id[33], bool enabled,
             const as_ports_t *, playback_group_t *);
/* Internal port: caller already authenticated and durably claimed local wake. */
bool as_local_acquire(auto_session_t *, int64_t now, bool busy, bool guard);
void as_local_release(auto_session_t *);
as_state_t as_open(auto_session_t *, const as_request_t *, unsigned remaining_ms, int64_t now);
as_state_t as_status(auto_session_t *, const as_request_t *, int64_t now);
as_state_t as_capture(auto_session_t *, const as_request_t *, int64_t now);
as_state_t as_listen(auto_session_t *, const as_request_t *, int64_t now, bool busy, bool guard);
as_state_t as_release(auto_session_t *, const as_request_t *, int64_t now);
/* Same I3 group object; media cannot extend the action/listen deadline. */
bool as_media_begin(auto_session_t *, const as_request_t *, const char *group,
                    const char *run, unsigned count, unsigned duration_ms, int64_t now,
                    bool busy, bool guard);
void as_tick(auto_session_t *, int64_t now);
const char *as_state_name(as_state_t);
