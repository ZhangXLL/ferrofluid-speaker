#ifndef NETWORK_DEVICE_IDENTITY_NVS_H
#define NETWORK_DEVICE_IDENTITY_NVS_H
#include "network_device_identity.h"
#include "nvs.h"
typedef struct {nvs_handle_t handle;bool opened;} nvi_nvs_t;
nvi_result_t nvi_nvs_open(nvi_nvs_t *,nvi_context_t *,const char *device_id,const char *tls_name,bool allow_create);
void nvi_nvs_close(nvi_nvs_t *);
#endif
