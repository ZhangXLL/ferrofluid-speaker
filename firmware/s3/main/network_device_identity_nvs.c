#include "network_device_identity_nvs.h"
#include <string.h>
static nvi_result_t load(void *context,void *out,size_t capacity,size_t *actual){
    nvi_nvs_t *n=context;*actual=capacity;esp_err_t r=nvs_get_blob(n->handle,"identity",out,actual);
    if(r==ESP_ERR_NVS_NOT_FOUND)return NVI_NOT_FOUND;
    return r==ESP_OK?NVI_OK:NVI_UNKNOWN;
}
static nvi_result_t save(void *context,const void *data,size_t length){
    nvi_nvs_t *n=context;if(nvs_set_blob(n->handle,"identity",data,length)!=ESP_OK)return NVI_UNKNOWN;
    return nvs_commit(n->handle)==ESP_OK?NVI_OK:NVI_UNKNOWN;
}
nvi_result_t nvi_nvs_open(nvi_nvs_t *n,nvi_context_t *ctx,const char *device,const char *name,bool create){
    memset(n,0,sizeof(*n));if(nvs_open(NVI_NAMESPACE,NVS_READWRITE,&n->handle)!=ESP_OK)return NVI_UNKNOWN;
    n->opened=true;nvi_io_t io={load,save,n};return nvi_open(ctx,io,device,name,create);
}
void nvi_nvs_close(nvi_nvs_t *n){if(n->opened){nvs_close(n->handle);n->opened=false;}}
