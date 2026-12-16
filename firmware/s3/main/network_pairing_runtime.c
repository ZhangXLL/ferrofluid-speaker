#include "network_pairing_runtime.h"
#include "network_user_settings.h"
#include "network_broker_device.h"
#include "network_wake.h"
#include "network_auto_session.h"
#include "network_capture_ports.h"
#include "network_manual_ir.h"
#include "tuning_network.h"
#include "network_binding_nvs.h"
#include "network_binding_protocomm.h"
#include "network_binding_https.h"
#include "network_device_identity_nvs.h"
#include "network_clock.h"
#include "protocomm_security2.h"
#include "esp_mac.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_random.h"
#include "cJSON.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <math.h>
#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#if CONFIG_FERROFLUID_WIFI_ENABLED && CONFIG_FERROFLUID_PROVISIONING_ENABLED
#include "wifi_provision.h"
#endif
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/idf_additions.h"
#if !defined(_WIN32)
#include "freertos/queue.h"
static QueueHandle_t wake_queue;
static void wake_worker(void *);
#endif
static SemaphoreHandle_t runtime_lock;
#endif

typedef struct {
    nb_store_t binding;nb_nvs_t binding_nvs;nb_routes_t routes;nb_https_t https;
    nvi_context_t identity;nvi_nvs_t identity_nvs;protocomm_t *pc;
    char device_id[13],tls_name[64],ca_sha256[65];
    unsigned char salt[64],verifier[384];protocomm_security2_params_t security;
    bool confirmed,local_time_authenticated;int64_t deadline_us,local_unix_ms,local_clock_us;uint32_t session;
    bool time_challenge_used,time_challenge_pending,signed_time;int64_t time_deadline_us;
    char provision_owner[33];
    char boot_id[33],time_nonce[33];unsigned char time_host_certificate[NVI_CERT_LIMIT];size_t time_host_length;
    bool certificate_used,certificate_pending;int64_t certificate_deadline_us;
    char certificate_nonce[33];unsigned char certificate_host[NVI_CERT_LIMIT];size_t certificate_host_length;
    nw_state_t wake;
    na_state_t automatic;
    as_dialog_ids_t reserved_capture;
    bool capture_mode;
    int64_t capture_reserve_end_us;
} npr_state_t;
static npr_state_t *state;
static int64_t now_ms(void *);
static bool confirmed(void *);
static void close_window(npr_state_t *);
static const char *begin(npr_state_t *,const cJSON *,cJSON *);
static const char *exchange(npr_state_t *,const cJSON *,cJSON *);
static const char *enroll(npr_state_t *,const cJSON *);
static const char *resume(npr_state_t *,bool);
static const char *time_challenge(npr_state_t *,const cJSON *,cJSON *,bool);
static const char *time_restore(npr_state_t *,const cJSON *,bool);
static int time_message(npr_state_t *,char *,size_t,bool,int64_t);
static cJSON *parse(const char *);
static bool keys(const cJSON *,const char *);
static const char *text(const cJSON *,const char *);
static bool hex(const char *,size_t);
static int decode(const char *,unsigned char *,size_t);
static void add_hex(cJSON *,const char *,const unsigned char *,size_t);
static int64_t integer(const cJSON *,const char *,int64_t,int64_t);
static char *dispatch(const char *,bool,const char *);

static const char *provision_gate(npr_state_t *s,const char *op,bool network,const char *token){
    if(network)return NULL;
    bool read=!strcmp(op,"user_status")||!strcmp(op,"status");
    if(!token)return s->provision_owner[0]&&!read?"NET_PROVISION_OWNER_REQUIRED":NULL;
    if(strlen(token)!=32)return "NET_PROVISION_TOKEN_INVALID";
    if(read)return NULL;
    if(strcmp(op,"user_configure")&&strcmp(op,"begin")&&strcmp(op,"csr")&&strcmp(op,"exchange")&&
       strcmp(op,"confirm")&&strcmp(op,"enroll")&&strcmp(op,"cancel"))return "NET_PROVISION_OPERATION_FORBIDDEN";
    if(s->provision_owner[0]){
        if(strcmp(s->provision_owner,token))return "NET_PROVISION_OWNER_REQUIRED";
        if(!strcmp(op,"begin")||!strcmp(op,"user_configure"))return "NET_PROVISION_ALREADY_STARTED";
        return NULL;
    }
    if(s->binding.record.epoch||nb_status(&s->binding)!=0||s->pc)
        return "NET_PROVISION_EXISTING_BINDING_PRESERVED";
    return !strcmp(op,"begin")||!strcmp(op,"user_configure")?NULL:"NET_PROVISION_OWNER_REQUIRED";
}

static const char *user_configure(npr_state_t *,const cJSON *);
static const char *certificate_challenge(npr_state_t *,const cJSON *,cJSON *);
static const char *certificate_install(npr_state_t *,const cJSON *,cJSON *);
static int certificate_message(npr_state_t *,char *,size_t,const char *,int64_t,const char *);
static char *broker_request(const char *);
static char *manual_ir_request(const char *);
static char *fluid_request(const char *);
static char *wake_request(const char *);
static char *auto_request(const char *);
static char *capture_request(const char *);
static char *media_request(const char *);
static esp_err_t capture_pcm(httpd_req_t *,const char *);
static as_port_result_t capture_claim(void *,const as_wake_t *);
static as_port_result_t capture_open(void *,const as_wake_t *,int64_t,as_dialog_ids_t *);
static as_port_result_t capture_status(void *,const as_dialog_ids_t *,as_dialog_status_t *);
static as_port_result_t capture_once(void *,const as_dialog_ids_t *);
static as_port_result_t capture_listen(void *,const as_dialog_ids_t *,char [33]);
static as_port_result_t capture_release(void *,const as_dialog_ids_t *);
static bool capture_cleanup(npr_state_t *s){
    if(!s->capture_mode)return !ncp_busy()&&!ncp_guard();
    const as_dialog_ids_t *ids=s->automatic.session.dialog.session_id[0]?&s->automatic.session.dialog:&s->reserved_capture;
    bool released=ids->session_id[0]&&ncp_release(ids);
    s->wake.armed=false;
    if(released)s->capture_mode=false;
    return released&&!ncp_busy()&&!ncp_guard();
}
static bool capture_done(npr_state_t *s,int64_t now,int64_t mono){
    auto_session_t *session=&s->automatic.session;ncp_media_update(mono);
    bool media_live=pg_live(session->media,mono)||session->media->state==PG_STOPPING;
    bool expired=s->automatic.claimed?(mono>=session->expires_ms&&!media_live):
        s->wake.submitted?now>=s->wake.detected_ms+11000:
            esp_timer_get_time()>=s->capture_reserve_end_us;
    return now>=s->routes.admission_refresh_ms||now>=s->routes.admission_expires_ms||expired||
        session->state==AS_RELEASED||(s->wake.submitted&&!s->wake.published)||
        (!s->wake.armed&&!s->wake.submitted);
}

esp_err_t npr_init(void){
    if(state)return ESP_OK;
    (void)nus_init();
    npr_state_t *s=heap_caps_calloc(1,sizeof(*s),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);if(!s)return ESP_ERR_NO_MEM;
    uint8_t mac[6];esp_err_t result=esp_read_mac(mac,ESP_MAC_WIFI_STA);
    if(result!=ESP_OK){free(s);return result;}
    for(size_t i=0;i<6;i++)sprintf(s->device_id+2*i,"%02x",mac[i]);
    snprintf(s->tls_name,sizeof(s->tls_name),"ff-%s.local",s->device_id);
    if(nb_nvs_open(&s->binding_nvs,&s->binding,s->device_id)!=NB_OK){free(s);return ESP_FAIL;}
    /* Startup uses an internal stack; HTTP's PSRAM stack must never read flash. */
    if(nb_current(&s->binding,&s->binding.record.active)&&
       nvi_nvs_open(&s->identity_nvs,&s->identity,s->device_id,s->tls_name,false)!=NVI_OK){
        nvi_close(&s->identity);nvi_nvs_close(&s->identity_nvs);
    }
    unsigned char boot[16];esp_fill_random(boot,sizeof(boot));
    for(size_t i=0;i<sizeof(boot);i++)sprintf(s->boot_id+2*i,"%02x",boot[i]);
#ifdef ESP_PLATFORM
    runtime_lock=xSemaphoreCreateMutex();if(!runtime_lock){free(s);return ESP_ERR_NO_MEM;}
#endif
    state=s;return ESP_OK;
}

bool npr_console_feed(int character){
    static const char prefix[]="FFPAIR1 ";
    static size_t matched,used;static bool normal,active,overflow;static char *frame;
    if(character==EOF)return false;
    if(active){
        if(character=='\r'||character=='\n'){
            if(frame&&!overflow){frame[used]=0;npr_console(frame);}
            else printf("FFPAIR1 {\"ok\":false,\"error\":\"NET_LOCAL_FRAME_UNAVAILABLE\",\"production_accepted\":false}\n");
            free(frame);frame=NULL;active=overflow=false;matched=used=0;return true;
        }
        if(frame&&used<NPR_CONSOLE_BYTES+8)frame[used++]=(char)character;else overflow=true;
        return true;
    }
    if(character=='\r'||character=='\n'){normal=false;matched=0;return false;}
    if(normal)return false;
    if(character!=prefix[matched]){normal=true;matched=0;return false;}
    if(++matched<8)return false;
    frame=heap_caps_malloc(NPR_CONSOLE_BYTES+9,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(frame){memcpy(frame,prefix,8);used=8;}
    active=true;return true;
}

bool npr_console(const char *line){
    if(strncmp(line,"FFPAIR1 ",8))return false;
    char *encoded=dispatch(line+8,false,NULL);
    if(encoded){printf("FFPAIR1 %s\n",encoded);cJSON_free(encoded);}
    return true;
}
char *npr_network_request(const char *raw){return dispatch(raw,true,NULL);}
char *npr_provision_request(const char *raw,const char *token){return dispatch(raw,false,token);}
static char *dispatch(const char *raw,bool network,const char *provision){
#ifdef ESP_PLATFORM
    if(!runtime_lock||xSemaphoreTake(runtime_lock,pdMS_TO_TICKS(2000))!=pdTRUE)return NULL;
#endif
    cJSON *request=parse(raw),*out=cJSON_CreateObject();
    const char *error=NULL,*op=request?text(request,"op"):NULL;
    npr_state_t *s=state;
    if(!s)error="NET_RUNTIME_UNAVAILABLE";
    else if(!request||!op)error="NET_LOCAL_REQUEST_INVALID";
    else if((error=provision_gate(s,op,network,provision))!=NULL){}
    else if(network&&strcmp(op,"bootstrap")&&strcmp(op,"network_time_challenge")&&strcmp(op,"time_restore")&&
            strcmp(op,"certificate_challenge")&&strcmp(op,"certificate_install"))
        error="NET_NETWORK_OPERATION_FORBIDDEN";
    else if(!strcmp(op,"bootstrap")&&network&&keys(request,"op")){
        if(!nb_current(&s->binding,&s->binding.record.active))error="NET_TLS_BINDING_NOT_CURRENT";
        else{
            const nb_transcript_t *t=&s->binding.record.active;
            cJSON_AddStringToObject(out,"device_id",s->device_id);cJSON_AddStringToObject(out,"host_id",t->host_id);
            cJSON_AddStringToObject(out,"boot_id",s->boot_id);cJSON_AddStringToObject(out,"transcript_sha256",t->digest);
            cJSON_AddStringToObject(out,"device_spki",t->device_key);cJSON_AddStringToObject(out,"tls_name",s->tls_name);
            cJSON_AddNumberToObject(out,"binding_epoch",t->binding_epoch);
            cJSON_AddBoolToObject(out,"clock_valid",s->local_time_authenticated);
            cJSON_AddBoolToObject(out,"https_started",s->https.handle!=NULL);
        }
    }
    else if(!strcmp(op,"status")&&keys(request,"op")){
        cJSON_AddStringToObject(out,"device_id",s->device_id);cJSON_AddStringToObject(out,"tls_name",s->tls_name);
        cJSON_AddNumberToObject(out,"binding_state",nb_status(&s->binding));
        cJSON_AddNumberToObject(out,"binding_epoch",s->binding.record.epoch);
        cJSON_AddBoolToObject(out,"https_started",s->https.handle!=NULL);
        cJSON_AddBoolToObject(out,"clock_valid",s->local_time_authenticated);
        cJSON_AddStringToObject(out,"clock_source",!s->local_time_authenticated?"none":
            s->signed_time?"bound_host_signed_time":"local_physical_begin");
        cJSON_AddBoolToObject(out,"legacy_sntp_valid",network_clock_is_valid());
        cJSON_AddBoolToObject(out,"hardware_protected",false);
    }else if(!strcmp(op,"user_status")&&keys(request,"op")){
        cJSON_AddNumberToObject(out,"schema",1);
        cJSON_AddStringToObject(out,"device_id",s->device_id);
        cJSON_AddStringToObject(out,"boot_id",s->boot_id);
        cJSON_AddNumberToObject(out,"binding_state",nb_status(&s->binding));
        cJSON_AddNumberToObject(out,"binding_epoch",s->binding.record.epoch);
        cJSON_AddBoolToObject(out,"configured",nus_configured());
        cJSON_AddStringToObject(out,"setup_id",nus_configured()?nus_get()->setup_id:"");
    }else if(!strcmp(op,"user_configure")){
        error=user_configure(s,request);
        if(!error)cJSON_AddBoolToObject(out,"reboot_required",true);
    }else if(!strcmp(op,"begin")){
        if(provision)memcpy(s->provision_owner,provision,33);
        error=begin(s,request,out);
    }
    else if(!strcmp(op,"time_challenge"))error=time_challenge(s,request,out,false);
    else if(!strcmp(op,"network_time_challenge")&&network)error=time_challenge(s,request,out,true);
    else if(!strcmp(op,"time_restore"))error=time_restore(s,request,network);
    else if(!strcmp(op,"certificate_challenge")&&network)error=certificate_challenge(s,request,out);
    else if(!strcmp(op,"certificate_install")&&network)error=certificate_install(s,request,out);
    else if(!strcmp(op,"cancel")&&keys(request,"op")){
        close_window(s);if(nb_cancel(&s->binding,true)!=NB_OK)error="NET_PAIRING_CANCEL_UNKNOWN";
    }else if(!strcmp(op,"resume")&&keys(request,"op"))error=resume(s,false);
    else if(!strcmp(op,"revoke")&&keys(request,"op")){
        nbm_stop();
        if(s->https.handle&&nb_https_stop(&s->https)!=ESP_OK)error="NET_TLS_STOP_UNKNOWN";
        else{close_window(s);if(nb_revoke(&s->binding,true)!=NB_OK)error="NET_PAIRING_REVOKE_UNKNOWN";}
    }else if(!s->pc||esp_timer_get_time()>=s->deadline_us){close_window(s);error="NET_PAIRING_WINDOW_EXPIRED";}
    else if(!strcmp(op,"confirm")&&keys(request,"op"))s->confirmed=true;
    else if(!strcmp(op,"exchange"))error=exchange(s,request,out);
    else if(!strcmp(op,"csr")&&keys(request,"op")){
        unsigned char *csr=heap_caps_malloc(2048,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);size_t n=0;
        if(!csr)error="NET_LOCAL_ALLOCATION_FAILED";
        else if(nvi_csr(&s->identity,csr,2048,&n)!=NVI_OK)error="NET_IDENTITY_CSR_FAILED";
        else{add_hex(out,"csr",csr,n);cJSON_AddStringToObject(out,"device_spki",s->identity.spki_sha256);}
        free(csr);
    }else if(!strcmp(op,"enroll"))error=enroll(s,request);
    else error="NET_LOCAL_OPERATION_INVALID";
    cJSON_AddBoolToObject(out,"ok",error==NULL);if(error)cJSON_AddStringToObject(out,"error",error);
    cJSON_AddBoolToObject(out,"production_accepted",false);
    bool publish=!network&&op&&!strcmp(op,"enroll")&&!error;
    cJSON_Delete(request);
#ifdef ESP_PLATFORM
    xSemaphoreGive(runtime_lock);
#endif
    /* Bootstrap reads runtime metadata, so it must start after releasing the lock.
       Discovery failure must not turn a durable successful pairing into unknown. */
    if(publish){
        esp_err_t published=npr_network_start();
        cJSON_AddBoolToObject(out,"network_bootstrap_started",published==ESP_OK);
        if(published!=ESP_OK)cJSON_AddStringToObject(out,"network_bootstrap_error","NET_DISCOVERY_START_FAILED");
    }
    char *encoded=cJSON_PrintUnformatted(out);cJSON_Delete(out);
    return encoded;
}

static const char *user_configure(npr_state_t *s,const cJSON *request){
    if(nb_status(&s->binding)!=0||s->binding.record.epoch||s->pc||s->capture_mode||ncp_busy()||ncp_guard())
        return "NET_USER_UNBOUND_IDLE_REQUIRED";
    if(nus_get())return nus_configured()?"NET_USER_ALREADY_CONFIGURED":"NET_USER_CONFIG_REPAIR_REQUIRED";
    if(!keys(request,"op device_id setup_id ssid wifi_password mqtt_uri mqtt_username mqtt_password tts_app_id tts_api_key tts_api_secret tts_voice"))
        return "NET_USER_CONFIG_INVALID";
    const char *device=text(request,"device_id");
    if(!device||strcmp(device,s->device_id))return "NET_USER_DEVICE_MISMATCH";
    nus_settings_t settings={.schema=1};
    const char *setup=text(request,"setup_id");
    if(!hex(setup,32))return "NET_USER_CONFIG_INVALID";
    strcpy(settings.setup_id,setup);
    struct {const char *key;char *out;size_t cap;} fields[]={
        {"ssid",settings.ssid,sizeof(settings.ssid)},{"wifi_password",settings.wifi_password,sizeof(settings.wifi_password)},
        {"mqtt_uri",settings.mqtt_uri,sizeof(settings.mqtt_uri)},
        {"mqtt_username",settings.mqtt_username,sizeof(settings.mqtt_username)},{"mqtt_password",settings.mqtt_password,sizeof(settings.mqtt_password)},
        {"tts_app_id",settings.tts_app_id,sizeof(settings.tts_app_id)},{"tts_api_key",settings.tts_api_key,sizeof(settings.tts_api_key)},
        {"tts_api_secret",settings.tts_api_secret,sizeof(settings.tts_api_secret)},{"tts_voice",settings.tts_voice,sizeof(settings.tts_voice)}};
    const char *error=NULL;
    for(unsigned i=0;i<sizeof(fields)/sizeof(fields[0]);i++){
        const char *value=text(request,fields[i].key);
        int n=decode(value,(unsigned char *)fields[i].out,fields[i].cap-1);
        if(n<0||strlen(fields[i].out)!=(size_t)n){error="NET_USER_CONFIG_INVALID";break;}
    }
    if(!error&&nus_validate(&settings)!=ESP_OK)error="NET_USER_CONFIG_INVALID";
    if(!error&&nus_install(&settings)!=ESP_OK)error="NET_USER_CONFIG_WRITE_UNKNOWN";
    memset(&settings,0,sizeof(settings));return error;
}

static int64_t now_ms(void *context){
    npr_state_t *s=context;
    /* Legacy SNTP may rewrite system time after physical setup. */
    return s->local_unix_ms+(esp_timer_get_time()-s->local_clock_us)/1000;
}
static bool confirmed(void *context){return ((npr_state_t *)context)->confirmed;}
static void close_window(npr_state_t *s){
    if(s->pc){protocomm_close_session(s->pc,s->session);protocomm_delete(s->pc);s->pc=NULL;}
    memset(s->salt,0,sizeof(s->salt));memset(s->verifier,0,sizeof(s->verifier));s->confirmed=false;
}
static const char *begin(npr_state_t *s,const cJSON *r,cJSON *out){
    if(!keys(r,"op host_id host_key pairing_id issued_ms expires_ms session_id salt verifier ca_sha256"))return "NET_LOCAL_REQUEST_INVALID";
    const char *host=text(r,"host_id"),*key=text(r,"host_key"),*pair=text(r,"pairing_id"),*ca=text(r,"ca_sha256");
    int64_t issued=integer(r,"issued_ms",1704067200000LL,9007199254740000LL);
    int64_t expires=integer(r,"expires_ms",issued+1,issued+NB_WINDOW_MS);
    int64_t session=integer(r,"session_id",1,UINT32_MAX);
    unsigned char salt[64],verifier[384];int sn=decode(text(r,"salt"),salt,sizeof(salt));int vn=decode(text(r,"verifier"),verifier,sizeof(verifier));
    if(!hex(host,32)||!hex(key,64)||!hex(pair,32)||!hex(ca,64)||issued<0||expires<0||session<0||sn<1||vn<1)return "NET_LOCAL_REQUEST_INVALID";
    if(s->https.handle&&nb_https_stop(&s->https)!=ESP_OK)return "NET_TLS_STOP_UNKNOWN";
    close_window(s);
    if(s->identity_nvs.opened){nvi_close(&s->identity);nvi_nvs_close(&s->identity_nvs);}
    if(nvi_nvs_open(&s->identity_nvs,&s->identity,s->device_id,s->tls_name,true)!=NVI_OK)return "NET_IDENTITY_STORE_UNKNOWN";
    /* Physical setup anchors this boot's bounded window, not background NTP trust. */
    struct timeval time={.tv_sec=(time_t)(issued/1000),.tv_usec=(suseconds_t)((issued%1000)*1000)};
    if(settimeofday(&time,NULL)!=0)return "NET_LOCAL_TIME_FAILED";
    s->local_unix_ms=issued;s->local_clock_us=esp_timer_get_time();s->local_time_authenticated=true;s->signed_time=false;
    if(nb_window(&s->binding,pair,issued,expires,true,issued)!=NB_OK)return "NET_PAIRING_WINDOW_REJECTED";
    s->session=(uint32_t)session;s->deadline_us=esp_timer_get_time()+(expires-issued)*1000;
    memcpy(s->salt,salt,(size_t)sn);memcpy(s->verifier,verifier,(size_t)vn);memcpy(s->ca_sha256,ca,65);
    s->security=(protocomm_security2_params_t){(const char *)s->salt,(uint16_t)sn,(const char *)s->verifier,(uint16_t)vn};
    if(nb_routes_init(&s->routes,&s->binding,s->identity.spki_sha256,host,key,s->session,now_ms,confirmed,s)!=NB_OK)return "NET_PAIRING_ROUTE_REJECTED";
    memcpy(s->routes.boot_id,s->boot_id,33);
    unsigned char nonce[16];esp_fill_random(nonce,sizeof(nonce));
    for(size_t i=0;i<sizeof(nonce);++i)sprintf(s->routes.expected_device_nonce+2*i,"%02x",nonce[i]);
    s->pc=protocomm_new();if(!s->pc)return "NET_PAIRING_ALLOCATION_FAILED";
    esp_err_t result=protocomm_set_security(s->pc,"session",&protocomm_security2,&s->security);
    if(result==ESP_OK)result=nb_protocomm_register(s->pc,&s->routes);
    if(result==ESP_OK)result=protocomm_open_session(s->pc,s->session);
    if(result!=ESP_OK){close_window(s);return "NET_PAIRING_SECURITY_START_FAILED";}
    cJSON_AddStringToObject(out,"device_spki",s->identity.spki_sha256);cJSON_AddStringToObject(out,"tls_name",s->tls_name);
    cJSON_AddStringToObject(out,"device_nonce",s->routes.expected_device_nonce);return NULL;
}
static const char *exchange(npr_state_t *s,const cJSON *r,cJSON *out){
    if(!keys(r,"op endpoint payload"))return "NET_LOCAL_REQUEST_INVALID";
    const char *endpoint=text(r,"endpoint");if(!endpoint||(strcmp(endpoint,"session")&&strcmp(endpoint,"pairing")))return "NET_LOCAL_ENDPOINT_INVALID";
    unsigned char *input=malloc(4096),*reply=NULL;ssize_t size=0;if(!input)return "NET_LOCAL_ALLOCATION_FAILED";
    int n=decode(text(r,"payload"),input,4096);if(n<1){free(input);return "NET_LOCAL_PAYLOAD_INVALID";}
    esp_err_t result=protocomm_req_handle(s->pc,endpoint,s->session,input,n,&reply,&size);free(input);
    if(result!=ESP_OK){free(reply);close_window(s);return "NET_SECURITY2_EXCHANGE_REJECTED";}
    if(size<1||size>4096){free(reply);close_window(s);return "NET_LOCAL_RESPONSE_LIMIT";}
    add_hex(out,"payload",reply,(size_t)size);free(reply);return NULL;
}
static const char *enroll(npr_state_t *s,const cJSON *r){
    if(!keys(r,"op certificate authority")||!s->confirmed||!nb_current(&s->binding,&s->binding.record.active))return "NET_ENROLLMENT_BINDING_REQUIRED";
    unsigned char *cert=heap_caps_malloc(NVI_CERT_LIMIT*2,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!cert)return "NET_LOCAL_ALLOCATION_FAILED";
    unsigned char *ca=cert+NVI_CERT_LIMIT;int cn=decode(text(r,"certificate"),cert,NVI_CERT_LIMIT),an=decode(text(r,"authority"),ca,NVI_CERT_LIMIT);
    if(cn<1||an<1){free(cert);return "NET_ENROLLMENT_CERTIFICATE_INVALID";}
    nvi_result_t installed=nvi_install(&s->identity,cert,(size_t)cn,ca,(size_t)an,s->ca_sha256,now_ms(s)/1000);free(cert);
    if(installed!=NVI_OK)return "NET_ENROLLMENT_INSTALL_FAILED";
    close_window(s);const char *certificate,*key,*authority;
    if(nvi_tls_material(&s->identity,&certificate,&key,&authority)!=NVI_OK)return "NET_TLS_IDENTITY_UNAVAILABLE";
    s->https.broker_request=broker_request;
    s->https.manual_ir_request=manual_ir_request;
    s->https.fluid_request=fluid_request;
    s->https.wake_request=wake_request;
    s->https.auto_request=auto_request;s->https.capture_request=capture_request;s->https.capture_pcm=capture_pcm;s->https.media_request=media_request;
    return nb_https_start(&s->https,&s->routes,certificate,key,authority,8443)==ESP_OK?NULL:"NET_TLS_LISTENER_FAILED";
}
static const char *resume(npr_state_t *s,bool network){
    if(!s->local_time_authenticated)return "NET_TLS_CLOCK_REQUIRED";
    if(!nb_current(&s->binding,&s->binding.record.active))return "NET_TLS_BINDING_NOT_CURRENT";
    if(s->https.handle)return NULL;
    close_window(s);
    if(!network){
        if(s->identity_nvs.opened){nvi_close(&s->identity);nvi_nvs_close(&s->identity_nvs);}
        if(nvi_nvs_open(&s->identity_nvs,&s->identity,s->device_id,s->tls_name,false)!=NVI_OK||
           nvi_activate(&s->identity,now_ms(s)/1000)!=NVI_OK)return "NET_TLS_IDENTITY_UNAVAILABLE";
    }else if(!s->identity_nvs.opened||!s->identity.active)return "NET_TLS_IDENTITY_UNAVAILABLE";
    const nb_transcript_t *t=&s->binding.record.active;
    if(nb_routes_init(&s->routes,&s->binding,s->identity.spki_sha256,t->host_id,t->host_key,1,now_ms,confirmed,s)!=NB_OK)return "NET_TLS_BINDING_MISMATCH";
    memcpy(s->routes.boot_id,s->boot_id,33);
    const char *cert,*key,*ca;if(nvi_tls_material(&s->identity,&cert,&key,&ca)!=NVI_OK)return "NET_TLS_IDENTITY_UNAVAILABLE";
    s->https.broker_request=broker_request;
    s->https.manual_ir_request=manual_ir_request;
    s->https.fluid_request=fluid_request;
    s->https.wake_request=wake_request;
    s->https.auto_request=auto_request;s->https.capture_request=capture_request;s->https.capture_pcm=capture_pcm;s->https.media_request=media_request;
    return nb_https_start(&s->https,&s->routes,cert,key,ca,8443)==ESP_OK?NULL:"NET_TLS_LISTENER_FAILED";
}
static char *fluid_request(const char *raw){
    if(!runtime_lock||xSemaphoreTake(runtime_lock,pdMS_TO_TICKS(2000))!=pdTRUE)return NULL;
    char *out=NULL;
    if(state&&state->local_time_authenticated)out=ff_tuning_network(raw,&state->routes);
    xSemaphoreGive(runtime_lock);return out;
}
static char *manual_ir_request(const char *raw){
    if(!runtime_lock||xSemaphoreTake(runtime_lock,pdMS_TO_TICKS(2000))!=pdTRUE)return NULL;
    char *out=NULL;
    if(state&&state->local_time_authenticated)
        out=nmi_request(raw,&state->routes,!state->capture_mode&&!state->wake.armed&&!ncp_busy()&&!ncp_guard(),esp_timer_get_time()/1000);
    xSemaphoreGive(runtime_lock);return out;
}
static char *broker_request(const char *raw){
#ifdef ESP_PLATFORM
    if(!runtime_lock||xSemaphoreTake(runtime_lock,pdMS_TO_TICKS(2000))!=pdTRUE)return NULL;
#endif
    char *out=NULL;
    if(state&&state->local_time_authenticated)out=nbm_request(raw,&state->binding,state->boot_id,now_ms(state));
#ifdef ESP_PLATFORM
    xSemaphoreGive(runtime_lock);
#endif
    return out;
}
static char *wake_rejected(char *out,cJSON *reply,const char *error){
    cJSON_ReplaceItemInObjectCaseSensitive(reply,"ok",cJSON_CreateBool(false));
    cJSON_ReplaceItemInObjectCaseSensitive(reply,"armed",cJSON_CreateBool(false));
    cJSON_ReplaceItemInObjectCaseSensitive(reply,"status",cJSON_CreateString("wake_observation_failed"));
    cJSON_AddStringToObject(reply,"error",error);
    free(out);return cJSON_PrintUnformatted(reply);
}
static char *wake_request(const char *raw){
#ifdef ESP_PLATFORM
    if(!runtime_lock||xSemaphoreTake(runtime_lock,pdMS_TO_TICKS(2000))!=pdTRUE)return NULL;
#endif
    char *out=NULL;
    if(state&&state->local_time_authenticated){
        out=nw_request(&state->wake,raw,&state->routes,now_ms(state));
        cJSON *reply=out?cJSON_Parse(out):NULL;
        const char *op=reply?text(reply,"op"):NULL;
        if(op&&!strcmp(op,"arm_capture")&&cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(reply,"ok"))){
            int64_t wait_ms=state->routes.admission_expires_ms-now_ms(state);
            state->capture_mode=!nmi_busy(esp_timer_get_time()/1000)&&wait_ms>0&&ncp_reserve(&state->reserved_capture,(unsigned)wait_ms);
            if(state->capture_mode){
                state->capture_reserve_end_us=esp_timer_get_time()+wait_ms*1000;
                as_ports_t ports={capture_claim,capture_open,capture_status,capture_once,capture_listen,capture_release,state};
                na_init(&state->automatic,&state->routes,&state->wake,&ports,ncp_media());
            }else {
                state->wake.armed=false;
                out=wake_rejected(out,reply,"NET_CAPTURE_RESERVATION_REJECTED");
            }
        }
        bool stopping=op&&!strcmp(op,"stop")&&cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(reply,"ok"));
        if(stopping&&capture_cleanup(state)){
            state->wake.used=state->wake.submitted=state->wake.published=false;
            memset(state->wake.wake_id,0,sizeof(state->wake.wake_id));
        }
#if defined(ESP_PLATFORM) && !defined(_WIN32)
        if(state->wake.armed&&!wake_queue){
            wake_queue=xQueueCreate(1,sizeof(int64_t));
            if(!wake_queue||xTaskCreateWithCaps(wake_worker,"ff_wake_observe",6144,NULL,4,NULL,
                MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT)!=pdPASS){
                if(wake_queue)vQueueDelete(wake_queue);
                wake_queue=NULL;state->wake.armed=false;capture_cleanup(state);
                out=wake_rejected(out,reply,"NET_WAKE_WORKER_UNAVAILABLE");}
        }
#endif
        if(reply){
            cJSON_ReplaceItemInObjectCaseSensitive(reply,"used",cJSON_CreateBool(state->wake.used));
            cJSON_ReplaceItemInObjectCaseSensitive(reply,"armed",cJSON_CreateBool(state->wake.armed));
            cJSON_ReplaceItemInObjectCaseSensitive(reply,"submitted",cJSON_CreateBool(state->wake.submitted));
            cJSON_ReplaceItemInObjectCaseSensitive(reply,"published",cJSON_CreateBool(state->wake.published));
            cJSON_AddBoolToObject(reply,"repeat_wake_supported",true);
            cJSON_AddBoolToObject(reply,"capture_idle",!state->capture_mode&&!state->wake.armed&&!ncp_busy()&&!ncp_guard());
            free(out);out=cJSON_PrintUnformatted(reply);
        }
        cJSON_Delete(reply);
    }
#ifdef ESP_PLATFORM
    xSemaphoreGive(runtime_lock);
#endif
    return out;
}
static as_port_result_t capture_claim(void *context,const as_wake_t *wake){
    npr_state_t *s=context;
    if(s->automatic.claimed||!na_wake_current(&s->automatic,wake,s->wake.detected_ms,s->wake.detected_ms+3000))return AS_PORT_REJECTED;
    s->automatic.claimed=true;return AS_PORT_OK;
}
static as_port_result_t capture_open(void *context,const as_wake_t *wake,int64_t end,as_dialog_ids_t *ids){
    npr_state_t *s=context;int64_t remaining=end-esp_timer_get_time()/1000;
    return s->automatic.claimed&&remaining>0&&ncp_prepare(wake,(unsigned)remaining,ids)?AS_PORT_OK:AS_PORT_REJECTED;
}
static as_port_result_t capture_status(void *context,const as_dialog_ids_t *ids,as_dialog_status_t *out){
    (void)context;return ncp_status(ids,out)?AS_PORT_OK:AS_PORT_REJECTED;
}
static as_port_result_t capture_once(void *context,const as_dialog_ids_t *ids){
    (void)context;return ncp_ready(ids)?AS_PORT_OK:AS_PORT_REJECTED;
}
static as_port_result_t capture_listen(void *context,const as_dialog_ids_t *ids,char next[33]){
    (void)context;return ncp_listen(ids,next)?AS_PORT_OK:AS_PORT_REJECTED;
}
static as_port_result_t capture_release(void *context,const as_dialog_ids_t *ids){
    npr_state_t *s=context;
    bool released=ncp_release(ids);if(released)s->wake.armed=false;
    return released?AS_PORT_OK:AS_PORT_UNKNOWN;
}
static char *auto_dispatch(const char *raw,bool info){
    if(!runtime_lock||xSemaphoreTake(runtime_lock,pdMS_TO_TICKS(2000))!=pdTRUE)return NULL;
    char *out=NULL;
    if(state&&state->capture_mode){
        out=info?na_capture_info(&state->automatic,raw,esp_timer_get_time()/1000):
            na_request(&state->automatic,raw,now_ms(state),esp_timer_get_time()/1000,ncp_busy(),ncp_guard());
    }
    xSemaphoreGive(runtime_lock);return out;
}
static char *auto_request(const char *raw){return auto_dispatch(raw,false);}
static char *capture_request(const char *raw){return auto_dispatch(raw,true);}
static char *media_request(const char *raw){
    cJSON *r=cJSON_Parse(raw);const char *op=r?text(r,"op"):NULL;
    bool valid=op&&(!strcmp(op,"media")||!strcmp(op,"media_status"));cJSON_Delete(r);
    return valid?auto_dispatch(raw,false):NULL;
}
static esp_err_t capture_pcm(httpd_req_t *request,const char *raw){
    char *reply=auto_request(raw);if(!reply)return ESP_FAIL;
    cJSON *r=cJSON_Parse(reply),*op=r?cJSON_GetObjectItemCaseSensitive(r,"op"):NULL;
    bool ok=cJSON_IsString(op)&&!strcmp(op->valuestring,"capture")&&cJSON_IsObject(cJSON_GetObjectItemCaseSensitive(r,"result"));
    cJSON_Delete(r);free(reply);
    return ok?ncp_pcm(request,&state->automatic.session.dialog):ESP_FAIL;
}
void npr_wake_detected(void){
#if defined(ESP_PLATFORM) && !defined(_WIN32)
    if(wake_queue){int64_t detected=esp_timer_get_time();xQueueSend(wake_queue,&detected,0);}
#endif
}
#ifdef _WIN32
bool npr_test_capture_tick(void){
    if(state->capture_mode&&capture_done(state,now_ms(state),esp_timer_get_time()/1000))capture_cleanup(state);
    return state->capture_mode;
}
char *npr_test_wake_event(int delay_ms){
    int64_t now=now_ms(state);
    char *event=nw_event(&state->wake,&state->routes,&state->identity,now-delay_ms,now);
    if(event)state->wake.published=true;
    return event;
}
#endif
#if defined(ESP_PLATFORM) && !defined(_WIN32)
static void wake_worker(void *context){
    (void)context;
    bool monitoring=false;
    for(;;){
        int64_t detected=0;bool received=xQueueReceive(wake_queue,&detected,pdMS_TO_TICKS(100))==pdTRUE;
        if(xSemaphoreTake(runtime_lock,pdMS_TO_TICKS(100))!=pdTRUE)continue;
        if(state->wake.armed)monitoring=true;
        if(!monitoring){xSemaphoreGive(runtime_lock);continue;}
        int64_t now=now_ms(state);char *event=NULL;
        if(received)event=nw_event(&state->wake,&state->routes,&state->identity,
            state->local_unix_ms+(detected-state->local_clock_us)/1000,now);
        if(event){state->wake.published=nbm_publish_wake(event);free(event);}
        bool scope_lost=now>=state->routes.admission_refresh_ms||now>=state->routes.admission_expires_ms;
        bool done=state->wake.submitted||!state->wake.armed||scope_lost;
        if(state->capture_mode){
            done=capture_done(state,now,esp_timer_get_time()/1000);
            if(done)capture_cleanup(state);
        }
        xSemaphoreGive(runtime_lock);
        if(done)monitoring=false;
    }
}
#endif
static int time_message(npr_state_t *s,char *out,size_t capacity,bool setting,int64_t utc){
    const nb_transcript_t *t=&s->binding.record.active;
    int n=snprintf(out,capacity,"%s|%s|%s|%u|%s|%s",
        setting?"FFTIME-SET-1":"FFTIME-CHALLENGE-1",s->device_id,t->host_id,
        (unsigned)t->binding_epoch,t->digest,s->time_nonce);
    if(n<0||(size_t)n>=capacity)return -1;
    if(setting){int m=snprintf(out+n,capacity-(size_t)n,"|%lld",(long long)utc);
        if(m<0||(size_t)m>=capacity-(size_t)n)return -1;
        n+=m;}
    return n;
}
static const char *time_challenge(npr_state_t *s,const cJSON *r,cJSON *out,bool network){
    if(!keys(r,network?"op host_certificate boot_id signature":"op host_certificate"))return "NET_TIME_REQUEST_INVALID";
    if(s->local_time_authenticated||s->https.handle||!nb_current(&s->binding,&s->binding.record.active))
        return "NET_TIME_RECOVERY_NOT_AVAILABLE";
    if(s->time_challenge_used)return "NET_TIME_CHALLENGE_USED";
    if(!s->identity_nvs.opened){
        if(network||nvi_nvs_open(&s->identity_nvs,&s->identity,s->device_id,s->tls_name,false)!=NVI_OK)
            return "NET_TLS_IDENTITY_UNAVAILABLE";
    }
    const nb_transcript_t *t=&s->binding.record.active;
    if(strcmp(s->identity.spki_sha256,t->device_key))return "NET_TLS_BINDING_MISMATCH";
    unsigned char authorization[80];int authorization_length=0,message_length=0;char authorization_message[256];
    if(network){
        const char *boot=text(r,"boot_id");
        if(!boot||strcmp(boot,s->boot_id))return "NET_TIME_BOOT_CHANGED";
        authorization_length=decode(text(r,"signature"),authorization,sizeof(authorization));
        message_length=snprintf(authorization_message,sizeof(authorization_message),"FFTIME-OPEN-1|%s|%s|%u|%s|%s",
            s->device_id,t->host_id,(unsigned)t->binding_epoch,t->digest,s->boot_id);
        if(authorization_length<1||message_length<1||(size_t)message_length>=sizeof(authorization_message))return "NET_TIME_HOST_REJECTED";
    }
    int n=decode(text(r,"host_certificate"),s->time_host_certificate,sizeof(s->time_host_certificate));
    if(n<1||nvi_verify_bound_host(&s->identity,t->host_id,t->host_key,
            s->time_host_certificate,(size_t)n,network?(unsigned char *)authorization_message:NULL,
            (size_t)message_length,network?authorization:NULL,(size_t)authorization_length,0)!=NVI_OK)return "NET_TIME_HOST_REJECTED";
    s->time_host_length=(size_t)n;s->time_challenge_used=true;
    unsigned char nonce[16],signature[80];char message[256];size_t written=0;esp_fill_random(nonce,sizeof(nonce));
    for(size_t i=0;i<sizeof(nonce);i++)sprintf(s->time_nonce+2*i,"%02x",nonce[i]);
    n=time_message(s,message,sizeof(message),false,0);
    if(n<1||nvi_sign_bootstrap(&s->identity,(unsigned char *)message,(size_t)n,signature,sizeof(signature),&written)!=NVI_OK)
        return "NET_TIME_CHALLENGE_FAILED";
    s->time_deadline_us=esp_timer_get_time()+10000000;s->time_challenge_pending=true;
    cJSON_AddStringToObject(out,"device_id",s->device_id);cJSON_AddStringToObject(out,"host_id",t->host_id);
    cJSON_AddStringToObject(out,"nonce",s->time_nonce);cJSON_AddStringToObject(out,"transcript_sha256",t->digest);
    cJSON_AddNumberToObject(out,"binding_epoch",t->binding_epoch);
    add_hex(out,"device_certificate",s->identity.certificate_der,s->identity.certificate_length);
    add_hex(out,"signature",signature,written);return NULL;
}
static const char *time_restore(npr_state_t *s,const cJSON *r,bool network){
    int64_t received_us=esp_timer_get_time();
    if(!keys(r,"op nonce unix_ms signature"))return "NET_TIME_REQUEST_INVALID";
    if(!s->time_challenge_pending)return "NET_TIME_CHALLENGE_REQUIRED";
    /* An unauthenticated LAN sender cannot consume the bound host's challenge. */
    if(!network)s->time_challenge_pending=false;
    if(esp_timer_get_time()>=s->time_deadline_us)return "NET_TIME_CHALLENGE_EXPIRED";
    const char *nonce=text(r,"nonce");int64_t utc=integer(r,"unix_ms",1735689600000LL,4102444800000LL);
    if(!nonce||strcmp(nonce,s->time_nonce)||utc<0)return "NET_TIME_REQUEST_INVALID";
    if(!nb_current(&s->binding,&s->binding.record.active)||s->local_time_authenticated||s->https.handle)
        return "NET_TIME_RECOVERY_NOT_AVAILABLE";
    unsigned char signature[80];char message[256];int n=decode(text(r,"signature"),signature,sizeof(signature));
    int m=time_message(s,message,sizeof(message),true,utc);const nb_transcript_t *t=&s->binding.record.active;
    if(n<1||m<1||nvi_verify_bound_host(&s->identity,t->host_id,t->host_key,s->time_host_certificate,
        s->time_host_length,(unsigned char *)message,(size_t)m,signature,(size_t)n,utc/1000)!=NVI_OK)
        return "NET_TIME_SIGNATURE_REJECTED";
    s->time_challenge_pending=false;
    if(nvi_activate(&s->identity,utc/1000)!=NVI_OK)return "NET_TLS_IDENTITY_UNAVAILABLE";
    struct timeval time={.tv_sec=(time_t)(utc/1000),.tv_usec=(suseconds_t)((utc%1000)*1000)};
    if(settimeofday(&time,NULL)!=0)return "NET_LOCAL_TIME_FAILED";
    /* Signature/identity activation time belongs to the authenticated clock too. */
    s->local_unix_ms=utc;s->local_clock_us=received_us;s->local_time_authenticated=true;s->signed_time=true;
    return resume(s,network);
}
static int certificate_message(npr_state_t *s,char *out,size_t capacity,const char *operation,int64_t utc,const char *digest){
    const nb_transcript_t *t=&s->binding.record.active;
    int n=snprintf(out,capacity,"FFCERT-%s-1|%s|%s|%u|%s|%s",operation,s->device_id,t->host_id,
        (unsigned)t->binding_epoch,t->digest,s->boot_id);
    if(n<0||(size_t)n>=capacity)return -1;
    if(strcmp(operation,"OPEN")){
        int m=snprintf(out+n,capacity-(size_t)n,"|%s",s->certificate_nonce);
        if(m<0||(size_t)m>=capacity-(size_t)n)return -1;
        n+=m;
    }
    if(digest){int m=snprintf(out+n,capacity-(size_t)n,"|%lld|%s",(long long)utc,digest);
        if(m<0||(size_t)m>=capacity-(size_t)n)return -1;
        n+=m;}
    return n;
}
static const char *certificate_challenge(npr_state_t *s,const cJSON *r,cJSON *out){
    if(!keys(r,"op boot_id host_certificate signature")||!text(r,"boot_id")||strcmp(text(r,"boot_id"),s->boot_id))
        return "NET_CERTIFICATE_REQUEST_INVALID";
    if(s->certificate_used||!nb_current(&s->binding,&s->binding.record.active)||!s->identity.enrolled)
        return "NET_CERTIFICATE_RENEWAL_NOT_AVAILABLE";
    unsigned char signature[80];char message[512];
    int length=decode(text(r,"host_certificate"),s->certificate_host,sizeof(s->certificate_host));
    int sn=decode(text(r,"signature"),signature,sizeof(signature));
    int mn=certificate_message(s,message,sizeof(message),"OPEN",0,NULL);
    const nb_transcript_t *t=&s->binding.record.active;
    if(length<1||sn<1||mn<1||strcmp(s->identity.spki_sha256,t->device_key)||
            nvi_verify_bound_host(&s->identity,t->host_id,t->host_key,s->certificate_host,(size_t)length,
                (unsigned char *)message,(size_t)mn,signature,(size_t)sn,0)!=NVI_OK)
        return "NET_CERTIFICATE_HOST_REJECTED";
    s->certificate_host_length=(size_t)length;unsigned char nonce[16];esp_fill_random(nonce,sizeof(nonce));
    for(size_t i=0;i<sizeof(nonce);i++)sprintf(s->certificate_nonce+2*i,"%02x",nonce[i]);
    mn=certificate_message(s,message,sizeof(message),"CHALLENGE",0,NULL);size_t written=0;
    if(mn<1||nvi_sign_bootstrap(&s->identity,(unsigned char *)message,(size_t)mn,signature,sizeof(signature),&written)!=NVI_OK)
        return "NET_CERTIFICATE_CHALLENGE_FAILED";
    s->certificate_used=true;s->certificate_pending=true;s->certificate_deadline_us=esp_timer_get_time()+10000000;
    cJSON_AddStringToObject(out,"device_id",s->device_id);cJSON_AddStringToObject(out,"host_id",t->host_id);
    cJSON_AddNumberToObject(out,"binding_epoch",t->binding_epoch);cJSON_AddStringToObject(out,"transcript_sha256",t->digest);
    cJSON_AddStringToObject(out,"boot_id",s->boot_id);cJSON_AddStringToObject(out,"nonce",s->certificate_nonce);
    add_hex(out,"device_certificate",s->identity.certificate_der,s->identity.certificate_length);
    add_hex(out,"signature",signature,written);return NULL;
}
typedef struct {npr_state_t *state;const unsigned char *cert;size_t length;int64_t utc;char pin[65];nvi_result_t result;SemaphoreHandle_t done;} certificate_job_t;
static void save_certificate(void *context){
    certificate_job_t *job=context;nvi_context_t *identity=&job->state->identity;
    job->result=nvi_install(identity,job->cert,job->length,identity->authority_der,identity->authority_length,job->pin,job->utc/1000);
}
#if !CONFIG_FERROFLUID_WIFI_ENABLED || !CONFIG_FERROFLUID_PROVISIONING_ENABLED
static void save_certificate_task(void *context){
    certificate_job_t *job=context;
    save_certificate(job);
    xSemaphoreGive(job->done);vTaskDeleteWithCaps(NULL);
}
#endif
static const char *certificate_install(npr_state_t *s,const cJSON *r,cJSON *out){
    int64_t received_us=esp_timer_get_time();
    if(!keys(r,"op boot_id nonce unix_ms certificate signature")||!text(r,"boot_id")||strcmp(text(r,"boot_id"),s->boot_id)||
            !text(r,"nonce")||strcmp(text(r,"nonce"),s->certificate_nonce))return "NET_CERTIFICATE_REQUEST_INVALID";
    if(!s->certificate_pending||esp_timer_get_time()>=s->certificate_deadline_us||
            !nb_current(&s->binding,&s->binding.record.active))return "NET_CERTIFICATE_CHALLENGE_REQUIRED";
    unsigned char *cert=heap_caps_malloc(NVI_CERT_LIMIT,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!cert)return "NET_LOCAL_ALLOCATION_FAILED";
    unsigned char signature[80],hash[32];char digest[65],message[512];
    int cn=decode(text(r,"certificate"),cert,NVI_CERT_LIMIT),sn=decode(text(r,"signature"),signature,sizeof(signature));
    int64_t utc=integer(r,"unix_ms",1735689600000LL,4102444799000LL);const char *error="NET_CERTIFICATE_HOST_REJECTED";
    if(cn<1||sn<1||utc<0||nb_route_sha256(cert,(size_t)cn,hash))goto done;
    for(size_t i=0;i<32;i++)sprintf(digest+2*i,"%02x",hash[i]);
    int mn=certificate_message(s,message,sizeof(message),"INSTALL",utc,digest);
    const nb_transcript_t *t=&s->binding.record.active;
    if(mn<1||nvi_verify_bound_host(&s->identity,t->host_id,t->host_key,s->certificate_host,s->certificate_host_length,
            (unsigned char *)message,(size_t)mn,signature,(size_t)sn,utc/1000)!=NVI_OK)goto done;
    s->certificate_pending=false;
    certificate_job_t job={.state=s,.cert=cert,.length=(size_t)cn,.utc=utc,.result=NVI_UNKNOWN};
    if(nb_route_sha256(s->identity.authority_der,s->identity.authority_length,hash))goto done;
    for(size_t i=0;i<32;i++)sprintf(job.pin+2*i,"%02x",hash[i]);
    if(s->https.handle&&nb_https_stop(&s->https)!=ESP_OK){error="NET_TLS_STOP_UNKNOWN";goto done;}
#if CONFIG_FERROFLUID_WIFI_ENABLED && CONFIG_FERROFLUID_PROVISIONING_ENABLED
    if(wifi_provision_run_storage_job(save_certificate,&job)!=ESP_OK){error="NET_LOCAL_ALLOCATION_FAILED";goto done;}
#else
    job.done=xSemaphoreCreateBinary();if(!job.done){error="NET_LOCAL_ALLOCATION_FAILED";goto done;}
    /* Flash requires an internal task stack, never the bootstrap PSRAM stack. */
    if(xTaskCreateWithCaps(save_certificate_task,"ff_cert_save",6144,&job,5,NULL,MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT)!=pdPASS){
        vSemaphoreDelete(job.done);error="NET_LOCAL_ALLOCATION_FAILED";goto done;
    }
    xSemaphoreTake(job.done,portMAX_DELAY);vSemaphoreDelete(job.done);
#endif
    if(job.result!=NVI_OK){error="NET_CERTIFICATE_INSTALL_UNKNOWN";goto done;}
    s->local_unix_ms=utc;s->local_clock_us=received_us;s->local_time_authenticated=true;s->signed_time=true;
    error=resume(s,true);if(error)goto done;
    cJSON_AddStringToObject(out,"certificate_sha256",digest);cJSON_AddNumberToObject(out,"binding_epoch",t->binding_epoch);
    cJSON_AddBoolToObject(out,"binding_preserved",true);
done:free(cert);return error;
}
static cJSON *parse(const char *raw){
    size_t n=strlen(raw);if(!n||n>NPR_CONSOLE_BYTES)return NULL;
    unsigned depth=0;bool quoted=false;
    for(size_t i=0;i<n;i++){
        unsigned char c=(unsigned char)raw[i];
        if(c<32||c=='\\'||c>126)return NULL;
        if(c=='"')quoted=!quoted;
        if(!quoted&&(c=='{'||c=='[')){if(++depth>8)return NULL;}
        if(!quoted&&(c=='}'||c==']')){if(!depth)return NULL;--depth;}
    }
    if(depth||quoted)return NULL;
    const char *end=NULL;cJSON *r=cJSON_ParseWithLengthOpts(raw,n+1,&end,1);
    if(!cJSON_IsObject(r)){cJSON_Delete(r);return NULL;}return r;
}
static bool keys(const cJSON *r,const char *names){
    size_t expected=1;for(const char *c=names;*c;c++)if(*c==' ')expected++;
    size_t count=0;for(const cJSON *a=r->child;a;a=a->next){count++;bool found=false;size_t n=strlen(a->string);
        for(const char *p=names;*p;){const char *end=strchr(p,' ');size_t length=end?(size_t)(end-p):strlen(p);if(length==n&&!memcmp(p,a->string,n))found=true;p=end?end+1:p+length;}
        if(!found)return false;
        for(const cJSON *b=a->next;b;b=b->next)if(!strcmp(a->string,b->string))return false;
    }return count==expected;
}
static const char *text(const cJSON *r,const char *key){const cJSON *v=cJSON_GetObjectItemCaseSensitive(r,key);return cJSON_IsString(v)?v->valuestring:NULL;}
static bool hex(const char *raw,size_t n){return raw&&strlen(raw)==n&&strspn(raw,"0123456789abcdef")==n;}
static int decode(const char *raw,unsigned char *out,size_t cap){
    if(!raw)return -1;
    size_t n=strlen(raw);if(n%2||n/2>cap||strspn(raw,"0123456789abcdef")!=n)return -1;
    for(size_t i=0;i<n/2;i++){unsigned value;if(sscanf(raw+2*i,"%2x",&value)!=1)return -1;out[i]=(unsigned char)value;}return (int)(n/2);
}
static void add_hex(cJSON *out,const char *key,const unsigned char *raw,size_t n){
    char *encoded=malloc(n*2+1);if(!encoded)return;for(size_t i=0;i<n;i++)sprintf(encoded+2*i,"%02x",raw[i]);cJSON_AddStringToObject(out,key,encoded);free(encoded);
}
static int64_t integer(const cJSON *r,const char *key,int64_t low,int64_t high){
    const cJSON *v=cJSON_GetObjectItemCaseSensitive(r,key);if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||v->valuedouble<(double)low||v->valuedouble>(double)high)return -1;
    int64_t value=(int64_t)v->valuedouble;return (double)value==v->valuedouble?value:-1;
}
