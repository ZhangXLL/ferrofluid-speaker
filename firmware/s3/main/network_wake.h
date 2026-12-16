#pragma once
#include "network_binding_routes.h"
#include "network_device_identity.h"

typedef struct {
    bool used,armed,submitted,published,capture;
    char admission_id[33],endpoint_key[65],digest[65];
    uint32_t epoch,sequence;
    char wake_id[33];
    int64_t detected_ms,armed_ms;
} nw_state_t;

/* The runtime serializes controls and signing with its existing binding lock. */
char *nw_request(nw_state_t *,const char *,nb_routes_t *,int64_t);
char *nw_event(nw_state_t *,nb_routes_t *,nvi_context_t *,int64_t detected_ms,int64_t now_ms);
