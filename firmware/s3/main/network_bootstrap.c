#include "network_pairing_runtime.h"
#include "esp_http_server.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "mdns.h"
#include "cJSON.h"
#include <stdlib.h>
#include <string.h>

static httpd_handle_t bootstrap;
static esp_err_t request(httpd_req_t *r){
    if(r->content_len<2||r->content_len>4096)
        return httpd_resp_send_err(r,HTTPD_400_BAD_REQUEST,"bootstrap length");
    char *raw=heap_caps_malloc(r->content_len+1,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!raw)return ESP_ERR_NO_MEM;
    size_t at=0;int64_t deadline=esp_timer_get_time()+2000000;
    while(at<r->content_len){
        int n=httpd_req_recv(r,raw+at,r->content_len-at);
        if(n<=0||esp_timer_get_time()>=deadline){free(raw);return ESP_FAIL;}
        at+=(size_t)n;
    }
    raw[at]=0;
    if(strlen(raw)!=at){free(raw);return httpd_resp_send_err(r,HTTPD_400_BAD_REQUEST,"bootstrap frame");}
    char *reply=npr_network_request(raw);free(raw);
    if(!reply)return ESP_ERR_NO_MEM;
    httpd_resp_set_type(r,"application/json");httpd_resp_set_hdr(r,"Cache-Control","no-store");
    esp_err_t result=httpd_resp_send(r,reply,HTTPD_RESP_USE_STRLEN);cJSON_free(reply);return result;
}
esp_err_t npr_network_start(void){
    if(bootstrap)return ESP_OK;
    char *raw=npr_network_request("{\"op\":\"bootstrap\"}");
    if(!raw)return ESP_ERR_NO_MEM;
    cJSON *info=cJSON_Parse(raw);cJSON_free(raw);
    if(!info||!cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(info,"ok"))){cJSON_Delete(info);return ESP_ERR_INVALID_STATE;}
    const char *name=cJSON_GetObjectItemCaseSensitive(info,"tls_name")->valuestring;
    const char *key=cJSON_GetObjectItemCaseSensitive(info,"device_spki")->valuestring;
    const char *device=cJSON_GetObjectItemCaseSensitive(info,"device_id")->valuestring;
    char hostname[64];size_t length=strlen(name)-6;memcpy(hostname,name,length);hostname[length]=0;
    esp_err_t result=mdns_init();
    if(result==ESP_OK)result=mdns_hostname_set(hostname);
    mdns_txt_item_t txt[]={{"proto","1"},{"device_id",device},{"key",key},{"caps","1"}};
    if(result==ESP_OK)result=mdns_service_add(hostname,"_ff-spk","_tcp",8443,txt,4);
    cJSON_Delete(info);
    if(result!=ESP_OK){mdns_free();return result;}
    httpd_config_t config=HTTPD_DEFAULT_CONFIG();config.server_port=8444;config.ctrl_port=32770;
    config.max_open_sockets=1;config.max_uri_handlers=1;config.stack_size=12288;
    config.task_caps=MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT;
    config.recv_wait_timeout=2;config.send_wait_timeout=2;
    result=httpd_start(&bootstrap,&config);
    if(result==ESP_OK){
        httpd_uri_t uri={.uri="/api/network/bootstrap",.method=HTTP_POST,.handler=request};
        result=httpd_register_uri_handler(bootstrap,&uri);
    }
    if(result!=ESP_OK){if(bootstrap)httpd_stop(bootstrap);bootstrap=NULL;mdns_free();}
    return result;
}
