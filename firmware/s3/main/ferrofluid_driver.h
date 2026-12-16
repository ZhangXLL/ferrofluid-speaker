#pragma once

#include <stdint.h>
#include <stdbool.h>
bool ferrofluid_driver_start(void);
bool ferrofluid_driver_is_armed(void);
/* 自测和I2S初始化完成后开放音乐启动；此前start不能使能输出。 */
void ferrofluid_driver_ready(void);
#include "esp_err.h"

esp_err_t ferrofluid_driver_init(void);
esp_err_t ferrofluid_driver_set_intensity(uint8_t percent);
uint8_t ferrofluid_driver_get_intensity(void);
/* 千分比：逻辑基线上限200；显式音乐测试上限1000。过期请求归零。
 * get_duty是驱动已提交值，不是硬件测量值。 */
void ferrofluid_driver_request(uint16_t duty_permille, int64_t deadline_us);
uint16_t ferrofluid_driver_get_duty(void);
uint16_t ferrofluid_driver_get_logical_duty(void);
void ferrofluid_driver_prompt_guard(int64_t until_us);
bool ferrofluid_driver_prompt_inhibited(void);
