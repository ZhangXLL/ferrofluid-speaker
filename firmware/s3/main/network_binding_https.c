#include "network_binding_https.h"
#include "mbedtls/pk.h"
#include "mbedtls/ssl.h"
#include "esp_heap_caps.h"
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <time.h>

#if !defined(CONFIG_ESP_HTTPS_SERVER_CERT_SELECT_HOOK) || !defined(CONFIG_ESP_TLS_SERVER_CERT_SELECT_HOOK)
#error "Bound HTTPS requires the per-handshake trusted clock hook"
#endif

static nb_https_t *listener;
static int select_certificate(mbedtls_ssl_context *);
static int verify_clock(void *,mbedtls_x509_crt *,int,uint32_t *);
static int compare_time(const mbedtls_x509_time *,const struct tm *);
static void connected(esp_https_server_user_cb_arg_t *);
static esp_err_t current(httpd_req_t *);
static esp_err_t broker(httpd_req_t *);
static void borrowed_context(void *context){(void)context;}

esp_err_t nb_https_start(nb_https_t *server,nb_routes_t *routes,const char *cert,const char *key,const char *ca,uint16_t port){
    if(!server||!routes||!routes->now_ms||!cert||!key||!ca||!port||listener||!nb_current(routes->store,&routes->store->record.active))
        return ESP_ERR_INVALID_STATE;
    httpd_ssl_config_t config=HTTPD_SSL_CONFIG_DEFAULT();
    config.servercert=(const uint8_t *)cert;config.servercert_len=strlen(cert)+1;
    config.prvtkey_pem=(const uint8_t *)key;config.prvtkey_len=strlen(key)+1;
    config.cacert_pem=(const uint8_t *)ca;config.cacert_len=strlen(ca)+1;
    config.port_secure=port;config.transport_mode=HTTPD_SSL_TRANSPORT_SECURE;
    config.tls_version=ESP_TLS_VER_TLS_1_2;config.tls_handshake_timeout_ms=5000;
    config.httpd.max_open_sockets=1;config.httpd.max_uri_handlers=12;
    config.httpd.recv_wait_timeout=2;config.httpd.send_wait_timeout=2;
    config.httpd.stack_size=16384;config.user_cb=connected;
    config.cert_select_cb=select_certificate;
    config.httpd.task_caps=MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT;
#ifdef CONFIG_ESP_TLS_SERVER_MIN_AUTH_MODE_OPTIONAL
    config.client_cert_authmode_optional=false;
#endif
    server->routes=routes;server->handle=NULL;listener=server;
    esp_err_t result=httpd_ssl_start(&server->handle,&config);
    if(result!=ESP_OK){listener=NULL;return result;}
    httpd_uri_t route={.uri="/api/network/current",.method=HTTP_POST,.handler=current,.user_ctx=server};
    result=httpd_register_uri_handler(server->handle,&route);
    if(result==ESP_OK){route.uri="/api/network/admission";route.user_ctx=server;
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/network/broker";route.handler=broker;
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/network/wake-observation";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/auto-session";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/auto-session/status";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/network/capture";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/network/capture/pcm";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/dialog/media";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/dialog/media/status";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/network/manual-ir";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result==ESP_OK){route.uri="/api/network/fluid";
        result=httpd_register_uri_handler(server->handle,&route);}
    if(result!=ESP_OK)nb_https_stop(server);
    return result;
}
esp_err_t nb_https_stop(nb_https_t *server){
    if(!server||server!=listener||!server->handle)return ESP_ERR_INVALID_STATE;
    esp_err_t result=httpd_ssl_stop(server->handle);
    if(result==ESP_OK){server->handle=NULL;listener=NULL;}return result;
}
static int select_certificate(mbedtls_ssl_context *ssl){
    if(!listener||!nb_current(listener->routes->store,&listener->routes->store->record.active))
        return MBEDTLS_ERR_X509_CERT_VERIFY_FAILED;
    mbedtls_ssl_set_verify(ssl,verify_clock,listener->routes);return 0;
}
static int verify_clock(void *context,mbedtls_x509_crt *crt,int depth,uint32_t *flags){
    (void)depth;nb_routes_t *routes=context;
    int64_t seconds=routes->now_ms(routes->context)/1000;
    time_t raw=(time_t)seconds;struct tm utc;
    if(seconds<1704067200LL||(int64_t)raw!=seconds){
        *flags|=MBEDTLS_X509_BADCERT_OTHER;return 0;
    }
#ifdef _WIN32
    if(gmtime_s(&utc,&raw)!=0){
#else
    if(!gmtime_r(&raw,&utc)){
#endif
        *flags|=MBEDTLS_X509_BADCERT_OTHER;return 0;
    }
    /* Replace only system-clock date flags, on this listener's peer chain. */
    *flags&=~(MBEDTLS_X509_BADCERT_EXPIRED|MBEDTLS_X509_BADCERT_FUTURE);
    if(compare_time(&crt->valid_from,&utc)>0)*flags|=MBEDTLS_X509_BADCERT_FUTURE;
    if(compare_time(&crt->valid_to,&utc)<=0)*flags|=MBEDTLS_X509_BADCERT_EXPIRED;
    return 0;
}
static int compare_time(const mbedtls_x509_time *value,const struct tm *utc){
    int a[]={value->year,value->mon,value->day,value->hour,value->min,value->sec};
    int b[]={utc->tm_year+1900,utc->tm_mon+1,utc->tm_mday,utc->tm_hour,utc->tm_min,utc->tm_sec};
    for(size_t i=0;i<6;i++)if(a[i]!=b[i])return a[i]<b[i]?-1:1;
    return 0;
}
bool nb_https_peer_matches(const mbedtls_x509_crt *peer,const nb_routes_t *routes){
    if(!peer)return false;
    unsigned char der[1024],digest[32];
    int count=mbedtls_pk_write_pubkey_der(&peer->pk,der,sizeof(der));
    if(count<1||nb_route_sha256(der+sizeof(der)-(size_t)count,(size_t)count,digest))return false;
    static const char chars[]="0123456789abcdef";char pin[65]={0},uri[64];
    for(size_t i=0;i<32;++i){pin[i*2]=chars[digest[i]>>4];pin[i*2+1]=chars[digest[i]&15];}
    if(strcmp(pin,routes->host_key))return false;
    int length=snprintf(uri,sizeof(uri),"urn:ferrofluid:host:%s",routes->host_id);
    for(const mbedtls_x509_sequence *san=&peer->subject_alt_names;san;san=san->next){
        if((san->buf.tag&31)==MBEDTLS_X509_SAN_UNIFORM_RESOURCE_IDENTIFIER&&san->buf.len==(size_t)length&&
           !memcmp(san->buf.p,uri,(size_t)length))return true;
    }
    return false;
}
static void connected(esp_https_server_user_cb_arg_t *event){
    if(event->user_cb_state!=HTTPD_SSL_USER_CB_SESS_CREATE||!listener)return;
    mbedtls_ssl_context *ssl=esp_tls_get_ssl_context(event->tls);int fd=-1;
    if(!ssl||mbedtls_ssl_get_verify_result(ssl)!=0||
       !nb_https_peer_matches(mbedtls_ssl_get_peer_cert(ssl),listener->routes)||
       esp_tls_get_conn_sockfd(event->tls,&fd)!=ESP_OK)return;
    /* HTTPD owns the transport TLS context; only a separate application marker is stored. */
    httpd_sess_set_ctx(listener->handle,fd,listener,borrowed_context);
}
static esp_err_t current(httpd_req_t *request){
    nb_https_t *server=request->user_ctx;int fd=httpd_req_to_sockfd(request);
    if(httpd_sess_get_ctx(request->handle,fd)!=server)
        return httpd_resp_send_err(request,HTTPD_403_FORBIDDEN,"binding identity required");
    if(request->content_len<2||request->content_len>2048)
        return httpd_resp_send_err(request,HTTPD_400_BAD_REQUEST,"invalid current request length");
    size_t count=(size_t)request->content_len,at=1;
    uint8_t *input=heap_caps_malloc(count+1,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    char *output=heap_caps_malloc(NB_ROUTE_MAX_BYTES+1,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!input||!output){free(input);free(output);return ESP_ERR_NO_MEM;}
    input[0]=!strcmp(request->uri,"/api/network/admission")?'A':'U';int64_t end=server->routes->now_ms(server->routes->context)+2000;
    while(at<=count){int n=httpd_req_recv(request,(char *)input+at,count+1-at);
        if(n<=0||server->routes->now_ms(server->routes->context)>=end){free(input);free(output);return ESP_FAIL;}
        at+=(size_t)n;}
    size_t written=0;nb_result_t result=nb_routes_dispatch(server->routes,NB_ROUTE_MTLS,server->routes->session_id,
        input,count+1,output,NB_ROUTE_MAX_BYTES+1,&written);
    free(input);httpd_resp_set_type(request,"application/json");httpd_resp_set_hdr(request,"Cache-Control","no-store");
    if(result!=NB_OK)httpd_resp_set_status(request,result==NB_UNKNOWN?"503 Service Unavailable":"403 Forbidden");
    esp_err_t sent=written?httpd_resp_send(request,output,(ssize_t)written):ESP_FAIL;free(output);return sent;
}
static esp_err_t broker(httpd_req_t *request){
    nb_https_t *server=request->user_ctx;int fd=httpd_req_to_sockfd(request);
    bool wake=!strcmp(request->uri,"/api/network/wake-observation");
    bool automatic=!strcmp(request->uri,"/api/auto-session")||!strcmp(request->uri,"/api/auto-session/status");
    bool capture=!strcmp(request->uri,"/api/network/capture");
    bool pcm=!strcmp(request->uri,"/api/network/capture/pcm");
    bool media=!strcmp(request->uri,"/api/dialog/media")||!strcmp(request->uri,"/api/dialog/media/status");
    bool manual=!strcmp(request->uri,"/api/network/manual-ir");
    bool fluid=!strcmp(request->uri,"/api/network/fluid");
    char *(*dispatch)(const char *)=fluid?server->fluid_request:wake?server->wake_request:automatic?server->auto_request:
        capture?server->capture_request:media?server->media_request:manual?server->manual_ir_request:server->broker_request;
    if(httpd_sess_get_ctx(request->handle,fd)!=server||(pcm?!server->capture_pcm:!dispatch)||
       !nb_current(server->routes->store,&server->routes->store->record.active))
        return httpd_resp_send_err(request,HTTPD_403_FORBIDDEN,"binding identity required");
    if(request->content_len<2||request->content_len>8192)
        return httpd_resp_send_err(request,HTTPD_400_BAD_REQUEST,"invalid broker request length");
    size_t size=(size_t)request->content_len,at=0;
    char *input=heap_caps_malloc(size+1,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);if(!input)return ESP_ERR_NO_MEM;
    int64_t end=server->routes->now_ms(server->routes->context)+2000;
    while(at<size){int n=httpd_req_recv(request,input+at,size-at);
        if(n<=0||server->routes->now_ms(server->routes->context)>=end){memset(input,0,size);free(input);return ESP_FAIL;}at+=(size_t)n;}
    input[size]=0;
    if(pcm){esp_err_t result=memchr(input,0,size)?ESP_FAIL:server->capture_pcm(request,input);
        memset(input,0,size);free(input);return result;}
    char *output=memchr(input,0,size)?NULL:dispatch(input);
    memset(input,0,size);free(input);if(!output)return ESP_FAIL;
    httpd_resp_set_type(request,"application/json");httpd_resp_set_hdr(request,"Cache-Control","no-store");
    esp_err_t sent=httpd_resp_send(request,output,(ssize_t)strlen(output));free(output);return sent;
}
