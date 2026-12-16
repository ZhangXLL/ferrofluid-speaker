#pragma once
#include "network_wake.h"
#include "auto_session_json.h"
#include "network_capture_ports.h"

typedef struct {
    auto_session_t session;
    as_json_t codec;
    nb_routes_t *routes;
    nw_state_t *wake;
    bool claimed;
} na_state_t;

void na_init(na_state_t *,nb_routes_t *,nw_state_t *,const as_ports_t *,playback_group_t *);
char *na_request(na_state_t *,const char *,int64_t wall_ms,int64_t monotonic_ms,bool busy,bool guard);
bool na_wake_current(na_state_t *,const as_wake_t *,int64_t,int64_t);
char *na_capture_info(na_state_t *,const char *,int64_t);
