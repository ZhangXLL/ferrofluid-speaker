#include "auto_session_json.h"
#include "cJSON.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CONTRACT "ferrofluid.auto-session.v1"
static const char *text(const cJSON *r,const char *key){
    const cJSON *v=cJSON_GetObjectItemCaseSensitive(r,key);return cJSON_IsString(v)?v->valuestring:NULL;
}
static bool identifier(const char *v,size_t n,bool hex){
    if(!v||!strlen(v)||strlen(v)>n||(hex&&strlen(v)!=n))return false;
    for(;*v;v++)if(hex?!( (*v>='0'&&*v<='9')||(*v>='a'&&*v<='f')):
        !( (*v>='0'&&*v<='9')||(*v>='a'&&*v<='z')||(*v>='A'&&*v<='Z')||*v=='_'||*v=='-'))return false;
    return true;
}
static bool integer(const cJSON *r,const char *key,int64_t low,int64_t high,int64_t *value){
    const cJSON *v=cJSON_GetObjectItemCaseSensitive(r,key);
    if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||floor(v->valuedouble)!=v->valuedouble||
        v->valuedouble<low||v->valuedouble>high)return false;
    *value=(int64_t)v->valuedouble;return true;
}
static bool keys(const cJSON *r,const char *allowed){
    if(!cJSON_IsObject(r))return false;
    size_t count=0,expected=1;for(const char *p=allowed;*p;p++)if(*p==' ')expected++;
    for(const cJSON *v=r->child;v;v=v->next){
        if(!v->string)return false;
        bool found=false;count++;
        for(const char *p=allowed;*p;){const char *end=strchr(p,' ');size_t n=end?(size_t)(end-p):strlen(p);
            if(strlen(v->string)==n&&!memcmp(v->string,p,n))found=true;
            p=end?end+1:p+n;}
        if(!found)return false;
        for(const cJSON *next=v->next;next;next=next->next)if(!strcmp(v->string,next->string))return false;
    }return count==expected;
}
static void echo(cJSON *out,const cJSON *in,const char *key){
    cJSON_AddItemToObject(out,key,cJSON_Duplicate(cJSON_GetObjectItemCaseSensitive(in,key),1));
}
static bool media_request(as_json_t *,const cJSON *,const as_request_t *,cJSON *,int64_t,bool,bool);

char *as_json_request(as_json_t *codec,const char *raw,bool authenticated,int64_t wall,int64_t now,bool busy,bool guard){
    cJSON *out=cJSON_CreateObject(),*r=NULL,*result=NULL;
    const char *error="auto_wire_request_invalid",*op=NULL;as_request_t request={0};
    if(!authenticated||!codec||!codec->session||!codec->binding_current||!codec->binding_current(codec->context)){
        error="auto_binding_required";goto done;}
    if(!raw||strlen(raw)>16384)goto done;
    r=cJSON_ParseWithLengthOpts(raw,strlen(raw)+1,NULL,1);if(!cJSON_IsObject(r))goto done;
    op=text(r,"op");const char *contract=text(r,"contract");
    if(!op||!contract||strcmp(contract,CONTRACT))goto done;
    bool wake_op=!strcmp(op,"available")||!strcmp(op,"open");
    const cJSON *handoff=cJSON_GetObjectItemCaseSensitive(r,"handoff");
    bool handed_open=!strcmp(op,"open")&&handoff;
    bool media_op=!strcmp(op,"media")||!strcmp(op,"media_status");
    bool device_op=!strcmp(op,"device");
    bool preview=!strcmp(op,"status")&&cJSON_GetObjectItemCaseSensitive(r,"pcm_offset");
    int64_t pcm_offset;
    if(preview&&(!integer(r,"pcm_offset",0,256000,&pcm_offset)||pcm_offset%2))goto done;
    if(!wake_op&&!media_op&&!device_op&&strcmp(op,"status")&&strcmp(op,"capture")&&strcmp(op,"listen")&&strcmp(op,"release"))goto done;
    if(!keys(r,handed_open?"contract op endpoint_key wake_id boot_id request_id owner_epoch wake handoff":
        wake_op?"contract op endpoint_key wake_id boot_id request_id owner_epoch wake":
        media_op?"contract op endpoint_key wake_id boot_id request_id owner_epoch session_id capture_id turn media media_grant":
        device_op?"contract op endpoint_key wake_id boot_id request_id owner_epoch session_id capture_id turn device":
        preview?"contract op endpoint_key wake_id boot_id request_id owner_epoch session_id capture_id turn pcm_offset":
        "contract op endpoint_key wake_id boot_id request_id owner_epoch session_id capture_id turn"))goto done;
    const char *endpoint=text(r,"endpoint_key"),*wake=text(r,"wake_id"),*boot=text(r,"boot_id"),*id=text(r,"request_id");
    int64_t epoch;
    if(!identifier(endpoint,64,true)||!identifier(wake,32,true)||!identifier(boot,32,true)||!identifier(id,64,false)||
        !integer(r,"owner_epoch",!strcmp(op,"available")?0:1,UINT32_MAX,&epoch))goto done;
    memcpy(request.wake.endpoint_key,endpoint,65);memcpy(request.wake.wake_id,wake,33);memcpy(request.wake.boot_id,boot,33);
    if(strcmp(boot,codec->session->boot_id))goto done;
    memcpy(request.wake.host_id,codec->host_id,33);request.wake.owner_epoch=(uint32_t)epoch;memcpy(request.request_id,id,strlen(id)+1);
    echo(out,r,"contract");echo(out,r,"op");echo(out,r,"endpoint_key");echo(out,r,"wake_id");
    echo(out,r,"boot_id");echo(out,r,"request_id");echo(out,r,"owner_epoch");
    if(!wake_op){echo(out,r,"session_id");echo(out,r,"capture_id");echo(out,r,"turn");}
    if(wake_op){
        const cJSON *w=cJSON_GetObjectItemCaseSensitive(r,"wake");int64_t sequence,issued,expires;
        if(!keys(w,"device_id host_id wake_id boot_id sequence endpoint_key issued_unix_ms expires_unix_ms")||
           !text(w,"device_id")||strcmp(text(w,"device_id"),codec->device_id)||!text(w,"host_id")||strcmp(text(w,"host_id"),codec->host_id)||
           !text(w,"wake_id")||strcmp(text(w,"wake_id"),wake)||!text(w,"boot_id")||strcmp(text(w,"boot_id"),boot)||
           !text(w,"endpoint_key")||strcmp(text(w,"endpoint_key"),endpoint)||
           !integer(w,"sequence",1,INT32_MAX,&sequence)||!integer(w,"issued_unix_ms",1,4102444800000LL,&issued)||
           !integer(w,"expires_unix_ms",issued+1,issued+3000,&expires)||wall<issued||(!handed_open&&wall>=expires)||
           (!strcmp(op,"available")&&epoch!=0))goto done;
        request.wake.sequence=(uint32_t)sequence;
        if(handed_open){
            /* The bound mTLS host attests receipt of this exact published wake
             * inside its signed window. Only the single open gets a separate
             * transport deadline; stale observations and replay remain invalid. */
            int64_t received,sent,end;
            if(!keys(handoff,"received_ms issued_ms expires_ms")||
               !integer(handoff,"received_ms",issued,expires-1,&received)||
               !integer(handoff,"issued_ms",received-1000,received+7999,&sent)||
               !integer(handoff,"expires_ms",received+1,received+8000,&end)||
               end<=sent||end>sent+3000||wall<sent||wall>=end)goto done;
        }
        if(!codec->verify_wake||!codec->verify_wake(codec->context,&request.wake,issued,expires)){error="auto_wake_unverified";goto done;}
    }else{
        const char *session=text(r,"session_id"),*capture=text(r,"capture_id");int64_t turn;
        if(!identifier(session,32,true)||!identifier(capture,32,true)||!integer(r,"turn",1,AS_TURNS,&turn))goto done;
        memcpy(request.session_id,session,33);memcpy(request.capture_id,capture,33);request.turn=(unsigned)turn;
        request.wake.sequence=codec->session->wake.sequence;
        if(strcmp(op,"listen")&&strcmp(id,codec->opening_request)){error="auto_wire_response_scope";goto done;}
        /* Core operation IDs occupy a namespace forbidden to wire IDs. The
         * existing wire keeps the opening ID across capture/release. */
        if(!strcmp(op,"capture")||!strcmp(op,"release"))snprintf(request.request_id,65,"@%s%u",op,(unsigned)request.turn);
    }
    auto_session_t *s=codec->session;as_tick(s,now);result=cJSON_CreateObject();as_state_t state=AS_REJECTED;
    if(device_op){
        state=as_status(s,&request,now);
        const cJSON *device=cJSON_GetObjectItemCaseSensitive(r,"device");
        const char *device_action=text(device,"op");
        bool allowed=device_action&&(!strcmp(device_action,"directory")||!strcmp(device_action,"execute")||
            !strcmp(device_action,"learn")||!strcmp(device_action,"learn_status")||!strcmp(device_action,"commit")||
            !strcmp(device_action,"cancel")||!strcmp(device_action,"speak"));
        bool status=cJSON_IsNull(device);
        if(state==AS_CAPTURED&&s->capture_used&&codec->device_request&&(status||(allowed&&!busy&&!guard))){
            const char *sid=text(device,"session_id"),*cap=text(device,"capture_id");
            if(status||(sid&&cap&&!strcmp(sid,request.session_id)&&!strcmp(cap,request.capture_id))){
                char *body=status?NULL:cJSON_PrintUnformatted(device);
                char *reply=codec->device_request(&s->dialog,body,wall);free(body);
                cJSON *value=reply?cJSON_Parse(reply):NULL;free(reply);
                if(cJSON_IsObject(value)){cJSON_Delete(result);result=value;error=NULL;}
                else cJSON_Delete(value);
            }
        }
    }else if(media_op){
        if(media_request(codec,r,&request,result,now,busy,guard))error=NULL;
    }else if(!strcmp(op,"available")){
        cJSON_AddBoolToObject(result,"available",s->enabled&&s->owner==AS_NONE&&!busy&&!guard&&
            (!s->media||(!pg_live(s->media,now)&&s->media->state!=PG_STOPPING)));error=NULL;
    }else if(!strcmp(op,"open")){
        if(!busy&&!guard)state=as_open(s,&request,120000,now);
        if(state==AS_OPEN&&s->expires_ms>now){
            if(strcmp(codec->opening_request,id))codec->media_expires_ms=now+240000;
            memcpy(codec->opening_request,id,strlen(id)+1);
            cJSON_AddStringToObject(result,"session_id",s->dialog.session_id);cJSON_AddStringToObject(result,"capture_id",s->dialog.capture_id);
            cJSON_AddNumberToObject(result,"turn",s->turn);cJSON_AddNumberToObject(result,"remaining_ms",(double)(s->expires_ms-now));
            cJSON_AddNumberToObject(result,"media_remaining_ms",(double)(codec->media_expires_ms-now));error=NULL;}
    }else if(!strcmp(op,"status")){
        state=as_status(s,&request,now);
        if(state==AS_OPEN||state==AS_CAPTURED||state==AS_LISTENING){
            cJSON_AddStringToObject(result,"owner","cloud");cJSON_AddBoolToObject(result,"active",true);
            cJSON_AddBoolToObject(result,"busy",busy);cJSON_AddBoolToObject(result,"playback_guard",guard);error=NULL;}
    }else if(!strcmp(op,"capture")){
        state=as_capture(s,&request,now);if(state==AS_CAPTURED){cJSON_AddStringToObject(result,"status","ready");error=NULL;}
    }else if(!strcmp(op,"listen")){
        state=as_listen(s,&request,now,busy,guard);if(state==AS_LISTENING){
            cJSON_AddStringToObject(result,"capture_id",s->dialog.capture_id);cJSON_AddNumberToObject(result,"turn",s->turn);error=NULL;}
    }else if(!strcmp(op,"release")){
        state=as_release(s,&request,now);if(state==AS_RELEASED&&!busy&&!guard){
            cJSON_AddStringToObject(result,"status","released");cJSON_AddBoolToObject(result,"busy",false);cJSON_AddBoolToObject(result,"playback_guard",false);error=NULL;}
    }
    if(error)error=state==AS_UNKNOWN?"auto_session_unknown":"auto_session_rejected";
done:
    if(error)cJSON_AddStringToObject(out,"error",error);
    else{cJSON_AddItemToObject(out,"result",result);result=NULL;}
    cJSON_Delete(result);cJSON_Delete(r);char *encoded=cJSON_PrintUnformatted(out);cJSON_Delete(out);return encoded;
}

static bool media_request(as_json_t *c,const cJSON *r,const as_request_t *q,cJSON *out,int64_t now,bool busy,bool guard){
    auto_session_t *s=c->session;playback_group_t *g=s->media;
    const cJSON *grant=cJSON_GetObjectItemCaseSensitive(r,"media_grant"),*m=cJSON_GetObjectItemCaseSensitive(r,"media");
    const cJSON *scope=cJSON_GetObjectItemCaseSensitive(grant,"scope");
    const char *run=text(grant,"run_id");int64_t epoch;char turn[24];snprintf(turn,sizeof(turn),"turn_%u",(unsigned)q->turn);
    if(!g||!c->media_update||!c->media_speak||!c->media_cancel||!c->media_busy||!c->media_guard||
        !keys(grant,"scope run_id dialog_session capture boot_id")||
        !keys(scope,"device gateway household member conversation turn owner_epoch")||
        !identifier(run,96,false)||!text(scope,"device")||strcmp(text(scope,"device"),c->device_id)||
        !text(scope,"gateway")||strcmp(text(scope,"gateway"),c->host_id)||
        !identifier(text(scope,"household"),96,false)||!identifier(text(scope,"member"),96,false)||
        !text(scope,"conversation")||strcmp(text(scope,"conversation"),q->wake.wake_id)||
        !text(scope,"turn")||strcmp(text(scope,"turn"),turn)||
        !integer(scope,"owner_epoch",1,UINT32_MAX,&epoch)||epoch!=q->wake.owner_epoch||
        !text(grant,"dialog_session")||strcmp(text(grant,"dialog_session"),q->session_id)||
        !text(grant,"capture")||strcmp(text(grant,"capture"),q->capture_id)||
        !text(grant,"boot_id")||strcmp(text(grant,"boot_id"),q->wake.boot_id))return false;
    /* Media retains only the captured lease, never a fresh listen/action right. */
    if(strcmp(s->wake.endpoint_key,q->wake.endpoint_key)||strcmp(s->wake.wake_id,q->wake.wake_id)||
        strcmp(s->wake.boot_id,q->wake.boot_id)||strcmp(s->wake.host_id,q->wake.host_id)||
        s->wake.owner_epoch!=q->wake.owner_epoch||strcmp(s->dialog.session_id,q->session_id)||
        strcmp(s->dialog.capture_id,q->capture_id)||s->turn!=q->turn||!s->capture_used||s->release_attempted||
        s->state==AS_UNKNOWN||now>=c->media_expires_ms+3000)return false;
    bool status=!strcmp(text(r,"op"),"media_status");
    const char *op=status?"status":text(m,"op");if(!op)return false;
    if(status){if(!cJSON_IsObject(m)||m->child)return false;}
    else{
        bool begin=!strcmp(op,"begin")||!strcmp(op,"stream_begin"),segment=!strcmp(op,"segment")||!strcmp(op,"stream_segment");int64_t schema;
        if(!keys(m,begin?"schema session_id capture_id group_id run_id op segments duration_ms":
            segment?"schema session_id capture_id group_id run_id op segment_id index text":
            "schema session_id capture_id group_id run_id op")||
            !integer(m,"schema",1,1,&schema)||!text(m,"session_id")||strcmp(text(m,"session_id"),q->session_id)||
            !text(m,"capture_id")||strcmp(text(m,"capture_id"),q->capture_id)||
            !identifier(text(m,"group_id"),32,false)||!text(m,"run_id")||strcmp(text(m,"run_id"),run))return false;
        if(!begin&&(!g->used_capture||strcmp(g->group,text(m,"group_id"))||strcmp(g->run,run)))return false;
    }
    if(g->used_capture&&strcmp(g->run,run))return false;
    c->media_update(now);busy=c->media_busy();guard=c->media_guard();
    if(!strcmp(op,"begin") || !strcmp(op,"stream_begin")){
        int64_t count,duration;
        if(!integer(m,"segments",1,PG_SEGMENTS,&count)||!integer(m,"duration_ms",1,AS_MEDIA_MS,&duration)||
            now+duration>c->media_expires_ms||!as_media_begin(s,q,text(m,"group_id"),run,(unsigned)count,(unsigned)duration,now,busy,guard))return false;
        if(!strcmp(op,"stream_begin")) {
            uint32_t session=0;
            if(!c->media_answer_begin || !c->media_answer_append ||
               !c->media_answer_begin((unsigned)count,(unsigned)duration,&session)) {g->state=PG_ERROR;return false;}
            g->continuous=true;g->answer_session=session;
        }
    }else if(!strcmp(op,"stream_segment")) {
        int64_t index;if(!integer(m,"index",0,PG_SEGMENTS-1,&index))return false;
        int permit=pg_answer_segment(g,text(m,"segment_id"),(unsigned)index,text(m,"text"),now);
        if(permit<0)return false;
        if(permit==1 && !c->media_answer_append((unsigned)index,text(m,"text"))) {g->state=PG_UNKNOWN;return false;}
    }else if(!strcmp(op,"segment")){
        int64_t index;if(!integer(m,"index",0,PG_SEGMENTS-1,&index))return false;
        int permit=pg_segment(g,text(m,"segment_id"),(unsigned)index,text(m,"text"),now,busy,guard);
        if(permit<0)return false;
        if(permit==1){uint32_t session=0;bool accepted=c->media_speak(text(m,"text"),&session);pg_submitted(g,session,accepted);}
    }else if(!strcmp(op,"finish")){
        if(!pg_finish(g,now,busy,guard))return false;
    }else if(!strcmp(op,"stop")){pg_stop(g);c->media_cancel();c->media_update(now);}
    else if(!status)return false;
    pg_state_t state=g->state;pg_segment_t *last=g->used?&g->segments[g->used-1]:NULL;
    if(state==PG_READY&&last&&last->state==PG_PLAYED)state=PG_PLAYED;
    cJSON_AddStringToObject(out,"contract","ferrofluid.playback.group.v1");cJSON_AddNumberToObject(out,"schema",1);
    cJSON_AddStringToObject(out,"boot_id",s->boot_id);cJSON_AddStringToObject(out,"group_id",g->group);
    cJSON_AddStringToObject(out,"run_id",g->run);cJSON_AddStringToObject(out,"segment_id",last?last->id:"");
    cJSON_AddNumberToObject(out,"index",g->used?g->used-1:0);cJSON_AddNumberToObject(out,"tts_session",g->continuous?g->answer_session:last?last->tts_session:0);
    cJSON_AddNumberToObject(out,"pcm_bytes",g->continuous?g->answer_pcm:last?last->pcm_bytes:0);cJSON_AddNumberToObject(out,"segments",g->count);
    cJSON_AddNumberToObject(out,"played_segments",g->played);cJSON_AddStringToObject(out,"status",pg_status(state));
    busy=c->media_busy();guard=c->media_guard();
    cJSON_AddBoolToObject(out,"busy",busy);cJSON_AddBoolToObject(out,"playback_guard",guard);
    cJSON_AddBoolToObject(out,"independent_media_lifetime",true);cJSON_AddBoolToObject(out,"stop_confirmed",true);
    if(c->media_answer_begin && c->media_answer_append)cJSON_AddBoolToObject(out,"continuous_answer",true);
    cJSON_AddNumberToObject(out,"max_segments",PG_SEGMENTS);cJSON_AddNumberToObject(out,"segment_bytes",PG_TEXT_BYTES);
    return true;
}
