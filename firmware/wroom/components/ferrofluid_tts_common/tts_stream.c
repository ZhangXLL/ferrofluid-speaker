#include "tts_stream.h"
#include "answer_protocol.h"
bool tts_stream_active(const tts_stream_t *s) { return s->state==TTS_BUFFERING||s->state==TTS_PLAYING; }
static uint8_t abort_stream(tts_stream_t *s, uint8_t error) { s->aborting=true; s->error=error; return error; }
void tts_stream_finish(tts_stream_t *s, uint8_t error)
{
    s->state=error?TTS_FAILED:TTS_DONE; s->error=error; s->used=0;
}
void tts_stream_tick(tts_stream_t *s, uint64_t now_ms)
{
    if(tts_stream_active(s) && !s->aborting &&
       ((s->answer?(now_ms-s->start_ms>s->answer_duration || now_ms-s->segment_ms>30000):now_ms-s->start_ms>30000) || (!s->ended && now_ms-s->last_ms>2000)))
        abort_stream(s,TTS_E_TIMEOUT);
}
uint8_t tts_stream_request(tts_stream_t *s, const tts_packet_t *p, uint64_t now_ms, bool other_busy)
{
    s->query_cap=p->type==TTS_POLL && !p->session &&
        (p->offset==TTS_STREAM_CAPABILITY || p->offset==TTS_ANSWER_CAPABILITY)?p->offset:0;
    s->cap_query=s->query_cap!=0;
    s->legacy_query=p->type==TTS_POLL && !p->session;
    if(p->type==TTS_POLL && !p->session && !p->total && !p->length && !p->state && !p->error)
        return other_busy && !tts_stream_active(s)?TTS_E_BUSY:0;
    if(!p->session || p->state || p->error) return TTS_E_FRAME;
    if(p->type==TTS_BEGIN || p->type==TTS_STREAM_BEGIN || p->type==TTS_ANSWER_BEGIN) {
        bool answer=p->type==TTS_ANSWER_BEGIN,streaming=answer||p->type==TTS_STREAM_BEGIN;
        if(p->offset || p->length!=(answer?4:streaming?0:4) || !p->total || p->total%2 ||
           p->total>(answer?TTS_ANSWER_PCM_MAX:TTS_PCM_MAX))return TTS_E_FRAME;
        if(answer && (p->total%TTS_PCM_MAX || !tts_u32(p->payload) || tts_u32(p->payload)>TTS_ANSWER_WALL_MS))return TTS_E_FRAME;
        uint32_t crc=streaming?0:tts_u32(p->payload);
        if(p->session==s->session) return answer==s->answer && (!answer || tts_u32(p->payload)==s->answer_duration) && streaming==s->incremental &&
            p->total==s->limit && (streaming || crc==s->expected_crc) ? 0:TTS_E_SESSION;
        for(unsigned i=0;i<4;++i) if(s->recent[i]==p->session) return TTS_E_SESSION;
        if(other_busy || tts_stream_active(s)) return TTS_E_BUSY;
        s->recent[s->recent_next++%4]=s->session;
        s->answer=answer;s->answer_count=answer?p->total/TTS_PCM_MAX:0;s->answer_index=0;
        s->segment_base=0;s->segment_crc=UINT32_MAX;s->boundary_crc=0;s->segment_ms=now_ms;
        s->answer_duration=answer?tts_u32(p->payload):0;
        s->incremental=streaming;s->limit=p->total;
        s->session=p->session; s->total=p->total; s->expected_crc=crc; s->crc=UINT32_MAX;
        s->received=s->consumed=s->head=s->used=0; s->last_length=0;
        s->ended=s->aborting=false; s->state=TTS_BUFFERING; s->error=0; s->last_ms=s->start_ms=now_ms;
        return 0;
    }
    if(p->session!=s->session || p->total!=s->limit) return TTS_E_SESSION;
    if(p->type==TTS_POLL) return p->length?TTS_E_FRAME:0;
    if(p->type==TTS_CANCEL) {
        if(p->length) return TTS_E_FRAME;
        return tts_stream_active(s)?abort_stream(s,TTS_E_CANCEL):0;
    }
    if(p->type==TTS_ANSWER_BOUNDARY) {
        if(!s->answer || p->length!=8)return TTS_E_FRAME;
        uint32_t index=tts_u32(p->payload),crc=tts_u32(p->payload+4);
        if(s->answer_index && index==s->answer_index-1 && p->offset==s->segment_base)
            return crc==s->boundary_crc?0:TTS_E_CHECKSUM;
        if(!tts_stream_active(s)||s->aborting||s->ended)return TTS_E_SESSION;
        if(index!=s->answer_index || index>=s->answer_count || p->offset!=s->received ||
           p->offset<=s->segment_base || p->offset-s->segment_base>TTS_PCM_MAX)return TTS_E_OFFSET;
        if(crc!=~s->segment_crc)return abort_stream(s,TTS_E_CHECKSUM);
        ++s->answer_index;s->segment_base=p->offset;s->boundary_crc=crc;
        s->segment_crc=UINT32_MAX;s->segment_ms=now_ms;return 0;
    }
    if(p->type==TTS_STREAM_END) {
        if(s->answer && (s->answer_index!=s->answer_count || s->segment_base!=p->offset))return TTS_E_OFFSET;
        if(!s->incremental || p->length!=4 || !p->offset || p->offset%2 ||
           p->offset!=s->received) return TTS_E_OFFSET;
        if(s->ended)return p->offset==s->total && tts_u32(p->payload)==s->expected_crc?0:TTS_E_CHECKSUM;
        if(!tts_stream_active(s)||s->aborting)return TTS_E_SESSION;
        if(~s->crc!=tts_u32(p->payload))return abort_stream(s,TTS_E_CHECKSUM);
        s->total=p->offset;s->expected_crc=tts_u32(p->payload);s->ended=true;return 0;
    }
    if(p->type==TTS_END) {
        if(s->incremental)return TTS_E_FRAME;
        if(p->length || p->offset!=s->total || s->received!=s->total) return TTS_E_OFFSET;
        if(~s->crc!=s->expected_crc) return abort_stream(s,TTS_E_CHECKSUM);
        s->ended=true; return 0;
    }
    if(p->type!=TTS_DATA || !p->length || p->length%2) return TTS_E_FRAME;
    uint32_t hash=tts_crc(p->payload,p->length);
    if(s->last_length && p->offset==s->last_offset && p->length==s->last_length)
        return hash==s->last_crc?0:TTS_E_CHECKSUM;
    if(!tts_stream_active(s)||s->aborting||s->ended) return TTS_E_SESSION;
    if(p->offset!=s->received || p->length>s->total-s->received) return TTS_E_OFFSET;
    if(s->answer && (s->answer_index>=s->answer_count || p->length>TTS_PCM_MAX-(s->received-s->segment_base)))return TTS_E_CAPACITY;
    if(p->length>TTS_RING_SIZE-s->used) return TTS_E_CAPACITY;
    for(unsigned i=0;i<p->length;++i) s->ring[(s->head+s->used+i)%TTS_RING_SIZE]=p->payload[i];
    s->used+=p->length; s->received+=p->length; s->crc=tts_crc_update(s->crc,p->payload,p->length);
    if(s->answer)s->segment_crc=tts_crc_update(s->segment_crc,p->payload,p->length);
    s->last_offset=p->offset; s->last_length=p->length; s->last_crc=hash; s->last_ms=now_ms;
    return 0;
}
void tts_stream_reply(const tts_stream_t *s, tts_packet_t *p, uint8_t error)
{
    memset(p,0,sizeof(*p)); p->type=TTS_REPLY; p->session=s->session; p->offset=s->received;
    p->total=s->limit; p->state=s->state; p->error=error?error:s->error;
    p->length=s->cap_query?8:4; tts_put32(p->payload,TTS_RING_SIZE-s->used);
    if(s->cap_query)tts_put32(p->payload+4,s->query_cap);
    if(s->answer && s->legacy_query){p->offset=0;p->total=0;}
}
size_t tts_stream_read(tts_stream_t *s, uint8_t *out, size_t capacity)
{
    if(!tts_stream_active(s)||s->aborting) return 0;
    if(s->state==TTS_BUFFERING && s->used<4096 && !s->ended && !(s->answer && s->answer_index)) return 0;
    s->state=TTS_PLAYING;
    size_t n=s->used<capacity?s->used:capacity; n&=~(size_t)1;
    for(size_t i=0;i<n;++i) out[i]=s->ring[(s->head+i)%TTS_RING_SIZE];
    s->head=(s->head+(uint32_t)n)%TTS_RING_SIZE; s->used-=(uint32_t)n; s->consumed+=(uint32_t)n; return n;
}
