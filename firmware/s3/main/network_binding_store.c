#include "network_binding_store.h"
#include <string.h>

static nb_result_t persist(nb_store_t *,nb_record_t *);
static uint32_t checksum(const nb_record_t *);
static bool live(const nb_record_t *,int64_t);
static bool same(const nb_transcript_t *,const nb_transcript_t *);
static bool id(const char *,size_t);
static bool transcript_valid(const nb_transcript_t *);
static void bind_record(nb_record_t *);
static nb_result_t failure(nb_store_t *,nb_record_t *,int64_t);

nb_result_t nb_open(nb_store_t *s,const char device[13],nb_io_t io) {
    memset(s,0,sizeof(*s));s->io=io;s->blocked=true;
    if(!id(device,12)||!io.load||!io.save)return NB_REJECTED;
    nb_record_t value={0};nb_result_t result=io.load(io.context,&value,sizeof(value));
    if(result==NB_NOT_FOUND){
        value.version=1;value.size=(uint32_t)sizeof(value);memcpy(value.device_id,device,13);
        return persist(s,&value);
    }
    if(result!=NB_OK||value.version!=1||value.size!=sizeof(value)||
       value.checksum!=checksum(&value)||strcmp(value.device_id,device)||value.state>NB_CANCELLED)return NB_UNKNOWN;
    s->record=value;s->blocked=false;
    if(value.state==NB_WINDOW||value.state==NB_PENDING||value.state==NB_COMMITTED){
        value.state=NB_INTERRUPTED;return persist(s,&value);
    }
    return NB_OK;
}

nb_result_t nb_window(nb_store_t *s,const char pair[33],int64_t issued,int64_t expires,bool local,int64_t now) {
    if(s->blocked)return NB_UNKNOWN;
    if(!local||!id(pair,32)||issued<1||now<issued||expires<=now||expires-issued>NB_WINDOW_MS)return NB_REJECTED;
    nb_record_t value=s->record;
    if(!strcmp(value.pairing_id,pair))return value.issued_ms==issued&&value.expires_ms==expires?NB_OK:NB_REJECTED;
    if(now<value.cooldown_ms||(live(&value,now)&&value.state!=NB_BOUND)||
       (value.has_active&&!strcmp(value.active.pairing_id,pair)))return NB_REJECTED;
    memcpy(value.pairing_id,pair,33);value.issued_ms=issued;value.expires_ms=expires;
    value.state=NB_WINDOW;value.failures=value.local_confirmed=value.peer_confirmed=0;
    memset(&value.pending,0,sizeof(value.pending));return persist(s,&value);
}

nb_result_t nb_prepare(nb_store_t *s,const nb_transcript_t *t,bool authenticated,int64_t now) {
    if(s->blocked)return NB_UNKNOWN;
    if(!transcript_valid(t))return NB_REJECTED;
    nb_record_t value=s->record;
    if(!authenticated||strcmp(value.pairing_id,t->pairing_id))return failure(s,&value,now);
    if(value.pending.digest[0]){
        if(!same(&value.pending,t))return failure(s,&value,now);
        if(value.state==NB_BOUND)return NB_OK;
        return live(&value,now)?NB_OK:NB_REJECTED;
    }
    if(!live(&value,now)||strcmp(value.device_id,t->device_id)||
       value.issued_ms!=t->issued_ms||value.expires_ms!=t->expires_ms||t->binding_epoch<=value.epoch)return failure(s,&value,now);
    value.pending=*t;value.state=NB_PENDING;return persist(s,&value);
}

nb_result_t nb_confirm_local(nb_store_t *s,const char pair[33],const char digest[65],bool local,int64_t now,nb_receipt_t *out) {
    if(s->blocked)return NB_UNKNOWN;
    if(!local||!id(pair,32)||!id(digest,64)||!out)return NB_REJECTED;
    nb_record_t value=s->record;
    if(strcmp(value.pairing_id,pair)||strcmp(value.pending.digest,digest)||
       (value.state!=NB_BOUND&&!live(&value,now)))return NB_REJECTED;
    if(value.state!=NB_BOUND){
        value.local_confirmed=1;value.state=NB_COMMITTED;
        if(value.peer_confirmed)bind_record(&value);
        nb_result_t result=persist(s,&value);if(result!=NB_OK)return result;
    }
    memcpy(out->pairing_id,pair,33);memcpy(out->digest,digest,65);out->binding_epoch=value.pending.binding_epoch;out->role=NB_ROLE_DEVICE;
    return NB_OK;
}

nb_result_t nb_confirm_peer(nb_store_t *s,const nb_receipt_t *r,bool authenticated,int64_t now) {
    if(s->blocked)return NB_UNKNOWN;
    if(!id(r->pairing_id,32)||!id(r->digest,64)||!r->binding_epoch)return NB_REJECTED;
    nb_record_t value=s->record;
    if(!authenticated||r->role!=NB_ROLE_HOST||strcmp(value.pairing_id,r->pairing_id)||strcmp(value.pending.digest,r->digest)||
       value.pending.binding_epoch!=r->binding_epoch)return failure(s,&value,now);
    if(value.state==NB_BOUND)return NB_OK;
    if(!live(&value,now)||!value.pending.digest[0])return NB_REJECTED;
    value.peer_confirmed=1;if(value.local_confirmed)bind_record(&value);
    return persist(s,&value);
}

nb_result_t nb_revoke(nb_store_t *s,bool local) {
    if(s->blocked)return NB_UNKNOWN;
    if(!local||s->record.epoch==UINT32_MAX)return NB_REJECTED;
    nb_record_t value=s->record;value.tombstone=++value.epoch;value.has_active=0;value.state=NB_REVOKED;
    value.local_confirmed=value.peer_confirmed=0;return persist(s,&value);
}

nb_result_t nb_cancel(nb_store_t *s,bool local) {
    if(s->blocked)return NB_UNKNOWN;
    if(!local)return NB_REJECTED;
    if(s->record.state!=NB_WINDOW&&s->record.state!=NB_PENDING&&s->record.state!=NB_COMMITTED)return NB_OK;
    nb_record_t value=s->record;value.state=NB_CANCELLED;return persist(s,&value);
}

bool nb_current(const nb_store_t *s,const nb_transcript_t *t) {
    return !s->blocked&&s->record.has_active&&s->record.epoch==t->binding_epoch&&
        t->binding_epoch>s->record.tombstone&&same(&s->record.active,t);
}
nb_state_t nb_status(const nb_store_t *s){return s->blocked?NB_INTERRUPTED:(nb_state_t)s->record.state;}

static nb_result_t persist(nb_store_t *s,nb_record_t *value) {
    value->checksum=checksum(value);nb_result_t result=s->io.save(s->io.context,value,sizeof(*value));
    if(result==NB_OK){s->record=*value;s->blocked=false;}
    else if(result==NB_UNKNOWN)s->blocked=true;
    return result;
}
static uint32_t checksum(const nb_record_t *value) {
    const unsigned char *p=(const unsigned char *)value;uint32_t hash=2166136261u;
    for(size_t i=0;i<sizeof(*value);++i){
        unsigned char b=i>=offsetof(nb_record_t,checksum)&&i<offsetof(nb_record_t,checksum)+sizeof(value->checksum)?0:p[i];
        hash=(hash^b)*16777619u;
    }
    return hash;
}
static bool live(const nb_record_t *r,int64_t now) {
    return (r->state==NB_WINDOW||r->state==NB_PENDING||r->state==NB_COMMITTED)&&
        r->issued_ms<=now&&now<r->expires_ms&&now>=r->cooldown_ms;
}
static bool same(const nb_transcript_t *a,const nb_transcript_t *b) {
    return !strcmp(a->pairing_id,b->pairing_id)&&!strcmp(a->digest,b->digest)&&a->binding_epoch==b->binding_epoch&&
        !strcmp(a->device_id,b->device_id)&&!strcmp(a->host_id,b->host_id)&&!strcmp(a->broker_id,b->broker_id)&&
        !strcmp(a->device_key,b->device_key)&&!strcmp(a->host_key,b->host_key)&&!strcmp(a->broker_key,b->broker_key)&&
        !strcmp(a->device_nonce,b->device_nonce)&&!strcmp(a->host_nonce,b->host_nonce)&&!strcmp(a->tls_name,b->tls_name)&&
        a->issued_ms==b->issued_ms&&a->expires_ms==b->expires_ms;
}
static bool id(const char *text,size_t n) {
    if(text[n])return false;
    for(size_t i=0;i<n;++i)if(!((text[i]>='0'&&text[i]<='9')||(text[i]>='a'&&text[i]<='f')))return false;
    return true;
}
static bool transcript_valid(const nb_transcript_t *t) {
    return id(t->pairing_id,32)&&id(t->device_id,12)&&id(t->host_id,32)&&id(t->broker_id,32)&&
        id(t->device_key,64)&&id(t->host_key,64)&&id(t->broker_key,64)&&id(t->digest,64)&&
        id(t->device_nonce,32)&&id(t->host_nonce,32)&&memchr(t->tls_name,0,sizeof(t->tls_name))&&
        t->tls_name[0]&&t->binding_epoch&&t->issued_ms>0&&t->expires_ms>t->issued_ms&&t->expires_ms-t->issued_ms<=NB_WINDOW_MS;
}
static void bind_record(nb_record_t *value) {
    value->active=value->pending;value->epoch=value->pending.binding_epoch;value->has_active=1;value->state=NB_BOUND;
}
static nb_result_t failure(nb_store_t *s,nb_record_t *value,int64_t now) {
    if(value->state!=NB_WINDOW&&value->state!=NB_PENDING&&value->state!=NB_COMMITTED)return NB_REJECTED;
    if(value->failures<NB_FAILURES)++value->failures;
    if(value->failures==NB_FAILURES){value->state=NB_FAILED;value->cooldown_ms=now+NB_COOLDOWN_MS;}
    nb_result_t result=persist(s,value);return result==NB_OK?NB_REJECTED:result;
}
