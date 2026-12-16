#include "network_broker_device.h"
#include "network_binding_routes.h"
#include "cJSON.h"
#include "nvs.h"
#include "esp_heap_caps.h"
#include "mbedtls/x509_crt.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <stdatomic.h>
#include "esp_timer.h"
#if defined(ESP_PLATFORM) && !defined(_WIN32)
#define NBM_DEVICE 1
#endif
#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#if CONFIG_FERROFLUID_WIFI_ENABLED && CONFIG_FERROFLUID_PROVISIONING_ENABLED
#include "wifi_provision.h"
#define NBM_WIFI_STORAGE 1
#endif
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/idf_additions.h"
#endif
#ifdef NBM_DEVICE
#include "mqtt_client.h"
#include "esp_transport.h"
#include "esp_tls.h"
#include "mbedtls/ssl.h"
#include "lwip/inet.h"
#include "mqtt_manager.h"
#include "network_legacy_mqtt.h"
#include "dialog_session.h"
#include "tts_manager.h"
#endif

#define NBM_NAMESPACE "ff_broker_v1"
typedef struct {
    uint32_t version,epoch;
    char device[13],host[33],broker[33],digest[65],pin[65];
    char name[254],ip[16],username[96],password[129],ca[2048];
    uint16_t port;
} broker_record_t;
static broker_record_t *record;
static bool connect_used;
static uint32_t endpoint_revision;
static char endpoint_session[33];
static atomic_bool connected;
static nb_store_t *binding;
static int64_t trusted_anchor_ms,monotonic_anchor_us;
#ifdef NBM_DEVICE
static esp_mqtt_client_handle_t client;
static esp_transport_handle_t initializing_transport;
typedef struct {esp_tls_t *tls;int fd;} broker_transport_t;
static bool broker_peer(esp_tls_t *);
static esp_transport_handle_t transport_create(void);
static void mqtt_event(void *,esp_event_base_t,int32_t,void *);
#endif
static const char *field(const cJSON *r,const char *name){
    const cJSON *v=cJSON_GetObjectItemCaseSensitive(r,name);return cJSON_IsString(v)?v->valuestring:NULL;
}
static bool number(const cJSON *r,const char *key,int64_t low,int64_t high,int64_t *out){
    const cJSON *v=cJSON_GetObjectItemCaseSensitive(r,key);
    if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||floor(v->valuedouble)!=v->valuedouble||
            v->valuedouble<low||v->valuedouble>high)return false;
    *out=(int64_t)v->valuedouble;return true;
}
static bool string_copy(const cJSON *r,const char *name,char *out,size_t size){
    const char *v=field(r,name);if(!v||!strlen(v)||strlen(v)>=size)return false;
    memcpy(out,v,strlen(v)+1);return true;
}
static bool exact_keys(const cJSON *r,const char *keys){
    size_t count=0,expected=1;for(const char *p=keys;*p;p++)if(*p==' ')expected++;
    for(const cJSON *a=r->child;a;a=a->next){
        if(!a->string)return false;
        bool found=false;size_t n=strlen(a->string);count++;
        for(const char *p=keys;*p;){const char *e=strchr(p,' ');size_t z=e?(size_t)(e-p):strlen(p);
            if(n==z&&!memcmp(p,a->string,n))found=true;
            p=e?e+1:p+z;}
        if(!found)return false;
        for(const cJSON *b=a->next;b;b=b->next)if(!strcmp(a->string,b->string))return false;
    }return count==expected;
}
static bool safe_token(const char *s){
    for(;*s;s++)if(!((*s>='a'&&*s<='z')||(*s>='A'&&*s<='Z')||(*s>='0'&&*s<='9')||*s=='-'||*s=='_'))return false;
    return true;
}
static bool valid_material(const broker_record_t *v,const nb_transcript_t *t){
    char username[96];snprintf(username,sizeof(username),"device-%s-e%u",t->device_id,(unsigned)t->binding_epoch);
    if(v->version!=1||v->epoch!=t->binding_epoch||strcmp(v->device,t->device_id)||strcmp(v->host,t->host_id)||
       strcmp(v->broker,t->broker_id)||strcmp(v->digest,t->digest)||strcmp(v->pin,t->broker_key)||
       strcmp(v->username,username)||strlen(v->password)<32||!safe_token(v->password)||!v->port)return false;
    for(const char *p=v->name;*p;p++)if(!((*p>='a'&&*p<='z')||(*p>='0'&&*p<='9')||*p=='.'||*p=='-'))return false;
    unsigned a,b,c,d;char tail;
    if(sscanf(v->ip,"%u.%u.%u.%u%c",&a,&b,&c,&d,&tail)!=4||a==0||a>=224||b>255||c>255||d>255)return false;
    mbedtls_x509_crt ca;mbedtls_x509_crt_init(&ca);
    bool ok=mbedtls_x509_crt_parse(&ca,(const unsigned char *)v->ca,strlen(v->ca)+1)==0&&mbedtls_x509_crt_get_ca_istrue(&ca)&&ca.next==NULL;
    mbedtls_x509_crt_free(&ca);return ok;
}
typedef struct {broker_record_t *value;bool write;esp_err_t result;
#if defined(ESP_PLATFORM) && !defined(NBM_WIFI_STORAGE)
    SemaphoreHandle_t done;
#endif
} storage_job_t;
static void storage(void *context){
    storage_job_t *job=context;nvs_handle_t n;
    job->result=nvs_open(NBM_NAMESPACE,job->write?NVS_READWRITE:NVS_READONLY,&n);
    if(job->result==ESP_OK){
        if(job->write){job->result=nvs_set_blob(n,"account",job->value,sizeof(*job->value));
            if(job->result==ESP_OK)job->result=nvs_commit(n);}
        else{size_t size=sizeof(*job->value);job->result=nvs_get_blob(n,"account",job->value,&size);
            if(job->result==ESP_OK&&size!=sizeof(*job->value))job->result=ESP_FAIL;}
        nvs_close(n);
    }
}
#if defined(ESP_PLATFORM) && !defined(NBM_WIFI_STORAGE)
static void storage_task(void *context){
    storage_job_t *job=context;
    storage(job);
    xSemaphoreGive(job->done);vTaskDeleteWithCaps(NULL);
}
#endif
static esp_err_t stored(broker_record_t *value,bool write){
    storage_job_t job={.value=value,.write=write,.result=ESP_FAIL};
#if defined(NBM_WIFI_STORAGE)
    esp_err_t err=wifi_provision_run_storage_job(storage,&job);
    if(err!=ESP_OK)return err;
#elif defined(ESP_PLATFORM)
    job.done=xSemaphoreCreateBinary();if(!job.done)return ESP_FAIL;
    if(xTaskCreateWithCaps(storage_task,"ff_broker_save",4096,&job,5,NULL,MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT)!=pdPASS){
        vSemaphoreDelete(job.done);return ESP_FAIL;}
    xSemaphoreTake(job.done,portMAX_DELAY);vSemaphoreDelete(job.done);
#else
    storage(&job);
#endif
    return job.result;
}
static const char *install(const cJSON *r,const nb_transcript_t *t){
    if(record)return "NET_BROKER_ALREADY_CONFIGURED";
    broker_record_t *v=heap_caps_calloc(1,sizeof(*v),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!v)return "NET_BROKER_ALLOCATION_FAILED";
    v->version=1;v->epoch=t->binding_epoch;
    memcpy(v->device,t->device_id,13);memcpy(v->host,t->host_id,33);memcpy(v->broker,t->broker_id,33);
    memcpy(v->digest,t->digest,65);memcpy(v->pin,t->broker_key,65);int64_t port;
    const char *error="NET_BROKER_MATERIAL_INVALID";
    if(!number(r,"port",1,65535,&port)||!string_copy(r,"tls_name",v->name,sizeof(v->name))||
       !string_copy(r,"dial_ip",v->ip,sizeof(v->ip))||!string_copy(r,"username",v->username,sizeof(v->username))||
       !string_copy(r,"password",v->password,sizeof(v->password))||!string_copy(r,"ca_pem",v->ca,sizeof(v->ca)))goto done;
    v->port=(uint16_t)port;if(!valid_material(v,t))goto done;
    if(stored(v,true)!=ESP_OK){error="NET_BROKER_STORE_UNKNOWN";goto done;}
    record=v;return NULL;
done:memset(v,0,sizeof(*v));free(v);return error;
}
static const char *connect_once(void){
    if(!record)return "NET_BROKER_NOT_CONFIGURED";
    if(connect_used)return "NET_BROKER_CONNECT_ALREADY_USED";
    connect_used=true;
#ifdef NBM_DEVICE
    esp_transport_handle_t transport=transport_create();if(!transport)return "NET_BROKER_ALLOCATION_FAILED";
    esp_mqtt_client_config_t config={
        .broker.address.hostname=record->ip,.broker.address.port=record->port,.broker.address.transport=MQTT_TRANSPORT_OVER_TCP,
        .credentials.username=record->username,.credentials.authentication.password=record->password,
        .session.protocol_ver=MQTT_PROTOCOL_V_3_1_1,.session.keepalive=15,
        .network.transport=transport,.network.disable_auto_reconnect=true,.network.timeout_ms=5000,
        .task.stack_size=6144,.buffer.size=2048,.buffer.out_size=2048,.outbox.limit=4096};
#if CONFIG_SPIRAM && CONFIG_FREERTOS_TASK_CREATE_ALLOW_EXT_MEM
    config.task.stack_caps=MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT;
#endif
    /* The SDK may destroy the supplied transport before returning init failure. */
    initializing_transport=transport;
    client=esp_mqtt_client_init(&config);
    if(!client){if(initializing_transport)esp_transport_destroy(initializing_transport);
        return "NET_BROKER_ALLOCATION_FAILED";}
    initializing_transport=NULL;
    if(esp_mqtt_client_register_event(client,MQTT_EVENT_ANY,mqtt_event,NULL)!=ESP_OK||esp_mqtt_client_start(client)!=ESP_OK){
        esp_mqtt_client_destroy(client);client=NULL;return "NET_BROKER_START_FAILED";}
    return NULL;
#else
    return "NET_BROKER_DEVICE_TRANSPORT_REQUIRED";
#endif
}
static const char *update_endpoint(const cJSON *r,const nb_transcript_t *t){
    if(!record)return "NET_BROKER_NOT_CONFIGURED";
    int64_t revision,port;char ip[16]={0},session[33]={0};
    if(!number(r,"expected_revision",0,UINT32_MAX-1,&revision)||revision!=endpoint_revision)
        return "NET_BROKER_ENDPOINT_CONFLICT";
    if(!number(r,"port",1,65535,&port)||!string_copy(r,"dial_ip",ip,sizeof(ip))||
       !string_copy(r,"endpoint_session",session,sizeof(session))||strlen(session)!=32||strspn(session,"0123456789abcdef")!=32)
        return "NET_BROKER_MATERIAL_INVALID";
    unsigned a,b,c,d;char tail;
    if(sscanf(ip,"%u.%u.%u.%u%c",&a,&b,&c,&d,&tail)!=4||b>255||c>255||d>255||
       !(a==10||(a==172&&b>=16&&b<=31)||(a==192&&b==168)||a==127))return "NET_BROKER_MATERIAL_INVALID";
    if(!strcmp(session,endpoint_session))return strcmp(ip,record->ip)||port!=record->port?
        "NET_BROKER_ENDPOINT_CONFLICT":NULL;
#ifdef NBM_DEVICE
    if(dialog_session_owns_voice()||tts_manager_playback_guard())return "NET_BROKER_ENDPOINT_BUSY";
#endif
    broker_record_t *next=heap_caps_calloc(1,sizeof(*next),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!next)return "NET_BROKER_ALLOCATION_FAILED";
    *next=*record;memcpy(next->ip,ip,sizeof(ip));next->port=(uint16_t)port;
    const char *error="NET_BROKER_MATERIAL_INVALID";
    if(!valid_material(next,t))goto done;
    nbm_stop();connect_used=true;
    if(strcmp(next->ip,record->ip)||next->port!=record->port){
        if(stored(next,true)!=ESP_OK){error="NET_BROKER_STORE_UNKNOWN";goto done;}
        memcpy(record->ip,next->ip,sizeof(record->ip));record->port=next->port;
    }
    memcpy(endpoint_session,session,sizeof(endpoint_session));++endpoint_revision;
    connect_used=false;error=NULL;
done:memset(next,0,sizeof(*next));free(next);return error;
}
static const char *legacy_endpoint(const cJSON *r){
    int64_t revision,port;
    if(!record||!number(r,"expected_revision",1,UINT32_MAX,&revision)||revision!=endpoint_revision||
       !field(r,"endpoint_session")||strcmp(field(r,"endpoint_session"),endpoint_session)||
       !field(r,"dial_ip")||strcmp(field(r,"dial_ip"),record->ip)||
       !number(r,"port",1884,1884,&port))return "NET_BROKER_ENDPOINT_CONFLICT";
#ifdef NBM_DEVICE
    if(dialog_session_owns_voice()||tts_manager_playback_guard())return "NET_BROKER_ENDPOINT_BUSY";
    return network_legacy_mqtt_readdress(record->ip)==ESP_OK?NULL:"NET_LEGACY_MQTT_READDRESS_FAILED";
#else
    return "NET_BROKER_DEVICE_TRANSPORT_REQUIRED";
#endif
}
char *nbm_request(const char *raw,nb_store_t *store,const char *boot,int64_t now){
    cJSON *out=cJSON_CreateObject(),*r=NULL;const char *error="NET_BROKER_REQUEST_INVALID";
    if(!raw||strlen(raw)>8192)goto done;
    r=cJSON_ParseWithLengthOpts(raw,strlen(raw)+1,NULL,1);if(!cJSON_IsObject(r))goto done;
    const char *op=field(r,"op");bool installing=op&&!strcmp(op,"install");
    bool endpoint=op&&(!strcmp(op,"endpoint")||!strcmp(op,"legacy_endpoint"));
    if(!op||(!installing&&!endpoint&&strcmp(op,"status")&&strcmp(op,"connect")&&strcmp(op,"stop")))goto done;
    if(!exact_keys(r,installing?"schema op host_id device_id broker_id binding_epoch transcript_sha256 boot_id issued_ms expires_ms tls_name dial_ip port username password ca_pem":
        endpoint?"schema op host_id device_id broker_id binding_epoch transcript_sha256 boot_id issued_ms expires_ms dial_ip port endpoint_session expected_revision":
        "schema op host_id device_id broker_id binding_epoch transcript_sha256 boot_id issued_ms expires_ms"))goto done;
    int64_t schema,epoch,issued,expires;const nb_transcript_t *t=&store->record.active;
    if(!number(r,"schema",1,1,&schema)||!number(r,"binding_epoch",1,UINT32_MAX,&epoch)||
       !number(r,"issued_ms",1704067200000LL,4102444800000LL,&issued)||!number(r,"expires_ms",issued+1,issued+10000,&expires))goto done;
    error="NET_BROKER_BINDING_NOT_CURRENT";
    if(!nb_current(store,t)||epoch!=t->binding_epoch||now<issued||now>=expires||
       !field(r,"host_id")||strcmp(field(r,"host_id"),t->host_id)||!field(r,"device_id")||strcmp(field(r,"device_id"),t->device_id)||
       !field(r,"broker_id")||strcmp(field(r,"broker_id"),t->broker_id)||!field(r,"transcript_sha256")||
       strcmp(field(r,"transcript_sha256"),t->digest)||!field(r,"boot_id")||strcmp(field(r,"boot_id"),boot))goto done;
    binding=store;trusted_anchor_ms=now;monotonic_anchor_us=esp_timer_get_time();
    if(record&&!valid_material(record,t)){nbm_stop();error="NET_BROKER_STORED_MATERIAL_INVALID";goto done;}
    if(!record){broker_record_t *v=heap_caps_calloc(1,sizeof(*v),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        if(!v){error="NET_BROKER_ALLOCATION_FAILED";goto done;}
        esp_err_t loaded=stored(v,false);
        if(loaded==ESP_OK){
            if(!memchr(v->ca,0,sizeof(v->ca))||!memchr(v->password,0,sizeof(v->password))||
               !memchr(v->name,0,sizeof(v->name))||!memchr(v->ip,0,sizeof(v->ip))||!memchr(v->username,0,sizeof(v->username))||
               !memchr(v->device,0,sizeof(v->device))||!memchr(v->host,0,sizeof(v->host))||!memchr(v->broker,0,sizeof(v->broker))||
               !memchr(v->digest,0,sizeof(v->digest))||!memchr(v->pin,0,sizeof(v->pin))||!valid_material(v,t)){
                memset(v,0,sizeof(*v));free(v);error="NET_BROKER_STORED_MATERIAL_INVALID";goto done;}record=v;
        }else{memset(v,0,sizeof(*v));free(v);
            if(loaded!=ESP_ERR_NVS_NOT_FOUND){error="NET_BROKER_STORE_UNKNOWN";goto done;}}}
    error=installing?install(r,t):!strcmp(op,"endpoint")?update_endpoint(r,t):
        !strcmp(op,"legacy_endpoint")?legacy_endpoint(r):!strcmp(op,"connect")?connect_once():NULL;
    if(!strcmp(op,"stop"))nbm_stop();
    cJSON_AddStringToObject(out,"status",error?"broker_device_failed":installing?"broker_device_configured_candidate":
        !strcmp(op,"connect")?"broker_device_connect_started_candidate":"broker_device_status_candidate");
    cJSON_AddStringToObject(out,"device_id",t->device_id);cJSON_AddStringToObject(out,"host_id",t->host_id);
    cJSON_AddStringToObject(out,"broker_id",t->broker_id);cJSON_AddNumberToObject(out,"binding_epoch",t->binding_epoch);
    cJSON_AddStringToObject(out,"transcript_sha256",t->digest);cJSON_AddStringToObject(out,"boot_id",boot);
    cJSON_AddNumberToObject(out,"endpoint_revision",endpoint_revision);
    cJSON_AddStringToObject(out,"endpoint_session",endpoint_session);
    cJSON_AddStringToObject(out,"dial_ip",record?record->ip:"");cJSON_AddNumberToObject(out,"port",record?record->port:0);
#ifdef NBM_DEVICE
    mqtt_manager_status_t legacy; mqtt_manager_get_status(&legacy);
    cJSON_AddBoolToObject(out,"legacy_connected",legacy.connected);
    cJSON_AddBoolToObject(out,"legacy_address_adapted",network_legacy_mqtt_address_current(record?record->ip:""));
#else
    cJSON_AddBoolToObject(out,"legacy_connected",false);cJSON_AddBoolToObject(out,"legacy_address_adapted",false);
#endif
done:
    cJSON_AddBoolToObject(out,"ok",error==NULL);if(error)cJSON_AddStringToObject(out,"error",error);
    cJSON_AddBoolToObject(out,"configured",record!=NULL);cJSON_AddBoolToObject(out,"connected",connected);
    cJSON_AddBoolToObject(out,"connect_used",connect_used);cJSON_AddBoolToObject(out,"hardware_protected",false);
    cJSON_AddNumberToObject(out,"automatic_retries",0);cJSON_AddBoolToObject(out,"business_admitted",false);
    cJSON_AddBoolToObject(out,"production_accepted",false);cJSON_Delete(r);char *encoded=cJSON_PrintUnformatted(out);cJSON_Delete(out);return encoded;
}
void nbm_stop(void){
#ifdef NBM_DEVICE
    if(client){esp_mqtt_client_stop(client);esp_mqtt_client_destroy(client);client=NULL;}
#endif
    connected=false;
}
bool nbm_publish_wake(const char *raw){
#ifdef NBM_DEVICE
    if(!client||!connected||!raw||strlen(raw)>4096)return false;
    char topic[96];snprintf(topic,sizeof(topic),"ferrofluid/%s/state",record->device);
    return esp_mqtt_client_enqueue(client,topic,raw,0,0,0,true)>=0;
#else
    (void)raw;return false;
#endif
}
#ifdef NBM_DEVICE
static bool certificate_current(const mbedtls_x509_crt *cert){
    time_t now=(time_t)((trusted_anchor_ms+(esp_timer_get_time()-monotonic_anchor_us)/1000)/1000);struct tm utc;
    if(!gmtime_r(&now,&utc))return false;
    int actual[]={utc.tm_year+1900,utc.tm_mon+1,utc.tm_mday,utc.tm_hour,utc.tm_min,utc.tm_sec};
    const mbedtls_x509_time *ends[]={&cert->valid_from,&cert->valid_to};
    for(unsigned side=0;side<2;side++){const mbedtls_x509_time *v=ends[side];
        int limit[]={v->year,v->mon,v->day,v->hour,v->min,v->sec};int order=0;
        for(unsigned i=0;i<6&&!order;i++)if(actual[i]!=limit[i])order=actual[i]<limit[i]?-1:1;
        if((side==0&&order<0)||(side==1&&order>=0))return false;}return true;
}
static bool broker_peer(esp_tls_t *tls){
    mbedtls_ssl_context *ssl=esp_tls_get_ssl_context(tls);
    if(!ssl||mbedtls_ssl_get_verify_result(ssl))return false;
    const mbedtls_x509_crt *peer=mbedtls_ssl_get_peer_cert(ssl);if(!peer||!certificate_current(peer))return false;
    mbedtls_x509_crt ca;mbedtls_x509_crt_init(&ca);
    bool ca_valid=mbedtls_x509_crt_parse(&ca,(const unsigned char *)record->ca,strlen(record->ca)+1)==0&&certificate_current(&ca);
    mbedtls_x509_crt_free(&ca);if(!ca_valid)return false;
    unsigned char der[1024],hash[32];char pin[65],uri[80];
    int n=mbedtls_pk_write_pubkey_der(&peer->pk,der,sizeof(der));
    if(n<=0||nb_route_sha256(der+sizeof(der)-(size_t)n,(size_t)n,hash))return false;
    for(size_t i=0;i<32;i++)sprintf(pin+2*i,"%02x",hash[i]);
    if(strcmp(pin,record->pin))return false;
    int length=snprintf(uri,sizeof(uri),"urn:ferrofluid:broker:%s",record->broker);
    for(const mbedtls_x509_sequence *san=&peer->subject_alt_names;san;san=san->next)
        if((san->buf.tag&31)==MBEDTLS_X509_SAN_UNIFORM_RESOURCE_IDENTIFIER&&san->buf.len==(size_t)length&&
           !memcmp(san->buf.p,uri,(size_t)length))return true;
    return false;
}
static int transport_close(esp_transport_handle_t t){
    broker_transport_t *c=esp_transport_get_context_data(t);
    if(c->tls)esp_tls_conn_destroy(c->tls);
    c->tls=NULL;c->fd=-1;return 0;
}
static int transport_connect(esp_transport_handle_t t,const char *host,int port,int timeout){
    broker_transport_t *c=esp_transport_get_context_data(t);(void)host;(void)port;
    if(!nb_current(binding,&binding->record.active)||record->epoch!=binding->record.epoch)return -1;
    c->tls=esp_tls_init();if(!c->tls)return -1;
    esp_tls_cfg_t cfg={.cacert_buf=(const unsigned char *)record->ca,.cacert_bytes=strlen(record->ca)+1,
        .common_name=record->name,.timeout_ms=timeout,.addr_family=ESP_TLS_AF_INET};
    if(esp_tls_conn_new_sync(record->ip,(int)strlen(record->ip),record->port,&cfg,c->tls)!=1||!broker_peer(c->tls)||
       esp_tls_get_conn_sockfd(c->tls,&c->fd)!=ESP_OK){transport_close(t);return -1;}
    return 0;
}
static int transport_poll(esp_transport_handle_t t,int timeout,bool write){
    broker_transport_t *c=esp_transport_get_context_data(t);if(c->fd<0)return -1;
    if(!nb_current(binding,&binding->record.active)||record->epoch!=binding->record.epoch)return -1;
    if(!write&&esp_tls_get_bytes_avail(c->tls)>0)return 1;
    fd_set set;FD_ZERO(&set);FD_SET(c->fd,&set);
    struct timeval tv={.tv_sec=timeout/1000,.tv_usec=(timeout%1000)*1000};
    return select(c->fd+1,write?NULL:&set,write?&set:NULL,NULL,&tv);
}
static int poll_read(esp_transport_handle_t t,int timeout){return transport_poll(t,timeout,false);}
static int poll_write(esp_transport_handle_t t,int timeout){return transport_poll(t,timeout,true);}
static int transport_read(esp_transport_handle_t t,char *data,int n,int timeout){
    broker_transport_t *c=esp_transport_get_context_data(t);int ready=poll_read(t,timeout);
    if(ready<=0)return ready;
    int result=(int)esp_tls_conn_read(c->tls,data,(size_t)n);
    if(result==ESP_TLS_ERR_SSL_WANT_READ||result==ESP_TLS_ERR_SSL_TIMEOUT)return ERR_TCP_TRANSPORT_CONNECTION_TIMEOUT;
    return result==0?ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN:result;
}
static int transport_write(esp_transport_handle_t t,const char *data,int n,int timeout){
    broker_transport_t *c=esp_transport_get_context_data(t);int ready=poll_write(t,timeout);
    return ready>0?(int)esp_tls_conn_write(c->tls,data,(size_t)n):ready;
}
static int transport_destroy(esp_transport_handle_t t){
    if(initializing_transport==t)initializing_transport=NULL;
    transport_close(t);free(esp_transport_get_context_data(t));return 0;
}
static esp_transport_handle_t transport_create(void){
    esp_transport_handle_t t=esp_transport_init();if(!t)return NULL;
    broker_transport_t *c=calloc(1,sizeof(*c));if(!c){esp_transport_destroy(t);return NULL;}c->fd=-1;
    esp_transport_set_context_data(t,c);esp_transport_set_func(t,transport_connect,transport_read,transport_write,
        transport_close,poll_read,poll_write,transport_destroy);return t;
}
static void mqtt_event(void *context,esp_event_base_t base,int32_t event,void *raw){
    (void)context;(void)base;(void)raw;
    if(event==MQTT_EVENT_CONNECTED){connected=true;char topic[96];
        snprintf(topic,sizeof(topic),"ferrofluid/%s/availability",record->device);
        esp_mqtt_client_publish(client,topic,"online",6,0,0);
    }else if(event==MQTT_EVENT_DISCONNECTED||event==MQTT_EVENT_ERROR)connected=false;
}
#endif
