#ifndef NETWORK_DEVICE_IDENTITY_H
#define NETWORK_DEVICE_IDENTITY_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "mbedtls/pk.h"
#define NVI_NAMESPACE "ff_ident_v1"
#define NVI_BLOB_LIMIT 4096
#define NVI_CERT_LIMIT 1200
#define NVI_PEM_LIMIT 1800
typedef enum {NVI_OK=0,NVI_NOT_FOUND=1,NVI_INVALID=2,NVI_UNKNOWN=3,NVI_TIME_REQUIRED=4,NVI_NOT_ENROLLED=5} nvi_result_t;
typedef struct {
    nvi_result_t (*load)(void *,void *,size_t,size_t *);
    nvi_result_t (*save)(void *,const void *,size_t);
    void *context;
} nvi_io_t;
typedef struct {
    nvi_io_t io;
    mbedtls_pk_context key;
    unsigned char key_der[256],certificate_der[NVI_CERT_LIMIT],authority_der[NVI_CERT_LIMIT];
    size_t key_length,certificate_length,authority_length;
    char device_id[13],tls_name[254],spki_sha256[65];
    char certificate_pem[NVI_PEM_LIMIT],key_pem[512],authority_pem[NVI_PEM_LIMIT];
    bool blocked,enrolled,active;
} nvi_context_t;
nvi_result_t nvi_open(nvi_context_t *,nvi_io_t,const char *device_id,const char *tls_name,bool allow_create);
nvi_result_t nvi_csr(nvi_context_t *,unsigned char *,size_t,size_t *);
nvi_result_t nvi_install(nvi_context_t *,const unsigned char *,size_t,const unsigned char *,size_t,const char *expected_ca_sha256,int64_t trusted_unix_seconds);
nvi_result_t nvi_activate(nvi_context_t *,int64_t trusted_unix_seconds);
nvi_result_t nvi_tls_material(nvi_context_t *,const char **certificate_pem,const char **key_pem,const char **ca_pem);
/* Bootstrap proof uses the enrolled key before wall time is authenticated. */
nvi_result_t nvi_sign_bootstrap(nvi_context_t *,const unsigned char *,size_t,unsigned char *,size_t,size_t *);
nvi_result_t nvi_verify_bound_host(nvi_context_t *,const char *,const char *,const unsigned char *,size_t,
    const unsigned char *,size_t,const unsigned char *,size_t,int64_t);
void nvi_close(nvi_context_t *);
#endif
