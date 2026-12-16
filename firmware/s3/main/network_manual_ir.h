#pragma once
#include "network_binding_routes.h"
char *nmi_request(const char *,nb_routes_t *,bool idle,int64_t monotonic_ms);
bool nmi_busy(int64_t monotonic_ms);
