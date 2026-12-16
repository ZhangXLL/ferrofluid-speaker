#include "network_binding_nvs.h"
#include <string.h>

static nb_result_t load(void *context,void *out,size_t size) {
    nb_nvs_t *n=context;size_t actual=size;
    esp_err_t result=nvs_get_blob(n->handle,"binding",out,&actual);
    if(result==ESP_ERR_NVS_NOT_FOUND)return NB_NOT_FOUND;
    return result==ESP_OK&&actual==size?NB_OK:NB_UNKNOWN;
}
static nb_result_t save(void *context,const void *value,size_t size) {
    nb_nvs_t *n=context;
    if(nvs_set_blob(n->handle,"binding",value,size)!=ESP_OK)return NB_UNKNOWN;
    return nvs_commit(n->handle)==ESP_OK?NB_OK:NB_UNKNOWN;
}
nb_result_t nb_nvs_open(nb_nvs_t *n,nb_store_t *store,const char device[13]) {
    memset(n,0,sizeof(*n));memset(store,0,sizeof(*store));store->blocked=true;
    if(nvs_open(NB_NAMESPACE,NVS_READWRITE,&n->handle)!=ESP_OK)return NB_UNKNOWN;
    n->opened=true;nb_io_t io={load,save,n};return nb_open(store,device,io);
}
void nb_nvs_close(nb_nvs_t *n){if(n->opened){nvs_close(n->handle);n->opened=false;}}
