#include "playback_group.h"
#include <string.h>

static bool id_ok(const char *s,size_t cap){
    if(!s||!*s)return false;
    size_t n=0;
    while(n<cap&&s[n]){unsigned char c=(unsigned char)s[n++];
        if(!((c>='a'&&c<='z')||(c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='_'||c=='-'))return false;
    }
    return n<cap;
}
/* Reject overlong/surrogate UTF8 and controls. Byte limit stays the original
 * device 192; text length is never used as a PCM duration guarantee. */
static bool text_ok(const char *s){
    if(!s||!*s)return false;
    size_t n=0;while(n<=PG_TEXT_BYTES&&s[n])++n;
    if(n>PG_TEXT_BYTES)return false;
    for(size_t i=0;i<n;){uint32_t c=(unsigned char)s[i++],min=0;unsigned more=0;
        if(c<128){if(c<32)return false;continue;}
        if(c>=0xc2&&c<=0xdf){more=1;c&=31;min=0x80;}
        else if(c>=0xe0&&c<=0xef){more=2;c&=15;min=0x800;}
        else if(c>=0xf0&&c<=0xf4){more=3;c&=7;min=0x10000;}else return false;
        if(i+more>n)return false;
        while(more--){unsigned char b=(unsigned char)s[i++];if((b&0xc0)!=0x80)return false;c=(c<<6)|(b&63);}
        if(c<min||c>0x10ffff||(c>=0xd800&&c<=0xdfff))return false;
    }return true;
}
void pg_init(playback_group_t *g){memset(g,0,sizeof(*g));}
bool pg_live(const playback_group_t *g,int64_t now){
    return g->used_capture&&now<g->deadline&&(g->state==PG_READY||g->state==PG_PLAYING||g->state==PG_PLAYED);
}
bool pg_begin(playback_group_t *g,const char *id,const char *run,const char *capture,
              unsigned count,unsigned duration_ms,int64_t now){
    if(!id_ok(id,sizeof(g->group))||!id_ok(run,sizeof(g->run))||!id_ok(capture,sizeof(g->capture))
        ||!count||count>PG_SEGMENTS||!duration_ms||duration_ms>PG_WALL_MS||now<0)return false;
    if(g->used_capture)return !strcmp(g->group,id)&&!strcmp(g->run,run)&&!strcmp(g->capture,capture)
        &&g->count==count&&g->duration_ms==duration_ms&&pg_live(g,now);
    memcpy(g->group,id,strlen(id)+1);memcpy(g->run,run,strlen(run)+1);memcpy(g->capture,capture,strlen(capture)+1);
    g->count=count;g->duration_ms=duration_ms;g->deadline=now+duration_ms;g->used_capture=true;g->state=PG_READY;return true;
}
int pg_segment(playback_group_t *g,const char *id,unsigned index,const char *text,int64_t now,bool busy,bool guard){
    if(!id_ok(id,65)||!text_ok(text)||index>=g->count)return -1;
    for(unsigned i=0;i<g->used;i++)if(!strcmp(g->segments[i].id,id))
        return i==index&&!strcmp(g->segments[i].text,text)?0:-1;
    if(g->continuous||!pg_live(g,now)||busy||guard||index!=g->used||g->played!=g->used||g->used>=PG_SEGMENTS)return -1;
    pg_segment_t *s=&g->segments[g->used++];memcpy(s->id,id,strlen(id)+1);memcpy(s->text,text,strlen(text)+1);s->state=PG_PLAYING;
    g->state=PG_PLAYING;g->segment_deadline=now+PG_SEGMENT_MS;
    if(g->segment_deadline>g->deadline)g->segment_deadline=g->deadline;
    return 1;
}
void pg_submitted(playback_group_t *g,uint32_t session,bool accepted){
    if(!g->used)return;
    pg_segment_t *s=&g->segments[g->used-1];
    if(g->state!=PG_PLAYING||s->tts_session)return;
    if(!accepted||!session){g->state=s->state=PG_UNKNOWN;return;}
    for(unsigned i=0;i+1<g->used;i++)if(g->segments[i].tts_session==session){g->state=s->state=PG_UNKNOWN;return;}
    s->tts_session=session;
}
void pg_update(playback_group_t *g,int64_t now,uint32_t session,bool complete,
               bool success,bool cancelled,bool busy,bool guard,uint32_t pcm_bytes){
    if(g->continuous) {
        if(g->state==PG_COMPLETED || g->state==PG_CANCELLED || g->state==PG_ERROR || g->state==PG_UNKNOWN)return;
        if(now>=g->deadline && g->state!=PG_STOPPING){g->state=PG_UNKNOWN;return;}
        if(session!=g->answer_session || !complete) {
            if(now>=g->deadline && g->state!=PG_STOPPING)g->state=PG_UNKNOWN;
            return;
        }
        if(g->state==PG_STOPPING) {if(!busy&&!guard)g->state=PG_CANCELLED;return;}
        if(!success||cancelled||!pcm_bytes||pcm_bytes>g->count*640000u||pcm_bytes%2||g->used!=g->count) {
            g->state=PG_ERROR;return;
        }
        if(!busy&&!guard) {
            g->answer_pcm=pcm_bytes;g->played=g->used;g->state=PG_READY;
            for(unsigned i=0;i<g->used;++i)g->segments[i].state=PG_PLAYED;
        }
        return;
    }
    if(g->state==PG_STOPPING){
        /* Failed synthesis is also terminal. Stop confirms quiescence, not
         * successful playback; busy/guard and the exact session still apply. */
        bool settled=!g->used||(g->segments[g->used-1].tts_session==session&&complete);
        if(settled&&!busy&&!guard)g->state=PG_CANCELLED;
        return;}
    if(!g->used_capture||g->state==PG_COMPLETED||g->state==PG_CANCELLED||g->state==PG_ERROR||g->state==PG_UNKNOWN)return;
    if(now>=g->deadline){g->state=PG_UNKNOWN;return;}
    if(!g->used||g->played==g->used)return;
    pg_segment_t *s=&g->segments[g->used-1];
    if(now>=g->segment_deadline){g->state=s->state=PG_UNKNOWN;return;}
    if(!s->tts_session||session!=s->tts_session||!complete)return;
    if(!success||cancelled||!pcm_bytes||pcm_bytes>640000||pcm_bytes%2){g->state=s->state=PG_ERROR;return;}
    s->pcm_bytes=pcm_bytes;
    if(!busy&&!guard){s->state=PG_PLAYED;g->state=PG_READY;++g->played;}
}
bool pg_finish(playback_group_t *g,int64_t now,bool busy,bool guard){
    if(g->state==PG_COMPLETED)return true;
    if(!pg_live(g,now)||g->played!=g->count||busy||guard)return false;
    g->state=PG_COMPLETED;return true;
}
void pg_stop(playback_group_t *g){if(g->used_capture&&g->state!=PG_COMPLETED&&g->state!=PG_CANCELLED)g->state=PG_STOPPING;}
const char *pg_status(pg_state_t s){
    static const char *names[]={"empty","accepted","playing","played","completed","stopping","cancelled","unknown","error"};
    return s>=PG_EMPTY&&s<=PG_ERROR?names[s]:"unknown";
}

int pg_answer_segment(playback_group_t *g,const char *id,unsigned index,const char *text,int64_t now)
{
    if(!g->continuous || !id_ok(id,65)||!text_ok(text)||index>=g->count)return -1;
    for(unsigned i=0;i<g->used;++i)if(!strcmp(g->segments[i].id,id))
        return i==index&&!strcmp(g->segments[i].text,text)?0:-1;
    if(!pg_live(g,now)||index!=g->used||g->used>=PG_SEGMENTS)return -1;
    pg_segment_t *segment=&g->segments[g->used++];
    memcpy(segment->id,id,strlen(id)+1);memcpy(segment->text,text,strlen(text)+1);
    segment->tts_session=g->answer_session;segment->state=PG_PLAYING;g->state=PG_PLAYING;
    return 1;
}
