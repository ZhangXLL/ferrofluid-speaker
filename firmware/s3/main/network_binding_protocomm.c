#include "network_binding_protocomm.h"
#include <stdlib.h>

static esp_err_t pairing(uint32_t session,const uint8_t *input,ssize_t length,
        uint8_t **output,ssize_t *output_length,void *context){
    if(length<2||length>NB_ROUTE_MAX_BYTES)return ESP_ERR_INVALID_ARG;
    char *body=malloc(NB_ROUTE_MAX_BYTES+1);if(!body)return ESP_ERR_NO_MEM;
    size_t written=0;
    /* IDF invokes a REQ_EP handler only after Security2 decrypt succeeds. */
    nb_routes_dispatch(context,NB_ROUTE_SECURITY2,session,input,(size_t)length,
        body,NB_ROUTE_MAX_BYTES+1,&written);
    if(!written){free(body);return ESP_FAIL;}
    *output=(uint8_t *)body;*output_length=(ssize_t)written;return ESP_OK;
}
esp_err_t nb_protocomm_register(protocomm_t *pc,nb_routes_t *routes){
    int version=0;uint8_t patch=0;
    if(!routes||protocomm_get_sec_version(pc,&version,&patch)!=ESP_OK||version!=2||patch!=1)
        return ESP_ERR_INVALID_STATE;
    return protocomm_add_endpoint(pc,"pairing",pairing,routes);
}
esp_err_t nb_protocomm_unregister(protocomm_t *pc){return protocomm_remove_endpoint(pc,"pairing");}
