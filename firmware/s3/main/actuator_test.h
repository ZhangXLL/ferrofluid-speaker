#pragma once
#include "esp_err.h"
/* 用户验收后的独立GPIO18测试；普通逻辑固件不调用。 */
esp_err_t actuator_test_start(void);
