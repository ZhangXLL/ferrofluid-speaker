#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
typedef struct { size_t used, offset, frame_bytes; uint8_t opcode; bool active, frame_open, fin; } tts_frag_t;
/* 同时处理 WebSocket continuation 和组件 buffer 分块；控制帧不改变文本状态。 */
static inline int tts_frag_add(tts_frag_t *s, char *out, size_t cap, uint8_t opcode, bool fin,
                               size_t total, size_t offset, const char *data, size_t n)
{
    if(opcode==9||opcode==10) return 0;
    if(opcode!=1 && opcode!=0) return -1;
    if(!s->frame_open) {
        if(offset) return -1;
        if(opcode==1) { if(s->active) return -1; s->used=0; s->active=true; }
        else if(!s->active) return -1;
        s->frame_open=true; s->opcode=opcode; s->fin=fin; s->frame_bytes=total; s->offset=0;
    }
    if(opcode!=s->opcode||fin!=s->fin||total!=s->frame_bytes||offset!=s->offset||
       offset>total||n>total-offset||s->used>=cap||n>=cap-s->used||(!data&&n)) return -1;
    if(n) memcpy(out+s->used,data,n);
    s->used+=n; s->offset+=n;
    if(s->offset==total) {
        s->frame_open=false;
        if(fin) {s->active=false;out[s->used]=0;return 1;}
    }
    return 0;
}
