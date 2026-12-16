/* Stage 4: a console-authorized, volatile, bounded lease. One mutation per
 * consumed capture; closed/expired/rebooted leases never resume actions. */
#include "dialog_session.h"
#include "asr_capture.h"
#include "command_dispatcher.h"
#include "ir_library_manager.h"
#include "ir_library_wire.h"
#include "mqtt_manager.h"
#include "tts_manager.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "freertos/FreeRTOS.h"
#include "cJSON.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>

#ifndef CONFIG_FERROFLUID_AUTO_SESSION_ENABLED
#define CONFIG_FERROFLUID_AUTO_SESSION_ENABLED 0
#endif
#define DIALOG_STEPS 32
#define DIALOG_TURNS 8
#define DIALOG_LEASE_MS 180000
#ifndef CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
#define CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED 0
#endif
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
#include "playback_group.h"
static playback_group_t media;
static char media_boot[33];
static int64_t dialog_now(void);
static bool media_owns_locked(void){return media.used_capture&&dialog_now()<media.deadline&&
    (pg_live(&media,dialog_now())||media.state==PG_STOPPING);}
#endif
typedef struct {
    char id[65],op[16],capture[33],target[33],action[16],text[193];
    uint32_t revision,crc,tx,tts_session;
    uint32_t generation; char mqtt_session[33]; int64_t expires_unix_ms;
    unsigned turn; int64_t deadline_ms;
    bool finished;
    char status[24],reason[33];
    esp_err_t error;
    ir_manager_result_t ir;
} dialog_step_t;
static portMUX_TYPE dlock=portMUX_INITIALIZER_UNLOCKED;
static char dtoken[33],dsession[33],dcapture[33];
static dialog_step_t *steps;
static unsigned used,turn;
static bool active,initialized,mutated,spoken,http_busy;
static int64_t expires_ms,turn_deadline_ms;
static uint32_t lease_generation;
static uint32_t learning_tx;
static int64_t dialog_now(void){return esp_timer_get_time()/1000;}
static void update_tts(void);
static bool auto_reservation_live(void);
static void auto_reservation_expire(void);
static bool live_locked(void){return active && dialog_now()<expires_ms;}
bool dialog_session_owns_voice(void){
    auto_reservation_expire();
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    bool tts_busy=tts_manager_busy();
#endif
    portENTER_CRITICAL(&dlock);bool own=live_locked()||auto_reservation_live();
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    own=own||media_owns_locked()||(media.used_capture&&tts_busy);
#endif
    portEXIT_CRITICAL(&dlock);return own;}
static bool lease_allowed(void *context){portENTER_CRITICAL(&dlock);bool ok=live_locked()&&lease_generation==(uint32_t)(uintptr_t)context;portEXIT_CRITICAL(&dlock);return ok;}
static void hex(char out[33]){uint8_t b[16];esp_fill_random(b,16);for(unsigned i=0;i<16;i++)snprintf(out+2*i,3,"%02x",b[i]);}
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
static esp_err_t media_get(httpd_req_t *r);
static esp_err_t media_post(httpd_req_t *r);
static void media_update(void);
#endif
static bool ascii_id(const char *s,size_t max){
    size_t n=s?strlen(s):0;if(!n || n>max)return false;
    for(size_t i=0;i<n;i++)if(!((s[i]>='a'&&s[i]<='z')||(s[i]>='A'&&s[i]<='Z')||(s[i]>='0'&&s[i]<='9')||s[i]=='_'||s[i]=='-'||s[i]=='.'))return false;
    return true;
}
static bool busy_locked(void){for(unsigned i=0;i<used;i++)if(!steps[i].finished)return true;return false;}
static void finish_locked(dialog_step_t *s,const char *status,const char *reason,esp_err_t e){
    s->finished=true;s->error=e;snprintf(s->status,sizeof(s->status),"%s",status);snprintf(s->reason,sizeof(s->reason),"%s",reason);
}
static void command_result(const command_result_t *r,void *context){
    (void)context;if(r->status==COMMAND_RESULT_ACCEPTED)return;
    portENTER_CRITICAL(&dlock);
    for(unsigned i=0;i<used;i++)if(!strcmp(steps[i].op,"execute") && !steps[i].finished &&
        r->request.source==COMMAND_SOURCE_MQTT && !strcmp(steps[i].id,r->request.request_id) &&
        r->request.dialog_generation==lease_generation && steps[i].generation==r->request.mqtt_generation && !strcmp(steps[i].target,r->request.target) && !strcmp(steps[i].action,command_intent_name(r->request.intent))) {
        if(!live_locked() || dialog_now()>=steps[i].deadline_ms)finish_locked(&steps[i],"unknown","late_result",ESP_ERR_TIMEOUT);
        else finish_locked(&steps[i],command_result_status_name(r->status),r->reason,r->error);
        break;
    }
    portEXIT_CRITICAL(&dlock);
}
static void library_result(const ir_manager_result_t *r,void *context){
    (void)context;portENTER_CRITICAL(&dlock);
    for(unsigned i=0;i<used;i++)if(!steps[i].finished && (uint32_t)(uintptr_t)r->query.lease_context==lease_generation && !strcmp(steps[i].id,r->query.request_id)){
        steps[i].ir=*r;
        bool ok=r->transport==ESP_OK && !r->reply[14];
        /* A fresh read restores only the observed unfinished transaction.
         * SAVE/CANCEL still require its own consumed voice capture. */
        bool recovered=r->query.op==IL_OP_STATUS && ir_wire_u32(r->reply+10)==r->query.tx &&
            (r->reply[15]==1 || r->reply[15]==2 || r->reply[15]==3 || r->reply[15]==6) &&
            r->transport==ESP_OK && (r->reply[14]==0 || (r->reply[15]==6 && (r->reply[14]==8 || r->reply[14]==9)));
        if(live_locked() && dialog_now()<steps[i].deadline_ms && (recovered || (ok && r->query.op==IL_OP_BEGIN && r->reply[15]==1)))
            learning_tx=ir_wire_u32(r->reply+10);
        if(!live_locked() || dialog_now()>=steps[i].deadline_ms)finish_locked(&steps[i],"unknown","late_result",ESP_ERR_TIMEOUT);
        else finish_locked(&steps[i],ok?"acknowledged":r->transport==ESP_OK?"rejected":"unknown",
            ok?"library_result":r->transport==ESP_OK?"library_rejected":"library_unknown",r->transport);
        break;
    }
    portEXIT_CRITICAL(&dlock);
}
esp_err_t dialog_session_init(void){
    if(initialized)return ESP_OK;
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    pg_init(&media);hex(media_boot);
#endif
    steps=heap_caps_calloc(DIALOG_STEPS,sizeof(*steps),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!steps)return ESP_ERR_NO_MEM;
    esp_err_t e=command_dispatcher_add_result_observer(command_result,NULL);
    if(e==ESP_OK)initialized=true;else {heap_caps_free(steps);steps=NULL;}return e;
}
static bool auto_reserved;
static int64_t auto_reserve_end;
static bool auto_reservation_live(void){return auto_reserved&&dialog_now()<auto_reserve_end;}
static void auto_reservation_expire(void){
    portENTER_CRITICAL(&dlock);bool expired=auto_reserved&&!auto_reservation_live();
    if(expired){auto_reserved=false;memset(dtoken,0,sizeof(dtoken));}
    portEXIT_CRITICAL(&dlock);
    if(expired)asr_capture_cancel("wake_timeout");
}
bool dialog_session_auto_reserve(as_dialog_ids_t *ids){
    return dialog_session_auto_reserve_for(ids,30000);
}
bool dialog_session_auto_reserve_for(as_dialog_ids_t *ids,unsigned wait_ms){
#if CONFIG_FERROFLUID_AUTO_SESSION_ENABLED
    if(!wait_ms||wait_ms>240000)return false;
    auto_reservation_expire();
    update_tts();
    portENTER_CRITICAL(&dlock);
    bool can=initialized&&!http_busy&&!live_locked()&&!busy_locked()&&!auto_reserved;
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    can=can&&!media_owns_locked();
#endif
    portEXIT_CRITICAL(&dlock);
    char key[33]={0},capture[33]={0},session[33]={0};
    if(!can||tts_manager_busy()||!asr_capture_auto_arm(key,capture,wait_ms))return false;
    hex(session);
    portENTER_CRITICAL(&dlock);
    memcpy(dtoken,key,33);memcpy(dsession,session,33);memcpy(dcapture,capture,33);
    auto_reserved=true;auto_reserve_end=dialog_now()+wait_ms;
    memcpy(ids->session_id,session,33);memcpy(ids->capture_id,capture,33);
    portEXIT_CRITICAL(&dlock);memset(key,0,sizeof(key));return true;
#else
    (void)ids;(void)wait_ms;return false;
#endif
}
bool dialog_session_auto_status(const as_dialog_ids_t *ids,as_dialog_status_t *out){
    portENTER_CRITICAL(&dlock);
    bool same=!strcmp(ids->session_id,dsession)&&!strcmp(ids->capture_id,dcapture);
    out->released=!live_locked();portEXIT_CRITICAL(&dlock);
    out->capture_consumed=asr_capture_consumed(ids->capture_id);return same;
}
bool dialog_session_auto_release(const as_dialog_ids_t *ids){
    portENTER_CRITICAL(&dlock);
    bool same=!strcmp(ids->session_id,dsession)&&!strcmp(ids->capture_id,dcapture);
    if(same){active=false;auto_reserved=false;memset(dtoken,0,sizeof(dtoken));}
    portEXIT_CRITICAL(&dlock);
    if(same){command_dispatcher_set_dialog_lease(0,0);asr_capture_cancel("cancelled");}
    return same;
}
bool dialog_session_auto_listen(const as_dialog_ids_t *ids,char next[33]){
#if CONFIG_FERROFLUID_AUTO_SESSION_ENABLED && CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    update_tts();
    bool consumed=asr_capture_consumed(ids->capture_id);
    bool busy=tts_manager_busy(),guard=tts_manager_playback_guard();
    portENTER_CRITICAL(&dlock);
    bool can=live_locked()&&!http_busy&&!busy_locked()&&consumed&&!busy&&!guard&&turn<DIALOG_TURNS&&
        !strcmp(ids->session_id,dsession)&&!strcmp(ids->capture_id,dcapture)&&
        media.state==PG_COMPLETED&&!strcmp(media.capture,dcapture);
    if(can)http_busy=true;
    portEXIT_CRITICAL(&dlock);
    if(!can)return false;
    bool ok=asr_capture_dialog_next(next);
    portENTER_CRITICAL(&dlock);
    if(ok){memcpy(dcapture,next,33);++turn;mutated=spoken=false;turn_deadline_ms=dialog_now()+60000;}
    http_busy=false;portEXIT_CRITICAL(&dlock);
    /* The auto-session core resets its shared media object after this returns. */
    return ok;
#else
    (void)ids;(void)next;return false;
#endif
}
static bool dialog_prepare(char key[33],char capture[33],char session[33],unsigned remaining_ms,bool automatic){
    auto_reservation_expire();
    update_tts();
    portENTER_CRITICAL(&dlock);bool can=initialized&&!http_busy&&!live_locked()&&!busy_locked();portEXIT_CRITICAL(&dlock);
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    portENTER_CRITICAL(&dlock);can=can&&!media_owns_locked();portEXIT_CRITICAL(&dlock);
#endif
    if(!can||tts_manager_busy())return false;
    if(auto_reservation_live()){
        if(!automatic)return false;
        memcpy(key,dtoken,33);memcpy(capture,dcapture,33);memcpy(session,dsession,33);
    }else{
        if(auto_reserved)return false;
        hex(session);if(!asr_capture_dialog_arm(key,capture))return false;
    }
    portENTER_CRITICAL(&dlock);
    memset(steps,0,DIALOG_STEPS*sizeof(*steps));used=0;turn=1;mutated=spoken=false;active=true;
    /* A TEMP code is data, not an action lease. A later authenticated wake
     * may explicitly save/cancel it, with its own consumed capture. */
    if(!automatic)learning_tx=0;
    auto_reserved=false;
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    pg_init(&media);
#endif
    memcpy(dtoken,key,33);memcpy(dsession,session,33);memcpy(dcapture,capture,33);
    expires_ms=dialog_now()+remaining_ms;turn_deadline_ms=dialog_now()+60000;
    if(++lease_generation==0)++lease_generation;
    portEXIT_CRITICAL(&dlock);
    command_dispatcher_set_dialog_lease(lease_generation,expires_ms*1000);
    return true;
}

bool dialog_session_auto_prepare(const as_wake_t *wake,unsigned remaining_ms,
    dialog_auto_authorize_t authorize,void *context,as_dialog_ids_t *ids){
#if CONFIG_FERROFLUID_AUTO_SESSION_ENABLED
    if(!authorize || !remaining_ms || remaining_ms>DIALOG_LEASE_MS || !authorize(context,wake))return false;
    char key[33]={0},capture[33]={0},session[33]={0};
    bool prepared=dialog_prepare(key,capture,session,remaining_ms,true);
    if(prepared){memcpy(ids->session_id,session,33);memcpy(ids->capture_id,capture,33);}
    memset(key,0,sizeof(key));return prepared;
#else
    (void)wake;(void)remaining_ms;(void)authorize;(void)context;(void)ids;return false;
#endif
}

playback_group_t *dialog_session_auto_media(void){
#if CONFIG_FERROFLUID_AUTO_SESSION_ENABLED && CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    return &media;
#else
    return NULL;
#endif
}

bool dialog_session_console(const char *line){
    if(strcmp(line,"dialog_arm") && strcmp(line,"dialog_cancel") && strcmp(line,"dialog_status"))return false;
    if(!strcmp(line,"dialog_cancel")){
        portENTER_CRITICAL(&dlock);active=false;
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
        pg_stop(&media);
#endif
        portEXIT_CRITICAL(&dlock);
        command_dispatcher_set_dialog_lease(0,0);
        asr_capture_cancel("cancelled");tts_manager_cancel();puts("DIALOG closed; unknown actions are never replayed; saved IR records kept");return true;
    }
    if(!strcmp(line,"dialog_arm")){
        char key[33]={0},capture[33]={0},session[33]={0};
        if(dialog_prepare(key,capture,session,DIALOG_LEASE_MS,false)){
            printf("DIALOG ARMED session_id=%s capture_id=%s token=%s lease_ms=%u; next wake selects cloud, no local replay\n",session,capture,key,DIALOG_LEASE_MS);
        }else puts("DIALOG arm rejected: capture/local/session/TTS busy or unavailable");
        memset(key,0,sizeof(key));return true;
    }
    portENTER_CRITICAL(&dlock);bool own=live_locked();unsigned n=used,t=turn;portEXIT_CRITICAL(&dlock);
    printf("DIALOG active=%u turn=%u steps=%u; token hidden\n",own,t,n);return true;
}
static bool auth(httpd_req_t *r){
    char h[41];if(httpd_req_get_hdr_value_len(r,"Authorization")!=39 || httpd_req_get_hdr_value_str(r,"Authorization",h,sizeof(h))!=ESP_OK)return false;
    portENTER_CRITICAL(&dlock);unsigned diff=live_locked()&&dtoken[0]?0:1;
    for(unsigned i=0;i<39;i++)diff|=(unsigned char)h[i]^(unsigned char)(i<7?"Bearer "[i]:dtoken[i-7]);
    portEXIT_CRITICAL(&dlock);memset(h,0,sizeof(h));return !diff;
}
static esp_err_t respond(httpd_req_t *r,const char *status,const char *reason){
    char body[128];snprintf(body,sizeof(body),"{\"schema\":1,\"status\":\"%s\",\"reason\":\"%s\"}",status,reason);
    httpd_resp_set_type(r,"application/json");httpd_resp_set_hdr(r,"Cache-Control","no-store");
    return httpd_resp_send(r,body,HTTPD_RESP_USE_STRLEN);
}
static void update_tts(void){
    uint32_t session=0;unsigned index=0;
    portENTER_CRITICAL(&dlock);
    for(unsigned i=0;i<used;i++)if(!steps[i].finished && dialog_now()>=steps[i].deadline_ms)
        finish_locked(&steps[i],"unknown","operation_deadline",ESP_ERR_TIMEOUT);
    for(unsigned i=0;i<used;i++)if(!steps[i].finished && !strcmp(steps[i].op,"speak")){session=steps[i].tts_session;index=i;break;}
    portEXIT_CRITICAL(&dlock);
    tts_completion_t out;
    if(session && tts_manager_completion(session,&out) && out.complete){
        portENTER_CRITICAL(&dlock);
        if(index<used && steps[index].tts_session==session && !steps[index].finished)
            finish_locked(&steps[index],out.result==ESP_OK&&!out.cancelled?"played":out.cancelled?"cancelled":"error",
                out.result==ESP_OK&&!out.cancelled?"playback_complete":"playback_failed",out.result);
        portEXIT_CRITICAL(&dlock);
    }
}
static char *dialog_snapshot(int requested,int64_t wall_ms){
    update_tts();
    /* Build outside the spinlock. HTTP is the sole writer of step payloads;
     * callbacks only publish bounded terminal snapshots under the lock. */
    cJSON *j=cJSON_CreateObject();if(!j)return NULL;
    char sid[33],cap[33];bool own;unsigned t,n;
    portENTER_CRITICAL(&dlock);memcpy(sid,dsession,33);memcpy(cap,dcapture,33);own=live_locked();t=turn;n=used;portEXIT_CRITICAL(&dlock);
    cJSON_AddNumberToObject(j,"schema",1);cJSON_AddStringToObject(j,"session_id",sid);cJSON_AddStringToObject(j,"capture_id",cap);
    cJSON_AddBoolToObject(j,"active",own);cJSON_AddNumberToObject(j,"turn",t);cJSON_AddBoolToObject(j,"playback_guard",tts_manager_playback_guard());
    mqtt_manager_status_t m;mqtt_manager_get_status(&m);
    cJSON *mq=cJSON_AddObjectToObject(j,"mqtt");
    cJSON_AddBoolToObject(mq,"connected",m.connected);cJSON_AddBoolToObject(mq,"clock_valid",m.clock_valid);
    cJSON_AddStringToObject(mq,"session_id",m.session_id);cJSON_AddNumberToObject(mq,"generation",m.generation);
    cJSON_AddNumberToObject(mq,"now_unix_ms",(double)wall_ms);
    cJSON *array=cJSON_AddArrayToObject(j,"steps");
    /* One result per response keeps JSON allocations bounded during TLS/AFE.
     * GET returns the latest; duplicate POST selects its cached original. */
    unsigned first=requested>=0?(unsigned)requested:n?n-1:0;
    unsigned last=first<n?first+1:first;
    for(unsigned i=first;i<last;i++){
        /* Large IR result stays off the small HTTP stack in the heap copy. */
        dialog_step_t *s=malloc(sizeof(*s));if(!s){cJSON_Delete(j);return NULL;}
        portENTER_CRITICAL(&dlock);*s=steps[i];portEXIT_CRITICAL(&dlock);
        cJSON *v=cJSON_CreateObject();cJSON_AddItemToArray(array,v);
        cJSON_AddStringToObject(v,"request_id",s->id);cJSON_AddStringToObject(v,"op",s->op);cJSON_AddNumberToObject(v,"turn",s->turn);
        cJSON_AddStringToObject(v,"status",s->status);cJSON_AddStringToObject(v,"reason",s->reason);cJSON_AddNumberToObject(v,"error",s->error);
        cJSON_AddBoolToObject(v,"finished",s->finished);cJSON_AddNumberToObject(v,"tts_session",s->tts_session);
        if(!strcmp(s->op,"execute")){
            cJSON_AddStringToObject(v,"source","mqtt");cJSON_AddStringToObject(v,"target",s->target);cJSON_AddStringToObject(v,"action",s->action);
            cJSON_AddNumberToObject(v,"generation",s->generation);cJSON_AddStringToObject(v,"mqtt_session",s->mqtt_session);
            cJSON_AddBoolToObject(v,"duplicate",false);
        }
        if(s->ir.reply[0]){
            const uint8_t *p=s->ir.reply;
            cJSON_AddNumberToObject(v,"tx",ir_wire_u32(p+10));cJSON_AddNumberToObject(v,"library_error",p[14]);
            cJSON_AddNumberToObject(v,"high_tx",ir_wire_u32(p+29));
            cJSON_AddNumberToObject(v,"library_state",p[15]);cJSON_AddNumberToObject(v,"id",p[16]);cJSON_AddNumberToObject(v,"revision",ir_wire_u32(p+17));cJSON_AddNumberToObject(v,"crc",ir_wire_u32(p+21));
            cJSON_AddStringToObject(v,"name",(const char *)p+39);
        }
        if(s->ir.directory_valid){
            cJSON_AddNumberToObject(v,"capacity",s->ir.capacity);
            cJSON *a=cJSON_AddArrayToObject(v,"devices");
            for(unsigned k=0;k<IR_DIRECTORY_MAX;k++)if(s->ir.records[k].id){ir_directory_record_t *q=&s->ir.records[k];cJSON *d=cJSON_CreateObject();cJSON_AddItemToArray(a,d);
                cJSON_AddNumberToObject(d,"id",q->id);cJSON_AddNumberToObject(d,"state",q->state);cJSON_AddNumberToObject(d,"revision",q->revision);cJSON_AddNumberToObject(d,"crc",q->crc);cJSON_AddStringToObject(d,"name",q->name);}
        }
        free(s);
    }
    char *body=cJSON_PrintUnformatted(j);cJSON_Delete(j);if(!body)return NULL;
    return body;
}
static esp_err_t dialog_send(httpd_req_t *r,char *body){
    if(!body)return ESP_ERR_NO_MEM;
    httpd_resp_set_type(r,"application/json");httpd_resp_set_hdr(r,"Cache-Control","no-store");
    esp_err_t e=httpd_resp_send(r,body,HTTPD_RESP_USE_STRLEN);free(body);return e;
}
static int64_t dialog_legacy_wall_ms(void){
    struct timeval tv;gettimeofday(&tv,NULL);return (int64_t)tv.tv_sec*1000+tv.tv_usec/1000;
}
static esp_err_t snapshot_step(httpd_req_t *r,int requested){return dialog_send(r,dialog_snapshot(requested,dialog_legacy_wall_ms()));}
static char *dialog_response(const char *status,const char *reason){
    cJSON *j=cJSON_CreateObject();cJSON_AddNumberToObject(j,"schema",1);
    cJSON_AddStringToObject(j,"status",status);cJSON_AddStringToObject(j,"reason",reason);
    char *out=cJSON_PrintUnformatted(j);cJSON_Delete(j);return out;
}
static const char *string(cJSON *j,const char *key,size_t cap){cJSON *v=cJSON_GetObjectItemCaseSensitive(j,key);return cJSON_IsString(v)&&strlen(v->valuestring)<cap?v->valuestring:NULL;}
static bool uint_value(cJSON *j,const char *key,uint32_t *n){cJSON *v=cJSON_GetObjectItemCaseSensitive(j,key);if(!v){*n=0;return true;}if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||v->valuedouble<0||v->valuedouble>UINT32_MAX||floor(v->valuedouble)!=v->valuedouble)return false;*n=(uint32_t)v->valuedouble;return true;}
static bool fields(cJSON *j){
    if(!cJSON_IsObject(j))return false;
    static const char *keys[]={"schema","session_id","capture_id","request_id","op","target","action","revision","crc","tx","text","generation","mqtt_session","expires_at_unix_ms","confirm"};
    for(cJSON *a=j->child;a;a=a->next){
        bool known=false;for(unsigned i=0;i<sizeof(keys)/sizeof(keys[0]);i++)if(a->string&&!strcmp(keys[i],a->string))known=true;
        if(!known || cJSON_IsObject(a)||cJSON_IsArray(a))return false;
        for(cJSON *b=a->next;b;b=b->next)if(!strcmp(a->string,b->string))return false;
    }return true;
}
static bool same_step(const dialog_step_t *a,const dialog_step_t *b){return !strcmp(a->id,b->id)&&!strcmp(a->op,b->op)&&!strcmp(a->capture,b->capture)&&!strcmp(a->target,b->target)&&!strcmp(a->action,b->action)&&!strcmp(a->text,b->text)&&a->revision==b->revision&&a->crc==b->crc&&a->tx==b->tx&&a->generation==b->generation&&!strcmp(a->mqtt_session,b->mqtt_session)&&a->expires_unix_ms==b->expires_unix_ms;}
static esp_err_t dialog_get(httpd_req_t *r){return auth(r)?snapshot_step(r,-1):respond(r,"rejected","session_unauthorized_or_expired");}
static char *dialog_process(const char *raw,size_t at,int64_t wall_ms){
    /* Reject escapes that can hide NUL/duplicate member names, plus nesting.
     * The client uses direct UTF-8 and flat numeric/string protocol fields. */
    unsigned depth=0;bool quoted=false,escape=false,invalid=false;
    for(size_t i=0;i<at;i++){unsigned char c=(unsigned char)raw[i];if(!c){invalid=true;break;}if(quoted){if(escape){if(c=='u')invalid=true;escape=false;}else if(c==92)escape=true;else if(c=='"')quoted=false;else if(c<32)invalid=true;}else if(c=='"')quoted=true;else if(c=='{'||c=='['){if(++depth>1)invalid=true;}else if(c=='}'||c==']'){if(!depth)invalid=true;else --depth;}}
    const char *end=NULL;cJSON *j=invalid||depth||quoted?NULL:cJSON_ParseWithOpts(raw,&end,true);
    if(!j || !fields(j)){cJSON_Delete(j);return dialog_response("rejected","json_fields");}
    const char *op=string(j,"op",16),*sid=string(j,"session_id",33),*cap=string(j,"capture_id",33),*id=string(j,"request_id",65);
    uint32_t schema=0;dialog_step_t q={0};
    bool valid=uint_value(j,"schema",&schema)&&schema==1&&op&&sid&&cap&&id&&ascii_id(id,64)&&
        uint_value(j,"revision",&q.revision)&&uint_value(j,"crc",&q.crc)&&uint_value(j,"tx",&q.tx);
    if(!valid){cJSON_Delete(j);return dialog_response("rejected","request_fields");}
    snprintf(q.id,sizeof(q.id),"%s",id);snprintf(q.op,sizeof(q.op),"%s",op);snprintf(q.capture,sizeof(q.capture),"%s",cap);
    const char *target=string(j,"target",33),*action=string(j,"action",16),*text=string(j,"text",193);
    if(target)snprintf(q.target,sizeof(q.target),"%s",target);
    if(action)snprintf(q.action,sizeof(q.action),"%s",action);
    if(text)snprintf(q.text,sizeof(q.text),"%s",text);
    bool execute=!strcmp(op,"execute"),speak=!strcmp(op,"speak"),listen=!strcmp(op,"listen"),close=!strcmp(op,"close");
    if(execute){
        const char *ms=string(j,"mqtt_session",33);cJSON *expiry=cJSON_GetObjectItemCaseSensitive(j,"expires_at_unix_ms");
        if(!ms||strlen(ms)!=32||!uint_value(j,"generation",&q.generation)||!q.generation||!cJSON_IsNumber(expiry)||!isfinite(expiry->valuedouble)||expiry->valuedouble<0||expiry->valuedouble>9007199254740991.0||floor(expiry->valuedouble)!=expiry->valuedouble){cJSON_Delete(j);return dialog_response("rejected","execute_session");}
        memcpy(q.mqtt_session,ms,33);q.expires_unix_ms=(int64_t)expiry->valuedouble;
    }
    uint8_t ilop=!strcmp(op,"directory")?IL_OP_INFO:!strcmp(op,"learn")?IL_OP_BEGIN:!strcmp(op,"learn_status")?IL_OP_STATUS:!strcmp(op,"commit")?IR_MANAGER_COMMIT:!strcmp(op,"cancel")?IL_OP_CANCEL:0;
    bool mutation=execute||ilop==IL_OP_BEGIN||ilop==IR_MANAGER_COMMIT||ilop==IL_OP_CANCEL;
    if(ilop==IR_MANAGER_COMMIT && !cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(j,"confirm"))){cJSON_Delete(j);return dialog_response("rejected","explicit_confirmation_required");}
    if(!(execute||speak||listen||close||ilop) || (speak&&(!text||!*text)) || (execute&&(!target||!action)) || ((ilop==IL_OP_STATUS||ilop==IR_MANAGER_COMMIT||ilop==IL_OP_CANCEL)&&!q.tx) || (ilop==IR_MANAGER_COMMIT&&(!text||!*text||strlen(text)>24))) {
        cJSON_Delete(j);return dialog_response("rejected","operation_fields");
    }
    bool consumed=asr_capture_consumed(cap),guard=tts_manager_playback_guard();update_tts();
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    media_update();
#endif
    unsigned index=0;const char *reject=NULL;bool duplicate=false;
    portENTER_CRITICAL(&dlock);
    if(!live_locked()||strcmp(sid,dsession))reject="session_changed";
    else {
        for(index=0;index<used;index++)if(!strcmp(id,steps[index].id)){duplicate=true;if(!same_step(&q,&steps[index]))reject="request_id_conflict";break;}
        if(!duplicate){
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
            if(media.used_capture&&!strcmp(media.capture,cap)&&!close){
                if(!listen||media.state!=PG_COMPLETED)reject="media_capture_consumed";
            }
#endif
            if(reject){}
            else if(strcmp(cap,dcapture))reject="stale_capture";
            else if(used>=DIALOG_STEPS)reject="step_limit";
            else if(!close && dialog_now()>=turn_deadline_ms)reject="turn_expired";
            else if(!close && busy_locked())reject="operation_pending";
            else if(!close && !consumed)reject="capture_not_consumed";
            else if((ilop==IR_MANAGER_COMMIT||ilop==IL_OP_CANCEL) && (!learning_tx||q.tx!=learning_tx))reject="learning_transaction_changed";
            else if(mutation && (mutated||(spoken&&ilop!=IL_OP_BEGIN)))reject="turn_already_used";
            else if(speak&&guard)reject="playback_guard";
            else if(listen&&(!spoken||guard||turn>=DIALOG_TURNS))reject="listen_not_ready";
            if(!reject && listen){bool played=false;for(unsigned k=0;k<used;k++)if(steps[k].turn==turn&&!strcmp(steps[k].op,"speak")&&!strcmp(steps[k].status,"played"))played=true;
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
                played=played||(media.used_capture&&!strcmp(media.capture,cap)&&media.state==PG_COMPLETED);
#endif
                if(!played)reject="playback_not_successful";}
            if(!reject && speak){unsigned count=0;for(unsigned k=0;k<used;k++)if(steps[k].turn==turn&&!strcmp(steps[k].op,"speak"))++count;if(count>=2)reject="turn_speech_limit";}
            if(!reject){index=used++;q.turn=turn;q.deadline_ms=dialog_now()+(speak?60000:12000);snprintf(q.status,sizeof(q.status),"pending");steps[index]=q;if(mutation)mutated=true;if(speak)spoken=true;}
        }
    }
    portEXIT_CRITICAL(&dlock);cJSON_Delete(j);
    if(reject)return dialog_response("rejected",reject);
    if(duplicate)return dialog_snapshot((int)index,wall_ms);
    esp_err_t e=ESP_OK;const char *submit_reason="submit_failed";
    if(execute){
        command_request_t command={.source=COMMAND_SOURCE_MQTT,.ttl_ms=5000,.ir_revision=q.revision,.ir_crc=q.crc,.dialog_generation=lease_generation};
        snprintf(command.request_id,sizeof(command.request_id),"%s",q.id);snprintf(command.target,sizeof(command.target),"%s",q.target);
        for(unsigned i=COMMAND_MUSIC_PLAY;i<=COMMAND_DEVICE_TOGGLE;i++)if(!strcmp(q.action,command_intent_name(i)))command.intent=i;
        mqtt_manager_status_t m;mqtt_manager_get_status(&m);command.mqtt_generation=q.generation;
        int64_t remaining=q.expires_unix_ms-wall_ms;
        bool dynamic=!strncmp(q.target,"ir_",3);
        if(remaining>0&&remaining<=5000)command.ttl_ms=(uint32_t)remaining;
        e=ESP_ERR_INVALID_STATE;
        if(!m.connected)submit_reason="mqtt_offline";
        else if(!m.clock_valid)submit_reason="mqtt_clock_invalid";
        else if(m.generation!=q.generation)submit_reason="mqtt_generation_changed";
        else if(strcmp(m.session_id,q.mqtt_session))submit_reason="mqtt_session_changed";
        else if(remaining<=0)submit_reason="execution_expired";
        else if(remaining>5000)submit_reason="execution_ttl_invalid";
        else if(dynamic&&!q.revision)submit_reason="ir_revision_required";
        else {e=command_dispatcher_submit(&command);submit_reason="dispatcher_submit_failed";}
    }else if(speak){uint32_t session=0;e=tts_manager_speak_tracked(q.text,&session);portENTER_CRITICAL(&dlock);steps[index].tts_session=session;portEXIT_CRITICAL(&dlock);
    }else if(ilop){
        ir_manager_request_t request={.op=ilop,.tx=q.tx,.deadline_us=esp_timer_get_time()+10000000,.allowed=lease_allowed,.lease_context=(void *)(uintptr_t)lease_generation};
        snprintf(request.request_id,sizeof(request.request_id),"%s",q.id);
        if(ilop==IR_MANAGER_COMMIT)memcpy(request.name,q.text,strlen(q.text)+1);
        e=ir_library_manager_submit(&request,library_result,NULL);
    }else if(listen){
        char next[33];e=asr_capture_dialog_next(next)?ESP_OK:ESP_ERR_INVALID_STATE;
        if(e==ESP_OK){portENTER_CRITICAL(&dlock);memcpy(dcapture,next,33);++turn;mutated=spoken=false;turn_deadline_ms=dialog_now()+60000;
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
            pg_init(&media);
#endif
            portEXIT_CRITICAL(&dlock);}
    }else if(close){portENTER_CRITICAL(&dlock);active=false;
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
        pg_stop(&media);
#endif
        portEXIT_CRITICAL(&dlock);command_dispatcher_set_dialog_lease(0,0);asr_capture_cancel("cancelled");
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
        tts_manager_cancel();
#endif
    }
    portENTER_CRITICAL(&dlock);
    if(e!=ESP_OK)finish_locked(&steps[index],"rejected",submit_reason,e);
    else if(listen||close)finish_locked(&steps[index],"acknowledged",listen?"listening":"closed",ESP_OK);
    portEXIT_CRITICAL(&dlock);
    return dialog_snapshot((int)index,wall_ms);
}
static esp_err_t dialog_post_inner(httpd_req_t *r){
    if(!auth(r))return respond(r,"rejected","session_unauthorized_or_expired");
    if(r->content_len<=0 || r->content_len>768)return respond(r,"rejected","payload_size");
    char raw[769];size_t at=0;int64_t read_end=dialog_now()+3000;
    while(at<(size_t)r->content_len){int n=httpd_req_recv(r,raw+at,r->content_len-at);if(n<=0 || dialog_now()>=read_end)return respond(r,"rejected","payload_incomplete");at+=(size_t)n;}
    raw[at]=0;
    return dialog_send(r,dialog_process(raw,at,dialog_legacy_wall_ms()));
}
char *dialog_session_auto_device(const as_dialog_ids_t *ids,const char *raw,int64_t wall_ms){
#if CONFIG_FERROFLUID_AUTO_SESSION_ENABLED
    portENTER_CRITICAL(&dlock);
    bool valid=live_locked()&&!http_busy&&!strcmp(ids->session_id,dsession)&&!strcmp(ids->capture_id,dcapture);
    if(valid)http_busy=true;
    portEXIT_CRITICAL(&dlock);
    if(!valid)return dialog_response("rejected","session_changed");
    char *out=NULL;
    if(!raw)out=dialog_snapshot(-1,wall_ms);
    else if(strlen(raw)<=768)out=dialog_process(raw,strlen(raw),wall_ms);
    else out=dialog_response("rejected","payload_size");
    portENTER_CRITICAL(&dlock);http_busy=false;portEXIT_CRITICAL(&dlock);
    return out;
#else
    (void)ids;(void)raw;(void)wall_ms;return NULL;
#endif
}

#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
/* Same private bearer/session, distinct media lifecycle. It never updates
 * expires_ms/turn_deadline_ms, dispatcher lease or capture/turn counters. */
static bool media_auth(httpd_req_t *r){
    char h[41];if(httpd_req_get_hdr_value_len(r,"Authorization")!=39||httpd_req_get_hdr_value_str(r,"Authorization",h,sizeof(h))!=ESP_OK)return false;
    portENTER_CRITICAL(&dlock);unsigned diff=dtoken[0]&&(live_locked()||(media.used_capture&&dialog_now()<media.deadline+3000))?0:1;
    for(unsigned i=0;i<39;i++)diff|=(unsigned char)h[i]^(unsigned char)(i<7?"Bearer "[i]:dtoken[i-7]);
    portEXIT_CRITICAL(&dlock);memset(h,0,sizeof(h));return !diff;
}
static void media_update(void){
    uint32_t session=0;bool pending=false;
    portENTER_CRITICAL(&dlock);
    if(media.continuous)session=media.answer_session;else if(media.used)session=media.segments[media.used-1].tts_session;
    pending=media.state==PG_STOPPING||media.state==PG_PLAYING;
    portEXIT_CRITICAL(&dlock);
    tts_completion_t out={0};bool found=session&&tts_manager_completion(session,&out);
    bool busy=tts_manager_busy(),guard=tts_manager_playback_guard();
    portENTER_CRITICAL(&dlock);
    pg_update(&media,dialog_now(),found?session:0,found&&out.complete,found&&out.result==ESP_OK,
              found&&out.cancelled,busy,guard,found?out.pcm_bytes:0);
    bool timed_out=pending&&media.state==PG_UNKNOWN;
    portEXIT_CRITICAL(&dlock);
    if(timed_out)tts_manager_cancel();
}
static esp_err_t media_snapshot(httpd_req_t *r){
    media_update();
    /* Bounded ~1KB JSON, no text/history copied into responses or stacks. */
    cJSON *j=cJSON_CreateObject();if(!j)return ESP_ERR_NO_MEM;
    char group[33],run[97],seg[65]={0},boot[33];unsigned count,played,index;uint32_t session=0,pcm=0;pg_state_t state;
    portENTER_CRITICAL(&dlock);
    memcpy(group,media.group,sizeof(group));memcpy(run,media.run,sizeof(run));memcpy(boot,media_boot,sizeof(boot));
    count=media.count;played=media.played;index=media.used?media.used-1:0;state=media.state;
    if(media.used){memcpy(seg,media.segments[index].id,sizeof(seg));session=media.segments[index].tts_session;pcm=media.segments[index].pcm_bytes;
        if(state==PG_READY&&media.segments[index].state==PG_PLAYED)state=PG_PLAYED;}
    portEXIT_CRITICAL(&dlock);
    cJSON_AddNumberToObject(j,"schema",1);cJSON_AddStringToObject(j,"contract","ferrofluid.playback.group.v1");
    cJSON_AddStringToObject(j,"boot_id",boot);cJSON_AddStringToObject(j,"group_id",group);cJSON_AddStringToObject(j,"run_id",run);
    cJSON_AddStringToObject(j,"segment_id",seg);cJSON_AddNumberToObject(j,"index",index);cJSON_AddNumberToObject(j,"tts_session",session);
    cJSON_AddNumberToObject(j,"pcm_bytes",pcm);cJSON_AddNumberToObject(j,"segments",count);cJSON_AddNumberToObject(j,"played_segments",played);
    cJSON_AddStringToObject(j,"status",pg_status(state));cJSON_AddBoolToObject(j,"busy",tts_manager_busy());cJSON_AddBoolToObject(j,"playback_guard",tts_manager_playback_guard());
    cJSON_AddBoolToObject(j,"independent_media_lifetime",true);cJSON_AddBoolToObject(j,"stop_confirmed",true);
    cJSON_AddNumberToObject(j,"max_segments",PG_SEGMENTS);cJSON_AddNumberToObject(j,"segment_bytes",PG_TEXT_BYTES);
    char *body=cJSON_PrintUnformatted(j);cJSON_Delete(j);if(!body)return ESP_ERR_NO_MEM;
    httpd_resp_set_type(r,"application/json");httpd_resp_set_hdr(r,"Cache-Control","no-store");
    esp_err_t result=httpd_resp_send(r,body,HTTPD_RESP_USE_STRLEN);cJSON_free(body);return result;
}
static esp_err_t media_get(httpd_req_t *r){return media_auth(r)?media_snapshot(r):respond(r,"rejected","media_unauthorized_or_expired");}
static esp_err_t media_post_inner(httpd_req_t *r){
    if(!media_auth(r))return respond(r,"rejected","media_unauthorized_or_expired");
    if(r->content_len<=0||r->content_len>768)return respond(r,"rejected","payload_size");
    char raw[769];size_t at=0;int64_t end=dialog_now()+3000;
    while(at<(size_t)r->content_len){int n=httpd_req_recv(r,raw+at,r->content_len-at);if(n<=0||dialog_now()>=end)return respond(r,"rejected","payload_incomplete");at+=(size_t)n;}
    raw[at]=0;
    /* Ban encoded member names/NUL and nested values before cJSON parsing. */
    bool quoted=false,escape=false,invalid=false;unsigned depth=0;
    for(size_t i=0;i<at;i++){unsigned char c=(unsigned char)raw[i];if(!c){invalid=true;break;}
        if(quoted){if(escape){if(c=='u')invalid=true;escape=false;}else if(c==92)escape=true;else if(c=='"')quoted=false;else if(c<32)invalid=true;}
        else if(c=='"')quoted=true;else if(c=='{'||c=='['){if(++depth>1)invalid=true;}else if(c=='}'||c==']'){if(!depth)invalid=true;else --depth;}}
    const char *tail=NULL;cJSON *j=invalid||quoted||depth?NULL:cJSON_ParseWithOpts(raw,&tail,true);
    if(!cJSON_IsObject(j)){cJSON_Delete(j);return respond(r,"rejected","media_json_fields");}
    const char *known[]={"schema","session_id","capture_id","group_id","run_id","op","segments","duration_ms","segment_id","index","text"};
    if(j)for(cJSON *a=j->child;a;a=a->next){bool ok=false;for(unsigned k=0;k<sizeof(known)/sizeof(known[0]);k++)if(a->string&&!strcmp(a->string,known[k]))ok=true;
        if(!ok||cJSON_IsArray(a)||cJSON_IsObject(a))invalid=true;
        for(cJSON *b=a->next;b;b=b->next)if(!strcmp(a->string,b->string))invalid=true;}
    if(!j||!cJSON_IsObject(j)||invalid){cJSON_Delete(j);return respond(r,"rejected","media_json_fields");}
    const char *sid=string(j,"session_id",33),*cap=string(j,"capture_id",33),*group=string(j,"group_id",33),*run=string(j,"run_id",97),*op=string(j,"op",16);
    uint32_t schema=0,count=0,duration=0,index=0;
    bool valid=uint_value(j,"schema",&schema)&&schema==1&&sid&&cap&&group&&run&&op&&
        uint_value(j,"segments",&count)&&uint_value(j,"duration_ms",&duration)&&uint_value(j,"index",&index);
    if(!valid){cJSON_Delete(j);return respond(r,"rejected","media_fields");}
    media_update();bool busy=tts_manager_busy(),guard=tts_manager_playback_guard(),consumed=asr_capture_consumed(cap);
    bool begin=!strcmp(op,"begin"),segment=!strcmp(op,"segment"),finish=!strcmp(op,"finish"),stop=!strcmp(op,"stop");
    const char *segment_id=string(j,"segment_id",65),*text=string(j,"text",193);
    bool accepted=false;int permit=-1;const char *reason="media_not_ready";
    portENTER_CRITICAL(&dlock);
    if(strcmp(sid,dsession)||strcmp(cap,dcapture))reason="media_scope_changed";
    else if(begin){
        bool fresh=live_locked()&&dialog_now()<turn_deadline_ms&&consumed&&!busy&&!guard&&!busy_locked()&&!spoken;
        if(fresh){accepted=pg_begin(&media,group,run,cap,count,duration,dialog_now());if(accepted)spoken=true;}
        else if(media.used_capture&&!strcmp(media.group,group)&&!strcmp(media.run,run)&&media.count==count&&media.duration_ms==duration&&pg_live(&media,dialog_now()))accepted=true;
    }else if(!media.used_capture||strcmp(group,media.group)||strcmp(run,media.run))reason="media_group_changed";
    else if(segment){permit=pg_segment(&media,segment_id,index,text,dialog_now(),busy,guard);accepted=permit>=0;}
    else if(finish)accepted=pg_finish(&media,dialog_now(),busy,guard);
    else if(stop){pg_stop(&media);accepted=true;}
    portEXIT_CRITICAL(&dlock);
    if(accepted&&segment&&permit==1){uint32_t session=0;esp_err_t e=tts_manager_speak_tracked(text,&session);
        portENTER_CRITICAL(&dlock);pg_submitted(&media,session,e==ESP_OK);portEXIT_CRITICAL(&dlock);}
    if(accepted&&stop)tts_manager_cancel();
    cJSON_Delete(j);return accepted?media_snapshot(r):respond(r,"rejected",reason);
}
static esp_err_t media_post(httpd_req_t *r){
    portENTER_CRITICAL(&dlock);bool busy=http_busy;if(!busy)http_busy=true;portEXIT_CRITICAL(&dlock);
    if(busy)return respond(r,"rejected","http_operation_pending");
    esp_err_t e=media_post_inner(r);
    portENTER_CRITICAL(&dlock);http_busy=false;portEXIT_CRITICAL(&dlock);return e;
}
#endif
static esp_err_t dialog_post(httpd_req_t *r){
    portENTER_CRITICAL(&dlock);bool busy=http_busy;if(!busy)http_busy=true;portEXIT_CRITICAL(&dlock);
    if(busy)return respond(r,"rejected","http_operation_pending");
    esp_err_t e=dialog_post_inner(r);
    portENTER_CRITICAL(&dlock);http_busy=false;portEXIT_CRITICAL(&dlock);
    return e;
}
esp_err_t dialog_session_register_http(httpd_handle_t h){
    httpd_uri_t get={.uri="/api/dialog/status",.method=HTTP_GET,.handler=dialog_get};
    httpd_uri_t post={.uri="/api/dialog",.method=HTTP_POST,.handler=dialog_post};
    esp_err_t e=httpd_register_uri_handler(h,&get);if(e==ESP_OK)e=httpd_register_uri_handler(h,&post);
#if CONFIG_FERROFLUID_PLAYBACK_GROUP_ENABLED
    httpd_uri_t mg={.uri="/api/dialog/media/status",.method=HTTP_GET,.handler=media_get};
    httpd_uri_t mp={.uri="/api/dialog/media",.method=HTTP_POST,.handler=media_post};
    if(e==ESP_OK)e=httpd_register_uri_handler(h,&mg);
    if(e==ESP_OK)e=httpd_register_uri_handler(h,&mp);
#endif
    return e;
}
