#include "network_wake.h"
#include "cJSON.h"
#include "esp_random.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *text(const cJSON *r,const char *key){
    const cJSON *v=cJSON_GetObjectItemCaseSensitive(r,key);return cJSON_IsString(v)?v->valuestring:NULL;
}
static bool hex(const char *v,size_t n){
    if(!v||strlen(v)!=n)return false;
    for(size_t i=0;i<n;i++)if(!((v[i]>='0'&&v[i]<='9')||(v[i]>='a'&&v[i]<='f')))return false;
    return true;
}
static bool number(const cJSON *r,const char *key,int64_t low,int64_t high,int64_t *out){
    const cJSON *v=cJSON_GetObjectItemCaseSensitive(r,key);
    if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||floor(v->valuedouble)!=v->valuedouble||
       v->valuedouble<low||v->valuedouble>high)return false;
    *out=(int64_t)v->valuedouble;return true;
}
static bool keys(const cJSON *r){
    static const char *names[]={"schema","op","host_id","device_id","binding_epoch","transcript_sha256",
        "boot_id","admission_id","endpoint_key","issued_ms","expires_ms"};
    if(!cJSON_IsObject(r)||cJSON_GetArraySize(r)!=11)return false;
    for(const cJSON *v=r->child;v;v=v->next){
        bool known=false;if(!v->string)return false;
        for(unsigned i=0;i<11;i++)if(!strcmp(v->string,names[i]))known=true;
        if(!known)return false;
        for(const cJSON *b=v->next;b;b=b->next)if(!strcmp(v->string,b->string))return false;
    }return true;
}
static bool current(const nw_state_t *s,const nb_routes_t *r,int64_t now){
    return nb_current(r->store,&r->store->record.active)&&s->epoch==r->store->record.epoch&&
        !strcmp(s->digest,r->store->record.active.digest)&&!strcmp(s->admission_id,r->admission_id)&&
        now<r->admission_expires_ms&&now<r->admission_refresh_ms;
}
static void encoded(cJSON *out,const char *key,const unsigned char *v,size_t n){
    char *value=malloc(n*2+1);if(!value)return;
    for(size_t i=0;i<n;i++)sprintf(value+2*i,"%02x",v[i]);
    cJSON_AddStringToObject(out,key,value);free(value);
}
char *nw_request(nw_state_t *s,const char *raw,nb_routes_t *r,int64_t now){
    cJSON *q=NULL,*out=cJSON_CreateObject();const char *error="NET_WAKE_REQUEST_INVALID";
    if(!raw||strlen(raw)>2048)goto done;
    q=cJSON_ParseWithLengthOpts(raw,strlen(raw)+1,NULL,1);if(!keys(q))goto done;
    const char *op=text(q,"op"),*host=text(q,"host_id"),*device=text(q,"device_id");
    const char *digest=text(q,"transcript_sha256"),*boot=text(q,"boot_id"),*admission=text(q,"admission_id");
    const char *endpoint=text(q,"endpoint_key");int64_t schema,epoch,issued,expires;
    if(!op||(strcmp(op,"arm")&&strcmp(op,"arm_capture")&&strcmp(op,"status")&&strcmp(op,"stop"))||
       !hex(host,32)||!hex(device,12)||!hex(digest,64)||!hex(boot,32)||!hex(admission,32)||!hex(endpoint,64)||
       !number(q,"schema",1,1,&schema)||!number(q,"binding_epoch",1,UINT32_MAX,&epoch)||
       !number(q,"issued_ms",1704067200000LL,4102444800000LL,&issued)||
       !number(q,"expires_ms",issued+1,issued+10000,&expires))goto done;
    const nb_transcript_t *t=&r->store->record.active;error="NET_WAKE_SCOPE_NOT_CURRENT";
    if(!nb_current(r->store,t)||strcmp(host,t->host_id)||strcmp(device,t->device_id)||strcmp(digest,t->digest)||
       epoch!=t->binding_epoch||strcmp(boot,r->boot_id)||strcmp(admission,r->admission_id)||
       now<issued||now>=expires||now>=r->admission_expires_ms||now>=r->admission_refresh_ms)goto done;
    if(!strcmp(op,"arm")||!strcmp(op,"arm_capture")){
        error="NET_WAKE_OBSERVATION_ALREADY_USED";if(s->used||s->sequence==INT32_MAX)goto done;
        s->used=s->armed=true;s->epoch=t->binding_epoch;
        s->armed_ms=now;
        s->capture=!strcmp(op,"arm_capture");
        memcpy(s->digest,digest,65);memcpy(s->endpoint_key,endpoint,65);memcpy(s->admission_id,admission,33);
    }
    if(!strcmp(op,"stop"))s->armed=false;
    error=NULL;
    cJSON_AddNumberToObject(out,"schema",1);cJSON_AddStringToObject(out,"op",op);
    cJSON_AddStringToObject(out,"device_id",t->device_id);cJSON_AddStringToObject(out,"host_id",t->host_id);
    cJSON_AddNumberToObject(out,"binding_epoch",t->binding_epoch);cJSON_AddStringToObject(out,"transcript_sha256",t->digest);
    cJSON_AddStringToObject(out,"boot_id",r->boot_id);cJSON_AddStringToObject(out,"admission_id",admission);
    cJSON_AddStringToObject(out,"endpoint_key",endpoint);
done:
    cJSON_AddStringToObject(out,"status",error?"wake_observation_failed":"wake_observation_candidate");
    if(error)cJSON_AddStringToObject(out,"error",error);
    cJSON_AddBoolToObject(out,"ok",error==NULL);cJSON_AddBoolToObject(out,"armed",s->armed&&current(s,r,now));
    cJSON_AddBoolToObject(out,"used",s->used);cJSON_AddBoolToObject(out,"submitted",s->submitted);
    cJSON_AddBoolToObject(out,"published",s->published);cJSON_AddNumberToObject(out,"sequence",s->sequence);
    cJSON_AddBoolToObject(out,"observer_only",!s->capture);cJSON_AddBoolToObject(out,"action_lease_granted",false);
    cJSON_AddBoolToObject(out,"production_accepted",false);cJSON_Delete(q);
    char *encoded=cJSON_PrintUnformatted(out);cJSON_Delete(out);return encoded;
}
char *nw_event(nw_state_t *s,nb_routes_t *r,nvi_context_t *identity,int64_t detected,int64_t now){
    if(!s->armed||s->submitted||detected<s->armed_ms)return NULL;
    s->armed=false;s->submitted=true;
    if(detected>now||now>=detected+3000||!current(s,r,now))return NULL;
    const nb_transcript_t *t=&r->store->record.active;
    unsigned char random[16],signature[80];char wake[33],message[512];size_t written=0;
    esp_fill_random(random,sizeof(random));for(unsigned i=0;i<16;i++)sprintf(wake+2*i,"%02x",random[i]);
    memcpy(s->wake_id,wake,33);s->detected_ms=detected;
    ++s->sequence;
    int length=snprintf(message,sizeof(message),"FFWAKE-1|%s|%s|%u|%s|%s|%s|%s|%s|%u|%lld|%lld",
        t->device_id,t->host_id,(unsigned)t->binding_epoch,t->digest,r->boot_id,s->admission_id,
        s->endpoint_key,wake,(unsigned)s->sequence,(long long)detected,(long long)(detected+3000));
    if(length<1||(size_t)length>=sizeof(message)||nvi_sign_bootstrap(identity,(unsigned char *)message,
        (size_t)length,signature,sizeof(signature),&written)!=NVI_OK)return NULL;
    cJSON *out=cJSON_CreateObject();cJSON_AddNumberToObject(out,"schema",1);
    cJSON_AddStringToObject(out,"kind","bound_wake_observation");
    cJSON_AddStringToObject(out,"device_id",t->device_id);cJSON_AddStringToObject(out,"host_id",t->host_id);
    cJSON_AddNumberToObject(out,"binding_epoch",t->binding_epoch);cJSON_AddStringToObject(out,"transcript_sha256",t->digest);
    cJSON_AddStringToObject(out,"boot_id",r->boot_id);cJSON_AddStringToObject(out,"admission_id",s->admission_id);
    cJSON_AddStringToObject(out,"endpoint_key",s->endpoint_key);cJSON_AddStringToObject(out,"wake_id",wake);
    cJSON_AddNumberToObject(out,"sequence",s->sequence);cJSON_AddNumberToObject(out,"issued_unix_ms",(double)detected);
    cJSON_AddNumberToObject(out,"expires_unix_ms",(double)(detected+3000));
    encoded(out,"device_certificate",identity->certificate_der,identity->certificate_length);
    encoded(out,"signature",signature,written);char *raw=cJSON_PrintUnformatted(out);cJSON_Delete(out);return raw;
}
