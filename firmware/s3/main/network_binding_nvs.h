#pragma once
#include "network_binding_store.h"
#include "nvs.h"
typedef struct { nvs_handle_t handle;bool opened; } nb_nvs_t;
/* Existing application initializes NVS; this adapter never erases a partition. */
nb_result_t nb_nvs_open(nb_nvs_t *,nb_store_t *,const char device_id[13]);
void nb_nvs_close(nb_nvs_t *);
