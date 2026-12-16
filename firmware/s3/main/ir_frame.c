#include "ir_frame.h"
#include <string.h>

void ir_frame_reset(ir_frame_t *frame) { memset(frame,0,sizeof(*frame)); }
bool ir_frame_append(ir_frame_t *f,unsigned level,unsigned us)
{
    if (!us) return true; /* RMT zero-duration terminator. */
    if (level>1 || us<IR_MIN_PULSE_US || us>IR_MAX_PULSE_US) return false;
    unsigned mark=!level;
    if (!f->count && !mark) return true;
    if (f->total_us+us>IR_MAX_FRAME_US) return false;
    if (f->count && f->pulses[f->count-1].mark==mark) {
        ir_pulse_t *p=&f->pulses[f->count-1];
        if ((unsigned)p->duration_us+us>IR_MAX_PULSE_US) return false;
        p->duration_us+=(uint16_t)us;
    } else {
        if (f->count>=IR_MAX_PULSES) return false;
        f->pulses[f->count++]=(ir_pulse_t){(uint16_t)us,(uint8_t)mark};
    }
    f->total_us+=us;return true;
}
bool ir_frame_finish(ir_frame_t *f)
{
    if (f->count && !f->pulses[f->count-1].mark) {
        f->total_us-=f->pulses[f->count-1].duration_us;--f->count;
    }
    /* Short repeat-only/noise bursts are not learned over a full command. */
    return f->count>=7 && f->total_us>=2000 && f->total_us<=IR_MAX_FRAME_US;
}
static bool near(unsigned actual,unsigned target,unsigned margin)
{return actual+margin>=target && actual<=target+margin;}
bool ir_frame_nec(const ir_frame_t *f,uint8_t *address,uint8_t *command)
{
    if (f->count!=67 || !near(f->pulses[0].duration_us,9000,1400) ||
        !near(f->pulses[1].duration_us,4500,800)) return false;
    uint32_t bits=0;
    for (unsigned i=0;i<32;++i) {
        unsigned mark=f->pulses[2+i*2].duration_us,space=f->pulses[3+i*2].duration_us;
        if (!near(mark,560,220)) return false;
        if (near(space,1690,420)) bits|=1UL<<i;
        else if (!near(space,560,220)) return false;
    }
    if (!near(f->pulses[66].duration_us,560,220)) return false;
    uint8_t a=(uint8_t)bits,ai=(uint8_t)(bits>>8),c=(uint8_t)(bits>>16),ci=(uint8_t)(bits>>24);
    if ((uint8_t)(a^ai)!=255 || (uint8_t)(c^ci)!=255) return false;
    if(address)*address=a;
    if(command)*command=c;
    return true;
}
