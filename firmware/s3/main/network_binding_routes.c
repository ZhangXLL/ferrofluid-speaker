#include "network_binding_routes.h"
#include "cJSON.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static bool fields(const cJSON *,const char *const *,size_t);
static bool hex(const char *,size_t);
static bool text(const cJSON *,const char *,char *,size_t,bool);
static bool integer(const cJSON *,const char *,int64_t *,int64_t,int64_t);
static bool transcript(const cJSON *,nb_transcript_t *);
static cJSON *parse(const uint8_t *,size_t);
static cJSON *query(const nb_store_t *);
static cJSON *receipt(const nb_receipt_t *);
static cJSON *current(nb_routes_t *,const cJSON *,int64_t,const char **);
static cJSON *admission(nb_routes_t *,const cJSON *,int64_t);
static nb_result_t write_reply(cJSON *,const char *,char *,size_t,size_t *,nb_result_t);

nb_result_t nb_routes_init(nb_routes_t *r,nb_store_t *s,const char *device_key,const char *host_id,
        const char *host_key,uint32_t session,int64_t (*clock)(void *),bool (*local)(void *),void *context) {
    if(!r||!s||!hex(device_key,64)||!hex(host_id,32)||!hex(host_key,64)||!clock||!local)return NB_REJECTED;
    memset(r,0,sizeof(*r));r->store=s;r->session_id=session;r->now_ms=clock;r->local_confirmed=local;r->context=context;
    memcpy(r->device_key,device_key,65);memcpy(r->host_id,host_id,33);memcpy(r->host_key,host_key,65);return NB_OK;
}

nb_result_t nb_routes_dispatch(nb_routes_t *r,nb_route_auth_t auth,uint32_t session,const uint8_t *raw,size_t size,
        char *out,size_t capacity,size_t *written) {
    *written=0;
    if(!r||!out||capacity<128)return NB_REJECTED;
    if((auth!=NB_ROUTE_SECURITY2&&auth!=NB_ROUTE_MTLS)||session!=r->session_id)
        return write_reply(NULL,"NET_SECURITY2_AUTHENTICATION_REQUIRED",out,capacity,written,NB_REJECTED);
    if(!raw||size<2||size>NB_ROUTE_MAX_BYTES)
        return write_reply(NULL,"NET_SECURITY2_PAYLOAD_LIMIT",out,capacity,written,NB_REJECTED);
    if(r->store->blocked)return write_reply(NULL,"NET_PAIRING_STORE_UNKNOWN",out,capacity,written,NB_UNKNOWN);
    char op=(char)raw[0];cJSON *request=NULL,*reply=NULL;nb_result_t result=NB_REJECTED;
    const char *error="NET_SECURITY2_REQUEST_INVALID";int64_t now=r->now_ms(r->context);
    if(op=='Q') {
        char pair[33]={0};
        if(size!=33)goto done;
        memcpy(pair,raw+1,32);
        if(!hex(pair,32))goto done;
        if(strcmp(pair,r->store->record.pairing_id)){error="NET_PAIRING_NOT_FOUND";goto done;}
        const nb_transcript_t *t=&r->store->record.pending;
        if(t->host_id[0]&&strcmp(t->host_id,r->host_id)){error="NET_SECURITY2_IDENTITY_MISMATCH";goto done;}
        reply=query(r->store);result=NB_OK;goto done;
    }
    request=parse(raw+1,size-1);if(!request)goto done;
    if(op=='P'&&auth==NB_ROUTE_SECURITY2) {
        nb_transcript_t t={0};if(!transcript(request,&t))goto done;
        if(strcmp(t.device_key,r->device_key)||strcmp(t.host_key,r->host_key)||strcmp(t.host_id,r->host_id)||
           (r->expected_device_nonce[0]&&strcmp(t.device_nonce,r->expected_device_nonce))) {
            error="NET_SECURITY2_IDENTITY_MISMATCH";goto done;
        }
        error="NET_PAIRING_REJECTED";result=nb_prepare(r->store,&t,true,now);
        if(result==NB_OK){reply=cJSON_CreateObject();cJSON_AddStringToObject(reply,"transcript_sha256",t.digest);
            cJSON_AddStringToObject(reply,"device_key",t.device_key);cJSON_AddStringToObject(reply,"host_key",t.host_key);
            cJSON_AddStringToObject(reply,"device_nonce",t.device_nonce);cJSON_AddStringToObject(reply,"host_nonce",t.host_nonce);}
    } else if(op=='C'&&auth==NB_ROUTE_SECURITY2) {
        static const char *const keys[]={"role","pairing_id","transcript_sha256","binding_epoch"};
        nb_receipt_t peer={0},own={0};char role[7];int64_t epoch;
        if(!fields(request,keys,4)||!text(request,"role",role,sizeof(role),false)||strcmp(role,"host")||
           !text(request,"pairing_id",peer.pairing_id,sizeof(peer.pairing_id),true)||
           !text(request,"transcript_sha256",peer.digest,sizeof(peer.digest),true)||
           !integer(request,"binding_epoch",&epoch,1,UINT32_MAX))goto done;
        if(!r->local_confirmed(r->context)){error="NET_PAIRING_LOCAL_CONFIRMATION_REQUIRED";goto done;}
        if(strcmp(r->store->record.pending.host_id,r->host_id)||strcmp(r->store->record.pending.host_key,r->host_key)){
            error="NET_SECURITY2_IDENTITY_MISMATCH";goto done;}
        peer.binding_epoch=(uint32_t)epoch;peer.role=NB_ROLE_HOST;
        error="NET_PAIRING_REJECTED";result=nb_confirm_peer(r->store,&peer,true,now);
        if(result==NB_OK)result=nb_confirm_local(r->store,peer.pairing_id,peer.digest,true,now,&own);
        if(result==NB_OK)reply=receipt(&own);
    } else if(op=='U'&&auth==NB_ROUTE_MTLS) {
        reply=current(r,request,now,&error);if(reply)result=NB_OK;
    } else if(op=='A'&&auth==NB_ROUTE_MTLS) {
        reply=admission(r,request,now);if(reply)result=NB_OK;else error="NET_ADMISSION_NOT_CURRENT";
    } else if(op=='R'&&auth==NB_ROUTE_MTLS) {
        static const char *const keys[]={"pairing_id","binding_epoch"};char pair[33];int64_t epoch;
        const nb_transcript_t *t=&r->store->record.active;
        if(!fields(request,keys,2)||!text(request,"pairing_id",pair,sizeof(pair),true)||
           !integer(request,"binding_epoch",&epoch,1,UINT32_MAX))goto done;
        if(!nb_current(r->store,t)||strcmp(t->host_id,r->host_id)||strcmp(t->host_key,r->host_key)||
           strcmp(t->pairing_id,pair)||t->binding_epoch!=(uint32_t)epoch){error="NET_TLS_BINDING_NOT_CURRENT";goto done;}
        if(!r->local_confirmed(r->context)){error="NET_PAIRING_LOCAL_CONFIRMATION_REQUIRED";goto done;}
        result=nb_revoke(r->store,true);if(result==NB_OK){reply=cJSON_CreateObject();cJSON_AddStringToObject(reply,"state","revoked");
            cJSON_AddNumberToObject(reply,"binding_epoch",r->store->record.epoch);}
    } else error="NET_SECURITY2_OPERATION_INVALID";
done:
    cJSON_Delete(request);
    if(result==NB_OK&&!reply){result=NB_UNKNOWN;error="NET_PAIRING_RESPONSE_ALLOCATION";}
    if(result==NB_UNKNOWN)error="NET_PAIRING_STORE_UNKNOWN";
    return write_reply(reply,error,out,capacity,written,result);
}

static bool hex(const char *s,size_t n){
    if(!s||strlen(s)!=n)return false;
    for(size_t i=0;i<n;++i)if(!((s[i]>='0'&&s[i]<='9')||(s[i]>='a'&&s[i]<='f')))return false;
    return true;
}
static bool fields(const cJSON *object,const char *const *keys,size_t count){
    if(!cJSON_IsObject(object)||cJSON_GetArraySize(object)!=(int)count)return false;
    const cJSON *item;
    cJSON_ArrayForEach(item,object){
        bool known=false;
        for(size_t i=0;i<count;++i)if(!strcmp(item->string,keys[i]))known=true;
        if(!known)return false;
        for(const cJSON *other=item->next;other;other=other->next)if(!strcmp(item->string,other->string))return false;
    }
    return true;
}
static bool text(const cJSON *object,const char *key,char *out,size_t capacity,bool is_hex){
    const cJSON *value=cJSON_GetObjectItemCaseSensitive(object,key);
    if(!cJSON_IsString(value)||!value->valuestring||strlen(value->valuestring)>=capacity)return false;
    if(is_hex&&!hex(value->valuestring,capacity-1))return false;
    strcpy(out,value->valuestring);return true;
}
static bool integer(const cJSON *object,const char *key,int64_t *out,int64_t low,int64_t high){
    const cJSON *value=cJSON_GetObjectItemCaseSensitive(object,key);
    if(!cJSON_IsNumber(value)||!isfinite(value->valuedouble)||value->valuedouble<(double)low||
       value->valuedouble>(double)high||floor(value->valuedouble)!=value->valuedouble)return false;
    *out=(int64_t)value->valuedouble;return true;
}
static bool transcript(const cJSON *object,nb_transcript_t *t){
    static const char *const keys[]={"schema","pairing_id","device_id","host_id","broker_id","binding_epoch",
        "device_key","host_key","broker_key","device_nonce","host_nonce","tls_name","issued_unix_ms","expires_unix_ms","permission"};
    int64_t schema,epoch;char permission[18];
    if(!fields(object,keys,15)||!integer(object,"schema",&schema,1,1)||
       !integer(object,"binding_epoch",&epoch,1,UINT32_MAX)||
       !integer(object,"issued_unix_ms",&t->issued_ms,1,9007199254740991LL)||
       !integer(object,"expires_unix_ms",&t->expires_ms,1,9007199254740991LL)||
       !text(object,"pairing_id",t->pairing_id,sizeof(t->pairing_id),true)||
       !text(object,"device_id",t->device_id,sizeof(t->device_id),true)||
       !text(object,"host_id",t->host_id,sizeof(t->host_id),true)||
       !text(object,"broker_id",t->broker_id,sizeof(t->broker_id),true)||
       !text(object,"device_key",t->device_key,sizeof(t->device_key),true)||
       !text(object,"host_key",t->host_key,sizeof(t->host_key),true)||
       !text(object,"broker_key",t->broker_key,sizeof(t->broker_key),true)||
       !text(object,"device_nonce",t->device_nonce,sizeof(t->device_nonce),true)||
       !text(object,"host_nonce",t->host_nonce,sizeof(t->host_nonce),true)||
       !text(object,"tls_name",t->tls_name,sizeof(t->tls_name),false)||
       !text(object,"permission",permission,sizeof(permission),false)||strcmp(permission,"configure_connect"))return false;
    size_t label=0;bool dot=false;
    for(size_t i=0;t->tls_name[i];++i){char c=t->tls_name[i];
        if(c=='.'){if(!label||t->tls_name[i-1]=='-')return false;label=0;dot=true;}
        else{if(!((c>='a'&&c<='z')||(c>='0'&&c<='9')||(c=='-'&&label)))return false;if(++label>63)return false;}}
    if(!dot||!label||t->tls_name[strlen(t->tls_name)-1]=='-'||t->expires_ms<=t->issued_ms||t->expires_ms-t->issued_ms>NB_WINDOW_MS)return false;
    t->binding_epoch=(uint32_t)epoch;
    char canonical[2048];int n=snprintf(canonical,sizeof(canonical),
        "{\"binding_epoch\":%u,\"broker_id\":\"%s\",\"broker_key\":\"%s\",\"device_id\":\"%s\",\"device_key\":\"%s\",\"device_nonce\":\"%s\",\"expires_unix_ms\":%lld,\"host_id\":\"%s\",\"host_key\":\"%s\",\"host_nonce\":\"%s\",\"issued_unix_ms\":%lld,\"pairing_id\":\"%s\",\"permission\":\"configure_connect\",\"schema\":1,\"tls_name\":\"%s\"}",
        (unsigned)t->binding_epoch,t->broker_id,t->broker_key,t->device_id,t->device_key,t->device_nonce,
        (long long)t->expires_ms,t->host_id,t->host_key,t->host_nonce,(long long)t->issued_ms,t->pairing_id,t->tls_name);
    unsigned char digest[32];if(n<0||(size_t)n>=sizeof(canonical)||nb_route_sha256((const unsigned char *)canonical,(size_t)n,digest))return false;
    static const char chars[]="0123456789abcdef";
    for(size_t i=0;i<32;++i){t->digest[i*2]=chars[digest[i]>>4];t->digest[i*2+1]=chars[digest[i]&15];}return true;
}
static cJSON *parse(const uint8_t *raw,size_t size){
    unsigned depth=0;bool quoted=false;
    for(size_t i=0;i<size;++i){unsigned char c=raw[i];
        /* The schema contains ASCII identifiers only; escaped/NUL strings are rejected. */
        if(c==0||c=='\\'||c>127)return NULL;
        if(c=='"')quoted=!quoted;
        if(!quoted&&(c=='-'||(c>='0'&&c<='9'))&&
           (i==0||(raw[i-1]!='-'&&(raw[i-1]<'0'||raw[i-1]>'9')))){
            size_t end=i+(c=='-');if(end>=size||raw[end]<'0'||raw[end]>'9')return NULL;
            size_t first=end;while(end<size&&raw[end]>='0'&&raw[end]<='9')++end;
            if((raw[first]=='0'&&end-first>1)||(end<size&&(raw[end]=='.'||raw[end]=='e'||raw[end]=='E')))return NULL;
        }
        if(!quoted&&(c=='{'||c=='[')){if(++depth>8)return NULL;}
        if(!quoted&&(c=='}'||c==']')){if(!depth)return NULL;--depth;}
    }
    if(depth||quoted)return NULL;
    const char *end=NULL;cJSON *value=cJSON_ParseWithLengthOpts((const char *)raw,size,&end,0);
    while(end&&(size_t)(end-(const char *)raw)<size&&(*end==' '||*end=='\t'||*end=='\r'||*end=='\n'))++end;
    if(end!=(const char *)raw+size){cJSON_Delete(value);return NULL;}
    if(!cJSON_IsObject(value)){cJSON_Delete(value);return NULL;}return value;
}
static cJSON *query(const nb_store_t *s){
    static const char *const names[]={"empty","window","pending","committed","bound","interrupted","failed","revoked","cancelled"};
    const nb_record_t *r=&s->record;cJSON *out=cJSON_CreateObject();
    cJSON_AddStringToObject(out,"pairing_id",r->pairing_id);cJSON_AddStringToObject(out,"state",names[nb_status(s)]);
    if(r->pending.digest[0]){cJSON_AddStringToObject(out,"digest",r->pending.digest);cJSON_AddNumberToObject(out,"binding_epoch",r->pending.binding_epoch);}
    else{cJSON_AddNullToObject(out,"digest");cJSON_AddNullToObject(out,"binding_epoch");}
    cJSON_AddNumberToObject(out,"issued_unix_ms",(double)r->issued_ms);cJSON_AddNumberToObject(out,"expires_unix_ms",(double)r->expires_ms);
    cJSON_AddNumberToObject(out,"failures",r->failures);cJSON_AddBoolToObject(out,"local_confirmed",r->local_confirmed);
    cJSON_AddBoolToObject(out,"peer_confirmed",r->peer_confirmed);return out;
}
static cJSON *receipt(const nb_receipt_t *r){
    cJSON *out=cJSON_CreateObject();cJSON_AddStringToObject(out,"role","device");cJSON_AddStringToObject(out,"pairing_id",r->pairing_id);
    cJSON_AddStringToObject(out,"transcript_sha256",r->digest);cJSON_AddNumberToObject(out,"binding_epoch",r->binding_epoch);return out;
}
static cJSON *current(nb_routes_t *r,const cJSON *request,int64_t now,const char **error){
    static const char *const keys[]={"schema","kind","host_id","device_id","binding_epoch","transcript_sha256","nonce","issued_ms","expires_ms"};
    const nb_transcript_t *t=&r->store->record.active;
    char kind[32],host[33],device[13],digest[65],nonce[33];int64_t schema,epoch,issued,expires;
    *error="NET_TLS_BINDING_NOT_CURRENT";
    if(!fields(request,keys,9)||!text(request,"kind",kind,sizeof(kind),false)||strcmp(kind,"binding_current_request")||
       !integer(request,"schema",&schema,1,1)||!integer(request,"binding_epoch",&epoch,1,UINT32_MAX)||
       !integer(request,"issued_ms",&issued,1,9007199254740991LL)||!integer(request,"expires_ms",&expires,1,9007199254740991LL)||
       !text(request,"host_id",host,sizeof(host),true)||!text(request,"device_id",device,sizeof(device),true)||
       !text(request,"transcript_sha256",digest,sizeof(digest),true)||!text(request,"nonce",nonce,sizeof(nonce),true)||
       strcmp(host,r->host_id)||strcmp(host,t->host_id)||strcmp(device,t->device_id)||strcmp(digest,t->digest)||
       strcmp(t->host_key,r->host_key)||strcmp(t->device_key,r->device_key)||t->binding_epoch!=(uint32_t)epoch||
       !nb_current(r->store,t)||expires<=issued||expires-issued>3000)return NULL;
    if(issued>now){*error="NET_TLS_CURRENT_NOT_YET_VALID";return NULL;}
    if(now>=expires){*error="NET_TLS_CURRENT_EXPIRED";return NULL;}
    int slot=-1;
    for(unsigned i=0;i<8;++i){
        if(r->nonce_expires_ms[i]>now&&!strcmp(r->current_nonces[i],nonce)){
            *error="NET_TLS_CURRENT_NONCE_REJECTED";return NULL;}
        if(r->nonce_expires_ms[i]<=now)slot=(int)i;
    }
    if(slot<0){*error="NET_TLS_CURRENT_NONCE_REJECTED";return NULL;}
    memcpy(r->current_nonces[slot],nonce,33);r->nonce_expires_ms[slot]=expires;
    cJSON *out=cJSON_Duplicate(request,1);cJSON_ReplaceItemInObjectCaseSensitive(out,"kind",cJSON_CreateString("binding_current_response"));
    cJSON_AddStringToObject(out,"server_spki",r->device_key);cJSON_AddStringToObject(out,"client_spki",r->host_key);return out;
}
static cJSON *admission(nb_routes_t *r,const cJSON *request,int64_t now){
    static const char *const keys[]={"schema","kind","host_id","device_id","binding_epoch","transcript_sha256","nonce","issued_ms","expires_ms","admission_id","sequence"};
    char kind[40],id[33];int64_t sequence;
    if(!fields(request,keys,11)||!text(request,"kind",kind,sizeof(kind),false)||
            strcmp(kind,"transport_admission_request")||!text(request,"admission_id",id,sizeof(id),true)||
            !integer(request,"sequence",&sequence,1,UINT32_MAX)||!hex(r->boot_id,32))return NULL;
    if(sequence==1){
        if((r->admission_refresh_ms>now&&r->admission_expires_ms>now)||!strcmp(id,r->admission_id))return NULL;
    }else if(strcmp(id,r->admission_id)||sequence!=(int64_t)r->admission_sequence+1||
            now>=r->admission_refresh_ms||now>=r->admission_expires_ms)return NULL;
    cJSON *query=cJSON_Duplicate(request,1);
    cJSON_DeleteItemFromObjectCaseSensitive(query,"admission_id");cJSON_DeleteItemFromObjectCaseSensitive(query,"sequence");
    cJSON_ReplaceItemInObjectCaseSensitive(query,"kind",cJSON_CreateString("binding_current_request"));
    const char *error; cJSON *proof=current(r,query,now,&error);cJSON_Delete(query);if(!proof)return NULL;cJSON_Delete(proof);
    if(sequence==1){memcpy(r->admission_id,id,33);r->admission_expires_ms=now+240000;}
    r->admission_sequence=(uint32_t)sequence;r->admission_refresh_ms=now+10000;
    cJSON *out=cJSON_Duplicate(request,1);
    cJSON_ReplaceItemInObjectCaseSensitive(out,"kind",cJSON_CreateString("transport_admission_response"));
    cJSON_AddStringToObject(out,"boot_id",r->boot_id);cJSON_AddStringToObject(out,"server_spki",r->device_key);
    cJSON_AddStringToObject(out,"client_spki",r->host_key);
    cJSON_AddNumberToObject(out,"remaining_ms",(double)(r->admission_expires_ms-now));
    cJSON_AddNumberToObject(out,"refresh_ms",10000);cJSON_AddBoolToObject(out,"business_admitted",false);return out;
}
static nb_result_t write_reply(cJSON *reply,const char *error,char *out,size_t capacity,size_t *written,nb_result_t result){
    if(result!=NB_OK){cJSON_Delete(reply);reply=cJSON_CreateObject();cJSON_AddStringToObject(reply,"error",error);}
    char *encoded=cJSON_PrintUnformatted(reply);cJSON_Delete(reply);
    if(!encoded)return NB_UNKNOWN;
    size_t n=strlen(encoded);
    if(n>=capacity){cJSON_free(encoded);return NB_UNKNOWN;}
    memcpy(out,encoded,n+1);*written=n;cJSON_free(encoded);return result;
}
