#include "auto_session.h"
#include <string.h>

static bool media_owns(const auto_session_t *s, int64_t now);
static bool same_wake(const as_wake_t *a, const as_wake_t *b);
static bool scope(const auto_session_t *s, const as_request_t *r);
static int previous(const auto_session_t *s, const as_request_t *r, as_op_t op);
static as_state_t record(auto_session_t *s, const as_request_t *r, as_op_t op, as_state_t result);
static bool available(const auto_session_t *s, int64_t now);

void as_init(auto_session_t *s, const char boot[33], bool enabled,
             const as_ports_t *ports, playback_group_t *media) {
    memset(s, 0, sizeof(*s));
    memcpy(s->boot_id, boot, 33);
    s->enabled=enabled; s->ports=*ports; s->media=media;
}

bool as_local_acquire(auto_session_t *s, int64_t now, bool busy, bool guard) {
    as_tick(s, now);
    if(s->owner!=AS_NONE || media_owns(s,now) || busy || guard)return false;
    s->owner=AS_LOCAL; return true;
}
void as_local_release(auto_session_t *s) { if(s->owner==AS_LOCAL)s->owner=AS_NONE; }

as_state_t as_open(auto_session_t *s, const as_request_t *r, unsigned remaining, int64_t now) {
    as_tick(s, now);
    int old=previous(s,r,AS_OP_OPEN);
    if(old>=0)return same_wake(&s->wake,&r->wake)?
        (s->state==AS_EXPIRED?AS_EXPIRED:s->operations[old].result):AS_REJECTED;
    if(old==-2 || !s->enabled || strcmp(r->wake.boot_id,s->boot_id) ||
       s->owner!=AS_NONE || media_owns(s,now) ||
       (same_wake(&s->wake,&r->wake) && s->state==AS_UNKNOWN) ||
       !remaining || remaining>AS_ACTION_MS || !s->ports.claim_wake ||
       !s->ports.open || !s->ports.status || !s->ports.capture_once ||
       !s->ports.listen || !s->ports.release)return AS_REJECTED;
    s->used=0;
    as_port_result_t claimed=s->ports.claim_wake(s->ports.context,&r->wake);
    s->wake=r->wake;
    if(claimed==AS_PORT_UNKNOWN)s->owner=AS_CLOUD;
    if(claimed!=AS_PORT_OK)
        return record(s,r,AS_OP_OPEN,s->state=claimed==AS_PORT_UNKNOWN?AS_UNKNOWN:AS_REJECTED);
    s->used=0; s->expires_ms=now+remaining; s->owner=AS_CLOUD;
    s->capture_used=false; s->listen_attempted=false; s->release_attempted=false;s->turn=1;
    as_port_result_t result=s->ports.open(s->ports.context,&r->wake,s->expires_ms,&s->dialog);
    if(result==AS_PORT_REJECTED)s->owner=AS_NONE;
    s->state=result==AS_PORT_OK?AS_OPEN:result==AS_PORT_UNKNOWN?AS_UNKNOWN:AS_REJECTED;
    return record(s,r,AS_OP_OPEN,s->state);
}

as_state_t as_status(auto_session_t *s, const as_request_t *r, int64_t now) {
    as_tick(s,now);
    if(!scope(s,r))return AS_REJECTED;
    if(s->state==AS_UNKNOWN || s->state==AS_EXPIRED || s->state==AS_RELEASED)return s->state;
    as_dialog_status_t status={0};
    as_port_result_t result=s->ports.status(s->ports.context,&s->dialog,&status);
    if(result!=AS_PORT_OK){s->state=AS_UNKNOWN; return s->state;}
    if(status.released){s->owner=AS_NONE;s->state=AS_RELEASED;}
    else if(status.capture_consumed){s->capture_used=true;s->state=AS_CAPTURED;}
    return s->state;
}

as_state_t as_capture(auto_session_t *s, const as_request_t *r, int64_t now) {
    as_tick(s,now);
    if(!scope(s,r))return AS_REJECTED;
    int old=previous(s,r,AS_OP_CAPTURE);
    if(old>=0)return s->operations[old].result;
    if(old==-2 || !available(s,now) || s->capture_used || s->used==AS_OPERATIONS)return AS_REJECTED;
    s->capture_used=true;
    as_port_result_t result=s->ports.capture_once(s->ports.context,&s->dialog);
    s->state=result==AS_PORT_OK?AS_CAPTURED:result==AS_PORT_UNKNOWN?AS_UNKNOWN:AS_REJECTED;
    return record(s,r,AS_OP_CAPTURE,s->state);
}

as_state_t as_listen(auto_session_t *s, const as_request_t *r, int64_t now, bool busy, bool guard) {
    as_tick(s,now);
    int old=previous(s,r,AS_OP_LISTEN);
    if(old>=0)return same_wake(&s->wake,&r->wake) &&
        !strcmp(s->dialog.session_id,r->session_id)?s->operations[old].result:AS_REJECTED;
    if(!scope(s,r))return AS_REJECTED;
    if(old==-2 || !available(s,now) || s->state!=AS_CAPTURED || !s->capture_used ||
       s->listen_attempted || s->release_attempted || s->turn>=AS_TURNS || busy || guard ||
       !s->media || s->media->state!=PG_COMPLETED ||
       strcmp(s->media->capture,s->dialog.capture_id) || s->used==AS_OPERATIONS)return AS_REJECTED;
    s->listen_attempted=true;
    char next[33]={0};
    as_port_result_t result=s->ports.listen(s->ports.context,&s->dialog,next);
    s->state=result==AS_PORT_OK?AS_LISTENING:result==AS_PORT_UNKNOWN?AS_UNKNOWN:AS_REJECTED;
    as_state_t state=record(s,r,AS_OP_LISTEN,s->state);
    if(result==AS_PORT_OK){memcpy(s->dialog.capture_id,next,33);++s->turn;s->capture_used=false;s->listen_attempted=false;pg_init(s->media);}
    return state;
}

as_state_t as_release(auto_session_t *s, const as_request_t *r, int64_t now) {
    as_tick(s,now);
    if(!scope(s,r))return AS_REJECTED;
    int old=previous(s,r,AS_OP_RELEASE);
    if(old>=0)return s->operations[old].result;
    if(old==-2 || s->used==AS_OPERATIONS || s->state==AS_UNKNOWN ||
       s->state==AS_RELEASED || s->release_attempted)return AS_REJECTED;
    s->release_attempted=true;
    as_port_result_t result=s->ports.release(s->ports.context,&s->dialog);
    s->state=result==AS_PORT_OK?AS_RELEASED:result==AS_PORT_UNKNOWN?AS_UNKNOWN:AS_REJECTED;
    if(result==AS_PORT_OK){s->owner=AS_NONE;if(s->media)pg_stop(s->media);}
    return record(s,r,AS_OP_RELEASE,s->state);
}

bool as_media_begin(auto_session_t *s, const as_request_t *r, const char *group,
                    const char *run, unsigned count, unsigned duration, int64_t now,
                    bool busy, bool guard) {
    as_tick(s,now);
    if(!scope(s,r) || !available(s,now) || s->state!=AS_CAPTURED ||
       !s->capture_used || s->release_attempted || !s->media ||
       busy || guard || !duration || duration>AS_MEDIA_MS)return false;
    return pg_begin(s->media,group,run,s->dialog.capture_id,count,duration,now);
}

void as_tick(auto_session_t *s, int64_t now) {
    if(s->owner==AS_CLOUD && now>=s->expires_ms &&
       s->state!=AS_UNKNOWN && s->state!=AS_RELEASED){
        s->state=AS_EXPIRED;
        /* Media can outlive action permission, but never refresh its deadline. */
        if(!media_owns(s,now))s->owner=AS_NONE;
    }
}
const char *as_state_name(as_state_t state) {
    static const char *names[]={"closed","open","captured","listening","unknown",
        "released","expired","rejected"};
    return names[state];
}

static bool media_owns(const auto_session_t *s, int64_t now) {
    return s->media && (pg_live(s->media,now) || s->media->state==PG_STOPPING);
}
static bool same_wake(const as_wake_t *a, const as_wake_t *b) {
    return !strcmp(a->boot_id,b->boot_id) && !strcmp(a->wake_id,b->wake_id) &&
        !strcmp(a->host_id,b->host_id) && !strcmp(a->endpoint_key,b->endpoint_key) &&
        a->owner_epoch==b->owner_epoch && a->sequence==b->sequence;
}
static bool scope(const auto_session_t *s, const as_request_t *r) {
    return same_wake(&s->wake,&r->wake) && !strcmp(s->dialog.session_id,r->session_id) &&
        !strcmp(s->dialog.capture_id,r->capture_id) && s->turn==r->turn;
}
static int previous(const auto_session_t *s, const as_request_t *r, as_op_t op) {
    for(unsigned i=0;i<s->used;i++)if(!strcmp(s->operations[i].request_id,r->request_id))
        return s->operations[i].op==op && s->operations[i].turn==r->turn &&
            !strcmp(s->operations[i].capture_id,r->capture_id)?(int)i:-2;
    return -1;
}
static as_state_t record(auto_session_t *s, const as_request_t *r, as_op_t op, as_state_t result) {
    as_operation_t *saved=&s->operations[s->used++];
    memcpy(saved->request_id,r->request_id,65);memcpy(saved->capture_id,r->capture_id,33);
    saved->op=op;saved->result=result;saved->turn=r->turn;return result;
}
static bool available(const auto_session_t *s, int64_t now) {
    return s->owner==AS_CLOUD && now<s->expires_ms && s->state!=AS_UNKNOWN &&
        s->state!=AS_RELEASED && s->state!=AS_EXPIRED;
}
