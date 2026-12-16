#pragma once
#include "network_binding_store.h"
/* Called only after the original bound-host mTLS peer has been authenticated. */
char *nbm_request(const char *,nb_store_t *,const char *boot_id,int64_t trusted_ms);
void nbm_stop(void);
/* Sends at most one non-retained event on the existing exact state ACL. */
bool nbm_publish_wake(const char *);
