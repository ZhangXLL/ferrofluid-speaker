#pragma once
#include <stdbool.h>
#include <stdint.h>

/* 纯软件时序，时间单位微秒；由单一输出任务拥有。 */
#define COIL_PHASE_US 1000000LL
#define COIL_SEQUENCE_CYCLES 10U
#define COIL_SEQUENCE_DUTY 20U
typedef struct {
    bool running, on;
    unsigned remaining, duty;
    int64_t deadline, hard_deadline;
} coil_sequence_t;

/* 开始有限次测试。绝对总期限防止任务迟滞将试验无限拖长。 */
static inline void coil_sequence_start(coil_sequence_t *s, unsigned duty,
                                       unsigned cycles, int64_t now)
{
    *s = (coil_sequence_t){.running = true, .on = true, .remaining = cycles,
        .duty = duty, .deadline = now + COIL_PHASE_US,
        .hard_deadline = now + (int64_t)cycles * 2 * COIL_PHASE_US};
}

/* 显式停止；包括关闭阶段也取消后续开启。 */
static inline void coil_sequence_stop(coil_sequence_t *s)
{
    s->running = s->on = false;
    s->remaining = 0;
}

/* 返回是否需要更新输出。迟到时只推进一个阶段，不追赶补发脉冲。 */
static inline bool coil_sequence_tick(coil_sequence_t *s, int64_t now)
{
    if (!s->running) return false;
    if (now >= s->hard_deadline) {
        coil_sequence_stop(s);
        return true;
    }
    if (now < s->deadline) return false;
    if (s->on) {
        s->on = false;
        --s->remaining;
    } else if (s->remaining) s->on = true;
    else s->running = false;
    s->deadline = now + COIL_PHASE_US;
    return true;
}
