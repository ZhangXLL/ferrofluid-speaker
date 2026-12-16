#include "network_auto_session.h"
#include <string.h>
#include "cJSON.h"
#include <stdlib.h>
#include "network_capture_preview.h"
#include "mbedtls/base64.h"

static bool binding(void *context){
    na_state_t *s=context;nb_routes_t *r=s->routes;int64_t now=r->now_ms(r->context);
    return nb_current(r->store,&r->store->record.active)&&now<r->admission_refresh_ms&&
        now<r->admission_expires_ms&&!strcmp(s->wake->admission_id,r->admission_id);
}
bool na_wake_current(na_state_t *s,const as_wake_t *w,int64_t issued,int64_t expires){
    const nw_state_t *n=s->wake;
    return binding(s)&&n->submitted&&n->published&&!strcmp(w->boot_id,s->routes->boot_id)&&
        !strcmp(w->wake_id,n->wake_id)&&!strcmp(w->host_id,s->routes->host_id)&&
        !strcmp(w->endpoint_key,n->endpoint_key)&&w->sequence==n->sequence&&
        issued==n->detected_ms&&expires==issued+3000;
}
static bool verify(void *context,const as_wake_t *w,int64_t issued,int64_t expires){
    return na_wake_current(context,w,issued,expires);
}
void na_init(na_state_t *s,nb_routes_t *routes,nw_state_t *wake,const as_ports_t *ports,playback_group_t *media){
    memset(s,0,sizeof(*s));s->routes=routes;s->wake=wake;
    as_init(&s->session,routes->boot_id,true,ports,media);
    s->codec=(as_json_t){.session=&s->session,.device_id=routes->store->record.active.device_id,
        .host_id=routes->host_id,.binding_current=binding,.verify_wake=verify,.context=s,
        .media_answer_begin=ncp_answer_begin,.media_answer_append=ncp_answer_append,.media_update=ncp_media_update,.media_speak=ncp_media_speak,.media_cancel=ncp_media_cancel,
        .media_busy=ncp_busy,.media_guard=ncp_guard,.device_request=ncp_device};
}
char *na_request(na_state_t *s,const char *raw,int64_t wall,int64_t monotonic,bool busy,bool guard){
    return as_json_request(&s->codec,raw,true,wall,monotonic,busy,guard);
}
char *na_capture_info(na_state_t *s,const char *raw,int64_t now){
    /* The existing codec validates the complete lease scope before metadata. */
    char *reply=na_request(s,raw,s->routes->now_ms(s->routes->context),now,ncp_busy(),ncp_guard());
    if(!reply)return NULL;
    cJSON *r=cJSON_Parse(reply),*op=cJSON_GetObjectItemCaseSensitive(r,"op");
    cJSON *result=cJSON_GetObjectItemCaseSensitive(r,"result");
    if(cJSON_IsString(op)&&!strcmp(op->valuestring,"status")&&cJSON_IsObject(result)){
        ncp_capture_info_t info;
        if(ncp_info(&s->session.dialog,&info)){
            cJSON_AddStringToObject(result,"capture_state",info.phase);
            cJSON_AddStringToObject(result,"capture_reason",info.reason);
            cJSON_AddNumberToObject(result,"pcm_bytes",(double)info.bytes);
            if(info.speech)cJSON_AddNumberToObject(result,"pcm_preview_limit",NCP_PREVIEW_BYTES);
            cJSON *query=cJSON_Parse(raw),*offset=cJSON_GetObjectItemCaseSensitive(query,"pcm_offset");
            if(cJSON_IsNumber(offset)&&(!strcmp(info.phase,"armed")||!strcmp(info.phase,"prompt")||
                                       !strcmp(info.phase,"recording")||!strcmp(info.phase,"ready"))){
                uint8_t *pcm=malloc(NCP_PREVIEW_BYTES);
                size_t bytes=0,encoded=0,capacity=4*((NCP_PREVIEW_BYTES+2)/3)+1;
                unsigned char *audio=malloc(capacity);
                bool ok=pcm&&audio&&ncp_preview(&s->session.dialog,(size_t)offset->valuedouble,pcm,&bytes)&&
                    !mbedtls_base64_encode(audio,capacity,&encoded,pcm,bytes);
                if(ok){
                    /* Recording can grow between info and the locked copy. */
                    if(offset->valuedouble+bytes>info.bytes)
                        cJSON_SetNumberValue(cJSON_GetObjectItemCaseSensitive(result,"pcm_bytes"),offset->valuedouble+bytes);
                    audio[encoded]=0;cJSON_AddNumberToObject(result,"pcm_offset",offset->valuedouble);
                    cJSON_AddStringToObject(result,"pcm_preview",(const char *)audio);}
                else{cJSON_DeleteItemFromObjectCaseSensitive(r,"result");
                    cJSON_AddStringToObject(r,"error","auto_capture_preview_unavailable");}
                if(pcm)memset(pcm,0,NCP_PREVIEW_BYTES);
                if(audio)memset(audio,0,capacity);
                free(pcm);free(audio);
            }
            cJSON_Delete(query);
        }
    }
    free(reply);reply=cJSON_PrintUnformatted(r);cJSON_Delete(r);return reply;
}
