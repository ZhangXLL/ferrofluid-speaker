#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define NB_WINDOW_MS 120000
#define NB_COOLDOWN_MS 60000
#define NB_FAILURES 5
#define NB_NAMESPACE "ff_pair_v1"
typedef enum { NB_OK, NB_REJECTED, NB_UNKNOWN, NB_NOT_FOUND } nb_result_t;
typedef enum { NB_EMPTY, NB_WINDOW, NB_PENDING, NB_COMMITTED, NB_BOUND,
               NB_INTERRUPTED, NB_FAILED, NB_REVOKED, NB_CANCELLED } nb_state_t;
typedef struct {
    char pairing_id[33], device_id[13], host_id[33], broker_id[33];
    char device_key[65], host_key[65], broker_key[65], digest[65];
    char device_nonce[33], host_nonce[33], tls_name[254];
    uint32_t binding_epoch;
    int64_t issued_ms, expires_ms;
} nb_transcript_t;
typedef enum { NB_ROLE_HOST=1,NB_ROLE_DEVICE=2 } nb_role_t;
typedef struct { char pairing_id[33],digest[65];uint32_t binding_epoch;nb_role_t role; } nb_receipt_t;
typedef struct {
    uint32_t version,size,checksum,epoch,tombstone;
    int64_t cooldown_ms,issued_ms,expires_ms;
    char device_id[13],pairing_id[33];
    uint8_t state,failures,local_confirmed,peer_confirmed,has_active;
    nb_transcript_t active,pending;
} nb_record_t;
typedef struct {
    nb_result_t (*load)(void *,void *,size_t);
    nb_result_t (*save)(void *,const void *,size_t);
    void *context;
} nb_io_t;
typedef struct { nb_record_t record;nb_io_t io;bool blocked; } nb_store_t;

/* configure_connect only. Codec verifies canonical digest and authentication. */
/* Caller serializes operations; no credentials or business permission here. */
nb_result_t nb_open(nb_store_t *,const char device_id[13],nb_io_t);
nb_result_t nb_window(nb_store_t *,const char pairing_id[33],int64_t issued,int64_t expires,bool local,int64_t now);
nb_result_t nb_prepare(nb_store_t *,const nb_transcript_t *,bool authenticated,int64_t now);
nb_result_t nb_confirm_local(nb_store_t *,const char pairing_id[33],const char digest[65],bool local,int64_t now,nb_receipt_t *);
nb_result_t nb_confirm_peer(nb_store_t *,const nb_receipt_t *,bool authenticated,int64_t now);
nb_result_t nb_revoke(nb_store_t *,bool local);
nb_result_t nb_cancel(nb_store_t *,bool local);
bool nb_current(const nb_store_t *,const nb_transcript_t *);
nb_state_t nb_status(const nb_store_t *);
