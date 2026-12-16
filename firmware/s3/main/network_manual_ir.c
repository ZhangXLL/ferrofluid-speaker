#include "network_manual_ir.h"
#include "ir_library_manager.h"
#include "ir_library_wire.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "cJSON.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static SemaphoreHandle_t lock;
typedef struct {
    char session[33],name[25],op[12],request[33];
    uint32_t tx,epoch,target_revision,transaction;uint8_t target_id;char digest[65];
    int64_t end_ms,capture_end_ms;
    bool pending,closed,started,committed,cancelled,captured,recovering;
    ir_manager_result_t result;
} manual_ir_job_t;
static manual_ir_job_t *job_storage;
#define job (*job_storage)
static const char *text(const cJSON *r,const char *k){
    cJSON *v=cJSON_GetObjectItemCaseSensitive(r,k);return cJSON_IsString(v)?v->valuestring:NULL;
}
static bool hex(const char *v,size_t n){
    if(!v||strlen(v)!=n)return false;
    for(;*v;v++)if(!((*v>='0'&&*v<='9')||(*v>='a'&&*v<='f')))return false;
    return true;
}
static bool exact(const cJSON *r){
    const char *names[]={"schema","op","host_id","device_id","binding_epoch","transcript_sha256",
        "boot_id","issued_ms","expires_ms","session","name","request_id","target_id","target_revision","transaction"};
    int count=cJSON_GetArraySize(r);
    if(!cJSON_IsObject(r)||(count!=12&&count!=15))return false;
    for(cJSON *v=r->child;v;v=v->next){
        bool known=false;for(int i=0;i<count;i++)if(v->string&&!strcmp(v->string,names[i]))known=true;
        if(!known)return false;
        for(cJSON *b=v->next;b;b=b->next)if(!strcmp(v->string,b->string))return false;
    }return true;
}
static bool number(const cJSON *r,const char *key,int64_t low,int64_t high,int64_t *out){
    cJSON *v=cJSON_GetObjectItemCaseSensitive(r,key);
    if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||floor(v->valuedouble)!=v->valuedouble||
       v->valuedouble<low||v->valuedouble>high)return false;
    *out=(int64_t)v->valuedouble;return true;
}
static bool name_ok(const char *v){
    if(!v||!*v||strlen(v)>24)return false;
    for(const unsigned char *p=(const unsigned char *)v;*p;p++)
        if(*p<=32||strchr(";,:\"{}[]",*p))return false;
    return true;
}
bool nmi_busy(int64_t now){
    if(!lock)return false;
    xSemaphoreTake(lock,portMAX_DELAY);bool busy=job.pending||(!job.closed&&job.end_ms>now);
    xSemaphoreGive(lock);return busy;
}
static bool allowed(void *context){
    nb_routes_t *routes=context;
    xSemaphoreTake(lock,portMAX_DELAY);
    bool ok=!job.closed&&esp_timer_get_time()/1000<job.end_ms&&
        nb_current(routes->store,&routes->store->record.active)&&
        routes->store->record.active.binding_epoch==job.epoch&&
        !strcmp(routes->store->record.active.digest,job.digest);
    xSemaphoreGive(lock);return ok;
}
static void completed(const ir_manager_result_t *r,void *context){
    (void)context;xSemaphoreTake(lock,portMAX_DELAY);
    job.result=*r;job.pending=false;
    if(r->transport==ESP_OK&&!r->reply[14]){
        uint32_t tx=ir_wire_u32(r->reply+10);
        if(tx)job.tx=tx;
        if(r->query.op==IL_OP_BEGIN&&r->reply[15]==1)job.capture_end_ms=esp_timer_get_time()/1000+5000;
        if(r->query.op==IL_OP_STATUS&&r->reply[15]==2&&(job.recovering||esp_timer_get_time()/1000<=job.capture_end_ms))job.captured=true;
        if((r->query.op==IR_MANAGER_COMMIT||r->query.op==IL_OP_BIND)&&r->reply[15]==4)job.closed=true;
        if(r->query.op==IL_OP_CANCEL&&r->reply[15]==5)job.closed=true;
        if(r->query.op==IL_OP_RENAME||r->query.op==IL_OP_DELETE)job.closed=true;
    }
    xSemaphoreGive(lock);
}
char *nmi_request(const char *raw,nb_routes_t *routes,bool idle,int64_t mono){
    cJSON *q=NULL,*out=cJSON_CreateObject();const char *error="MANUAL_IR_REQUEST_INVALID";
    ir_manager_request_t request={0};bool submit=false;
    if(!lock){
        if(!job_storage)job_storage=heap_caps_calloc(1,sizeof(*job_storage),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        if(!job_storage)goto done;
        lock=xSemaphoreCreateMutex();
    }
    if(!lock)goto done;
    if(!raw||strlen(raw)>2048)goto done;
    q=cJSON_ParseWithLengthOpts(raw,strlen(raw)+1,NULL,1);if(!exact(q))goto done;
    const char *op=text(q,"op"),*sid=text(q,"session"),*name=text(q,"name"),*rid=text(q,"request_id");
    const char *host=text(q,"host_id"),*device=text(q,"device_id"),*digest=text(q,"transcript_sha256"),*boot=text(q,"boot_id");
    int64_t schema,epoch,issued,expires,id=0,revision=0,transaction=0;
    if(cJSON_GetArraySize(q)==15&&(!number(q,"target_id",0,254,&id)||
        !number(q,"target_revision",0,UINT32_MAX,&revision)||!number(q,"transaction",0,UINT32_MAX,&transaction)))goto done;
    if(!op||!hex(sid,32)||!hex(rid,32)||!hex(host,32)||!hex(device,12)||!hex(digest,64)||!hex(boot,32)||!name_ok(name)||
        !number(q,"schema",1,1,&schema)||!number(q,"binding_epoch",1,UINT32_MAX,&epoch)||
        !number(q,"issued_ms",1704067200000LL,4102444800000LL,&issued)||!number(q,"expires_ms",issued+1,issued+10000,&expires))goto done;
    const nb_transcript_t *t=&routes->store->record.active;int64_t wall=routes->now_ms(routes->context);
    error="MANUAL_IR_BINDING_CHANGED";
    if(!nb_current(routes->store,t)||strcmp(host,t->host_id)||strcmp(device,t->device_id)||strcmp(digest,t->digest)||
        epoch!=t->binding_epoch||strcmp(boot,routes->boot_id)||wall<issued||wall>=expires||
        wall>=routes->admission_refresh_ms||wall>=routes->admission_expires_ms)goto done;
    xSemaphoreTake(lock,portMAX_DELAY);
    error="MANUAL_IR_BUSY";
    if(!idle)goto unlock;
    if(!strcmp(op,"prepare")&&strcmp(sid,job.session)){
        if(job.pending||(!job.closed&&job.end_ms>mono))goto unlock;
        memset(&job,0,sizeof(job));memcpy(job.session,sid,33);strcpy(job.name,name);
        job.epoch=(uint32_t)epoch;strcpy(job.digest,digest);job.end_ms=mono+120000;
        job.target_id=(uint8_t)id;job.target_revision=(uint32_t)revision;job.transaction=(uint32_t)transaction;
    }
    error="MANUAL_IR_SESSION_CHANGED";
    if(strcmp(sid,job.session)||strcmp(name,job.name)||id!=job.target_id||revision!=job.target_revision||transaction!=job.transaction)goto unlock;
    if(!strcmp(op,"status")){error=NULL;goto snapshot;}
    if(!strcmp(rid,job.request)&&!strcmp(op,job.op)){error=NULL;goto snapshot;}
    if(!strcmp(op,"close")&&!job.pending){job.closed=true;error=NULL;goto snapshot;}
    error="MANUAL_IR_OPERATION_UNAVAILABLE";
    if(job.closed||mono>=job.end_ms||job.pending)goto unlock;
    uint8_t state=job.result.reply[15];
    if(!strcmp(op,"prepare")&&!job.op[0])request.op=IL_OP_INFO;
    else if(!strcmp(op,"begin")&&!job.started&&job.result.directory_valid){
        unsigned count=0;
        for(unsigned i=0;i<IR_DIRECTORY_MAX;i++)if(job.result.records[i].id){
            count++;if(!strcmp(job.result.records[i].name,name)){error="MANUAL_IR_NAME_CONFLICT";goto unlock;}}
        if(count>=job.result.capacity){error="MANUAL_IR_LIBRARY_FULL";goto unlock;}
        request.op=IL_OP_BEGIN;job.started=true;
    }else if(!strcmp(op,"review")&&!job.started&&job.result.directory_valid){
        job.tx=job.transaction?job.transaction:ir_wire_u32(job.result.reply+29);
        if(!job.tx)goto unlock;
        job.started=true;job.recovering=true;request.op=IL_OP_STATUS;
    }else if((!strcmp(op,"rename")||!strcmp(op,"delete"))&&!job.started&&job.result.directory_valid){
        bool found=false;
        for(unsigned i=0;i<IR_DIRECTORY_MAX;i++){
            ir_directory_record_t *d=&job.result.records[i];
            if(d->id==id&&d->revision==revision)found=true;
            if(!strcmp(op,"rename")&&d->id!=id&&!strcmp(d->name,name)){error="MANUAL_IR_NAME_CONFLICT";goto unlock;}
        }
        if(!found||ir_wire_u32(job.result.reply+29)==UINT32_MAX)goto unlock;
        job.tx=ir_wire_u32(job.result.reply+29)+1;job.started=true;
        request.op=!strcmp(op,"rename")?IL_OP_RENAME:IL_OP_DELETE;
        request.id=(uint8_t)id;request.revision=(uint32_t)revision;
        if(request.op==IL_OP_RENAME)strcpy(request.name,name);
    }else if(!strcmp(op,"sample")&&job.started&&job.tx)request.op=IL_OP_STATUS;
    else if(!strcmp(op,"commit")&&!job.committed&&job.tx&&state==2&&job.captured){request.op=IR_MANAGER_COMMIT;job.committed=true;}
    else if(!strcmp(op,"commit")&&!job.committed&&job.recovering&&job.tx&&state==3){
        request.op=IL_OP_BIND;request.id=job.result.reply[16];request.revision=ir_wire_u32(job.result.reply+17);job.committed=true;
    }
    else if(!strcmp(op,"cancel")&&!job.cancelled&&job.tx&&(state==1||state==2||state==6)){request.op=IL_OP_CANCEL;job.cancelled=true;}
    else goto unlock;
    request.tx=request.op==IL_OP_INFO||request.op==IL_OP_BEGIN?0:job.tx;
    strcpy(request.request_id,rid);if(request.op==IR_MANAGER_COMMIT)strcpy(request.name,name);
    request.deadline_us=(mono+10000)*1000;request.allowed=allowed;request.lease_context=routes;
    strcpy(job.op,op);strcpy(job.request,rid);job.pending=true;submit=true;error=NULL;
snapshot:
    cJSON_AddStringToObject(out,"session",job.session);cJSON_AddStringToObject(out,"name",job.name);
    cJSON_AddStringToObject(out,"operation",job.op);cJSON_AddStringToObject(out,"request_id",job.request);
    cJSON_AddBoolToObject(out,"pending",job.pending);cJSON_AddBoolToObject(out,"closed",job.closed);
    cJSON_AddNumberToObject(out,"capture_remaining_ms",job.capture_end_ms>mono?job.capture_end_ms-mono:0);
    cJSON_AddNumberToObject(out,"transport_error",job.result.transport);
    cJSON_AddNumberToObject(out,"tx",job.tx);cJSON_AddNumberToObject(out,"library_error",job.result.reply[14]);
    cJSON_AddNumberToObject(out,"library_state",job.result.reply[15]);cJSON_AddNumberToObject(out,"id",job.result.reply[16]);
    cJSON_AddNumberToObject(out,"revision",ir_wire_u32(job.result.reply+17));cJSON_AddNumberToObject(out,"crc",ir_wire_u32(job.result.reply+21));
    cJSON_AddNumberToObject(out,"pulses",job.result.reply[33]|job.result.reply[34]<<8);
    cJSON_AddNumberToObject(out,"capacity",job.result.capacity);
    cJSON *records=cJSON_AddArrayToObject(out,"devices");
    for(unsigned i=0;i<IR_DIRECTORY_MAX;i++)if(job.result.records[i].id){
        ir_directory_record_t *d=&job.result.records[i];cJSON *v=cJSON_CreateObject();cJSON_AddItemToArray(records,v);
        cJSON_AddNumberToObject(v,"id",d->id);cJSON_AddNumberToObject(v,"state",d->state);
        cJSON_AddNumberToObject(v,"revision",d->revision);cJSON_AddNumberToObject(v,"crc",d->crc);cJSON_AddStringToObject(v,"name",d->name);
    }
unlock:
    xSemaphoreGive(lock);
    if(submit&&ir_library_manager_submit(&request,completed,NULL)!=ESP_OK){
        xSemaphoreTake(lock,portMAX_DELAY);job.pending=false;job.result.transport=ESP_FAIL;xSemaphoreGive(lock);
        error="MANUAL_IR_SUBMIT_UNKNOWN";
    }
done:
    cJSON_AddBoolToObject(out,"ok",error==NULL);if(error)cJSON_AddStringToObject(out,"error",error);
    cJSON_Delete(q);char *encoded=cJSON_PrintUnformatted(out);cJSON_Delete(out);return encoded;
}
