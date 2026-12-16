#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <math.h>

/* 任务侧纯状态机：低音相对慢基线突增触发；回落后才重新允许触发。
 * 冷却期间的事件直接丢弃，不排队，不延长脉冲。时间单位微秒。 */
typedef struct {
    float baseline;
    bool initialized, high;
    int64_t on_until, blocked_until, sample_us;
    unsigned count;
} music_pulse_t;

static inline uint16_t music_pulse_step(music_pulse_t *s, float bass, bool valid,
    int64_t now, int64_t captured, int on_ms, int off_ms,
    float gate, float rise, float ratio, float baseline_ms)
{
    if (!valid || !isfinite(bass) || bass < 0) {
        s->initialized=false; s->high=false; s->on_until=0;
        s->blocked_until=now+off_ms*1000LL;
        return 0;
    }
    if(s->on_until && now>=s->on_until) {
        s->on_until=0;
        /* 以本次观察到关断的时刻开始释放，调度延误不会缩短释放间隔。 */
        s->blocked_until=now+off_ms*1000LL;
    }
    if(!s->initialized) {
        s->initialized=true; s->baseline=bass; s->sample_us=captured;
        return 0;
    }
    if(captured>s->sample_us) {
        float dt=(captured-s->sample_us)/1000.0f;
        bool above=bass>gate && bass>s->baseline*ratio+rise;
        bool edge=above && !s->high;
        if(above) s->high=true;
        else if(bass<=gate || bass<=s->baseline*1.15f+rise*0.5f) s->high=false;
        s->baseline+=(1-expf(-dt/baseline_ms))*(bass-s->baseline);
        s->sample_us=captured;
        if(edge && !s->on_until && now>=s->blocked_until) {
            s->on_until=now+on_ms*1000LL;
            ++s->count;
        }
    }
    return s->on_until && now<s->on_until ? 1000 : 0;
}
