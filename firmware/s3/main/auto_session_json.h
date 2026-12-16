#pragma once
#include "auto_session.h"

typedef struct {
    auto_session_t *session;
    const char *device_id,*host_id;
    bool (*binding_current)(void *);
    bool (*verify_wake)(void *,const as_wake_t *,int64_t,int64_t);
    void *context;
    char opening_request[65];
    int64_t media_expires_ms;
    void (*media_update)(int64_t);
    bool (*media_speak)(const char *,uint32_t *);
    bool (*media_answer_begin)(unsigned,unsigned,uint32_t *);
    bool (*media_answer_append)(unsigned,const char *);
    void (*media_cancel)(void);
    bool (*media_busy)(void);
    bool (*media_guard)(void);
    char *(*device_request)(const as_dialog_ids_t *,const char *,int64_t wall_ms);
} as_json_t;

/* Caller owns mTLS authentication and serializes the existing owner/media.
 * This codec neither creates a wake nor installs an HTTP listener. */
char *as_json_request(as_json_t *,const char *,bool authenticated,
    int64_t wall_ms,int64_t monotonic_ms,bool busy,bool playback_guard);
