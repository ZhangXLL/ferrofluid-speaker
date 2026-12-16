#pragma once
#include <stdint.h>
/* 复用原包络的0..200归一化输出。0必须保持0，不能映射成最小吸力。 */
static inline uint16_t music_map_duty(uint16_t normalized, unsigned minimum, unsigned maximum)
{
    if(!normalized || minimum>maximum || maximum>100) return 0;
    if(normalized>200) normalized=200;
    return minimum*10 + (maximum-minimum)*10*normalized/200;
}
