#pragma once
#include "network_binding_store.h"
#define NB_ROUTE_MAX_BYTES 4096
typedef enum { NB_ROUTE_NONE, NB_ROUTE_SECURITY2, NB_ROUTE_MTLS } nb_route_auth_t;
typedef struct {
    nb_store_t *store;
    char device_key[65],host_id[33],host_key[65];
    char expected_device_nonce[33];
    uint32_t session_id;
    int64_t (*now_ms)(void *);
    bool (*local_confirmed)(void *);
    void *context;
    char current_nonces[8][33];
    int64_t nonce_expires_ms[8];
    char boot_id[33],admission_id[33];
    uint32_t admission_sequence;int64_t admission_expires_ms,admission_refresh_ms;
} nb_routes_t;
/* Authentication comes from the verified channel, never a JSON field. */
nb_result_t nb_routes_init(nb_routes_t *,nb_store_t *,const char *,const char *,const char *,uint32_t,
    int64_t (*)(void *),bool (*)(void *),void *);
nb_result_t nb_routes_dispatch(nb_routes_t *,nb_route_auth_t,uint32_t,const uint8_t *,size_t,char *,size_t,size_t *);
int nb_route_sha256(const unsigned char *,size_t,unsigned char[32]);
