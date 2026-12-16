#pragma once
#include "network_binding_routes.h"
#include "protocomm.h"
/* The caller opens one locally confirmed bootstrap window and pins its session. */
esp_err_t nb_protocomm_register(protocomm_t *,nb_routes_t *);
esp_err_t nb_protocomm_unregister(protocomm_t *);
