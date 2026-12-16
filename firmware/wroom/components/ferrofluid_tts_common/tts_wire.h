#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

/* 固定 544 字节、小端、SPI mode 1；响应反映上一事务处理后的状态。 */
enum { TTS_WIRE_SIZE = 544, TTS_PAYLOAD_MAX = 512, TTS_PCM_MAX = 640000,
       TTS_RATE = 16000, TTS_RING_SIZE = 16384 };
enum { TTS_BEGIN = 1, TTS_DATA, TTS_END, TTS_CANCEL, TTS_POLL, TTS_REPLY = 128 };
enum { TTS_IDLE, TTS_BUFFERING, TTS_PLAYING, TTS_DONE, TTS_FAILED };
enum { TTS_E_NONE, TTS_E_BUSY, TTS_E_FRAME, TTS_E_SESSION, TTS_E_OFFSET,
       TTS_E_CAPACITY, TTS_E_TIMEOUT, TTS_E_CANCEL, TTS_E_AUDIO, TTS_E_CHECKSUM };
typedef struct {
    uint8_t type, state, error;
    uint32_t session, offset, total;
    uint16_t length;
    uint8_t payload[TTS_PAYLOAD_MAX];
} tts_packet_t;
static inline uint16_t tts_u16(const uint8_t *p) { return p[0] | ((uint16_t)p[1] << 8); }
static inline uint32_t tts_u32(const uint8_t *p) { return tts_u16(p) | ((uint32_t)tts_u16(p+2) << 16); }
static inline void tts_put16(uint8_t *p, uint16_t v) { p[0]=(uint8_t)v; p[1]=(uint8_t)(v>>8); }
static inline void tts_put32(uint8_t *p, uint32_t v) { tts_put16(p,(uint16_t)v); tts_put16(p+2,(uint16_t)(v>>16)); }
static inline uint32_t tts_crc_update(uint32_t crc, const void *data, size_t n)
{
    const uint8_t *p=(const uint8_t *)data;
    while(n--) { crc ^= *p++; for(unsigned i=0;i<8;++i) crc=(crc>>1) ^ (0xedb88320u & (0u-(crc&1))); }
    return crc;
}
static inline uint32_t tts_crc(const void *p, size_t n) { return ~tts_crc_update(UINT32_MAX,p,n); }
static inline void tts_pack(uint8_t out[TTS_WIRE_SIZE], const tts_packet_t *p)
{
    memset(out,0,TTS_WIRE_SIZE); out[0]='T'; out[1]='S'; out[2]=1; out[3]=p->type;
    tts_put32(out+4,p->session); tts_put32(out+8,p->offset); tts_put32(out+12,p->total);
    tts_put16(out+16,p->length); out[18]=p->state; out[19]=p->error;
    if(p->length<=TTS_PAYLOAD_MAX) memcpy(out+28,p->payload,p->length);
    tts_put32(out+540,tts_crc(out,540));
}
static inline bool tts_unpack(tts_packet_t *p, const uint8_t in[TTS_WIRE_SIZE])
{
    if(in[0]!='T'||in[1]!='S'||in[2]!=1||tts_u16(in+16)>TTS_PAYLOAD_MAX||
       tts_u32(in+540)!=tts_crc(in,540)) return false;
    for(unsigned i=20;i<28;++i) if(in[i]) return false;
    p->type=in[3]; p->session=tts_u32(in+4); p->offset=tts_u32(in+8); p->total=tts_u32(in+12);
    p->length=tts_u16(in+16); p->state=in[18]; p->error=in[19];
    memcpy(p->payload,in+28,p->length); return true;
}
