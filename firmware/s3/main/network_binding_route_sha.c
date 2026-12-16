#include "network_binding_routes.h"
#include "psa/crypto.h"
int nb_route_sha256(const unsigned char *raw,size_t size,unsigned char digest[32]){
    size_t length=0;
    return psa_hash_compute(PSA_ALG_SHA_256,raw,size,digest,32,&length)==PSA_SUCCESS&&length==32?0:-1;
}
