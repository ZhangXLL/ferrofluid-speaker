#pragma once
#include "tuning_core.h"
bool ff_tuning_owned(void);
bool ff_tuning_live(void);
bool ff_tuning_console(const char* line);
void ff_tuning_stop(void);
uint16_t ff_tuning_step(bool valid, float rms, int64_t now);
