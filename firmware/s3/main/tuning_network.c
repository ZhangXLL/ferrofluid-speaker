#include "tuning_network.h"
#include "tuning_port.h"
#include "sdkconfig.h"
#include "cJSON.h"
#include <string.h>
#include <math.h>

extern cJSON *ff_tuning_control(const char *op,const ff_tune_config *config,unsigned revision);

static const char *text(const cJSON *q,const char *key) {
    cJSON *v=cJSON_GetObjectItemCaseSensitive(q,key);
    return cJSON_IsString(v)?v->valuestring:NULL;
}
static bool number(const cJSON *q,const char *key,double low,double high,unsigned *out) {
    cJSON *v=cJSON_GetObjectItemCaseSensitive(q,key);
    if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||floor(v->valuedouble)!=v->valuedouble||
        v->valuedouble<low||v->valuedouble>high)return false;
    *out=(unsigned)v->valuedouble;return true;
}
static bool exact(const cJSON *q) {
    const char *names[]={"schema","op","host_id","device_id","binding_epoch","transcript_sha256",
        "boot_id","request_id","issued_ms","expires_ms","revision","config"};
    if(!cJSON_IsObject(q)||cJSON_GetArraySize(q)!=12)return false;
    for(cJSON *v=q->child;v;v=v->next){
        bool found=false;
        for(unsigned i=0;i<12;i++)if(v->string&&!strcmp(v->string,names[i]))found=true;
        if(!found)return false;
        for(cJSON *b=v->next;b;b=b->next)if(!strcmp(v->string,b->string))return false;
    }
    return true;
}
char *ff_tuning_network(const char *raw,nb_routes_t *routes) {
    cJSON *q=cJSON_ParseWithLengthOpts(raw,strlen(raw)+1,NULL,1),*out=NULL;
    const char *error="FLUID_REQUEST_INVALID";
    if(!exact(q))goto done;
    const char *op=text(q,"op"),*rid=text(q,"request_id");
    const char *host=text(q,"host_id"),*device=text(q,"device_id"),*digest=text(q,"transcript_sha256"),*boot=text(q,"boot_id");
    unsigned schema,epoch,revision;
    cJSON *issued=cJSON_GetObjectItemCaseSensitive(q,"issued_ms"),*expires=cJSON_GetObjectItemCaseSensitive(q,"expires_ms");
    if(!op||!rid||strlen(rid)!=32||strspn(rid,"0123456789abcdef")!=32||!host||!device||!digest||!boot||
        !number(q,"schema",1,1,&schema)||!number(q,"binding_epoch",1,UINT32_MAX,&epoch)||
        !number(q,"revision",0,UINT32_MAX,&revision)||!cJSON_IsNumber(issued)||!cJSON_IsNumber(expires)||
        !isfinite(issued->valuedouble)||!isfinite(expires->valuedouble)||
        issued->valuedouble<1704067200000LL||expires->valuedouble<=issued->valuedouble||
        expires->valuedouble>issued->valuedouble+10000)goto done;
    const nb_transcript_t *t=&routes->store->record.active;
    int64_t wall=routes->now_ms(routes->context);
    error="FLUID_BINDING_CHANGED";
    if(!nb_current(routes->store,t)||strcmp(host,t->host_id)||strcmp(device,t->device_id)||strcmp(digest,t->digest)||
        epoch!=t->binding_epoch||strcmp(boot,routes->boot_id)||wall<issued->valuedouble||wall>=expires->valuedouble||
        wall>=routes->admission_refresh_ms||wall>=routes->admission_expires_ms)goto done;
    error="FLUID_REQUEST_INVALID";
    ff_tune_config config={.revision=revision};
    if(!strcmp(op,"apply")){
        cJSON *c=cJSON_GetObjectItemCaseSensitive(q,"config");
        if(!cJSON_IsObject(c)||cJSON_GetArraySize(c)!=6||!revision||
            !number(c,"mode",0,3,&config.mode)||!number(c,"minimum",0,100,&config.minimum)||
            !number(c,"maximum",0,100,&config.maximum)||!number(c,"millihz",100,10000,&config.millihz)||
            !number(c,"gate_ppm",1,50000,&config.gate_ppm)||!number(c,"high_percent",10,90,&config.high_percent)||
            !ff_tune_validate(&config,CONFIG_FERROFLUID_MUSIC_MAX_PERCENT))goto done;
    }else if(strcmp(op,"status")&&strcmp(op,"ping")&&strcmp(op,"off")&&strcmp(op,"restore"))goto done;
    out=ff_tuning_control(op,&config,revision);
    cJSON_AddStringToObject(out,"request_id",rid);
    cJSON_AddStringToObject(out,"device_id",t->device_id);
    error=NULL;
done:
    if(error){out=cJSON_CreateObject();cJSON_AddBoolToObject(out,"ok",false);cJSON_AddStringToObject(out,"error",error);}
    cJSON_Delete(q);
    char *encoded=cJSON_PrintUnformatted(out);cJSON_Delete(out);return encoded;
}
