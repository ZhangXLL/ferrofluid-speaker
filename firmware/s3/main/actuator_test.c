#include "actuator_test.h"
#include "sdkconfig.h"
#include "actuator_sequence.h"
#if CONFIG_FERROFLUID_ACTUATOR_TEST
#include <stdio.h>
#include <string.h>
#include "driver/gpio.h"
#include "driver/ledc.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"

/* 固定测试边界：GPIO18，循环ON 1秒/OFF 1秒，共10轮，然后冷却3秒。
 * 频率沿用Kconfig候选值，cycle使用20%硬上限；单次命令为2/5/10%。
 * 软件定时不能替代硬件断电、栅极下拉、过流/过温保护。 */
#define TEST_GPIO GPIO_NUM_18
#define TEST_COOLDOWN_US 3000000LL
#define TEST_PERIOD_MS 10
#define TEST_RAW_MAX 1023U
#define TEST_DIRECT_COMMAND 100U
typedef struct { unsigned percent; int64_t issued; bool repeat; } test_command_t;
static QueueHandle_t s_commands;
static const char *TAG = "coil_test";

/* PWM只有该任务能更新；失败时停止LEDC并锁定，不继续接收非零请求。 */
static bool apply_duty(unsigned percent)
{
    unsigned ceiling = CONFIG_FERROFLUID_PWM_MAX_DUTY_PERCENT;
    if (ceiling > 20) ceiling = 20;
    if (percent > ceiling) percent = ceiling;
    esp_err_t err = ledc_set_duty_and_update(LEDC_LOW_SPEED_MODE,
        LEDC_CHANNEL_0, TEST_RAW_MAX * percent / 100, 0);
    if (err != ESP_OK) {
        ledc_stop(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_0, 0);
        ESP_LOGE(TAG, "LEDC failed: %s; latched off, remove 12V", esp_err_to_name(err));
        return false;
    }
    ESP_LOGI(TAG, "commanded PWM=%u%% (not a current/voltage measurement)", percent);
    return true;
}

/* 独立于串口输入的截止时间：串口关闭或不再发送命令也会自动结束。 */
static void output_task(void *arg)
{
    bool healthy = true;
    bool direct_mode = false, direct_high = false;
    int64_t direct_deadline = 0;
    coil_sequence_t sequence = {0};
    int64_t ready_at = 0;
    for (;;) {
        test_command_t cmd;
        bool received = xQueueReceive(s_commands, &cmd, pdMS_TO_TICKS(TEST_PERIOD_MS)) == pdTRUE;
        int64_t now = esp_timer_get_time();
        /* 直接GPIO测试与LEDC完全分离；进入后直到复位都拒绝PWM命令。
         * 必须先断线圈12V，仅USB供电测量GPIO/Gate。高电平不受PWM限幅。 */
        if (direct_mode) {
            if (direct_high && (now >= direct_deadline || (received && cmd.percent == 0))) {
                ESP_ERROR_CHECK(gpio_set_level(TEST_GPIO, 0));
                direct_high = false;
                ready_at = now + TEST_COOLDOWN_US;
                ESP_LOGI(TAG, "GPIO18 DIRECT LOW; cooldown 3s");
            }
            if (received && cmd.percent == TEST_DIRECT_COMMAND && healthy && !direct_high &&
                now >= ready_at && now - cmd.issued <= 200000) {
                direct_deadline = now + COIL_PHASE_US;
                ESP_ERROR_CHECK(gpio_set_level(TEST_GPIO, 1));
                direct_high = true;
                ESP_LOGW(TAG, "GPIO18 DIRECT HIGH for 1s; NOT PWM; coil 12V must be disconnected");
            } else if (received && cmd.percent != 0) {
                ESP_LOGW(TAG, "direct mode: high/0 only; busy commands ignored; reset for PWM");
            }
            continue;
        }
        /* stop在任何阶段优先处理，关闭阶段也不能再自动开启。 */
        if (received && cmd.percent == 0) {
            coil_sequence_stop(&sequence);
            if (healthy) healthy = apply_duty(0);
            ready_at = now + TEST_COOLDOWN_US;
            ESP_LOGI(TAG, "stopped; all pending cycles cancelled");
            continue;
        }
        bool was_on = sequence.on;
        if (healthy && coil_sequence_tick(&sequence, now)) {
            healthy = apply_duty(sequence.on ? sequence.duty : 0);
            if (!healthy) coil_sequence_stop(&sequence);
            if (!sequence.running) {
                ready_at = now + TEST_COOLDOWN_US;
                ESP_LOGI(TAG, "test complete; output OFF; cooldown 3s");
            } else if (was_on) {
                ESP_LOGI(TAG, "OFF phase 1s; remaining ON pulses=%u", sequence.remaining);
            } else {
                ESP_LOGI(TAG, "ON phase 1s; remaining ON pulses=%u", sequence.remaining);
            }
        }
        if (!received || !healthy) continue;
        if (sequence.running || now < ready_at || now - cmd.issued > 200000) {
            ESP_LOGW(TAG, "ignored: busy/cooldown/stale; test duration not extended");
            continue;
        }
        if (cmd.percent == TEST_DIRECT_COMMAND) {
            ESP_ERROR_CHECK(ledc_stop(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_0, 0));
            /* reset_pin解除外设输出路由，再建立普通GPIO低电平输出。 */
            ESP_ERROR_CHECK(gpio_reset_pin(TEST_GPIO));
            ESP_ERROR_CHECK(gpio_set_level(TEST_GPIO, 0));
            ESP_ERROR_CHECK(gpio_set_direction(TEST_GPIO, GPIO_MODE_OUTPUT));
            direct_mode = true;
            direct_deadline = now + COIL_PHASE_US;
            ESP_ERROR_CHECK(gpio_set_level(TEST_GPIO, 1));
            direct_high = true;
            ESP_LOGW(TAG, "GPIO18 DIRECT HIGH for 1s; NOT PWM; coil 12V must be disconnected");
            continue;
        }
        if (cmd.repeat) {
            if (cmd.percent != COIL_SEQUENCE_DUTY) continue;
        } else if (cmd.percent != 2 && cmd.percent != 5 && cmd.percent != 10) continue;
        coil_sequence_start(&sequence, cmd.percent,
            cmd.repeat ? COIL_SEQUENCE_CYCLES : 1, now);
        healthy = apply_duty(cmd.percent);
        if (!healthy) coil_sequence_stop(&sequence);
        else ESP_LOGI(TAG, "started: ON 1s / OFF 1s, %u cycle(s); 0/stop cancels",
                      cmd.repeat ? COIL_SEQUENCE_CYCLES : 1);
    }
}

/* 串口逐行输入：严格接受0/2/5/10，过长或非法命令均拒绝。
 * 0或stop回车停止；不能仅靠关闭监视器立即停机，最迟按脉冲期限结束。 */
static void console_task(void *arg)
{
    char line[16];
    size_t used = 0;
    bool overflow = false;
    ESP_LOGW(TAG, "REAL GPIO18 PWM TEST. Startup OFF. 'cycle': 20%% ON 1s/OFF 1s x10; 2/5/10: single pulse; 0/stop: cancel. Enter required.");
    ESP_LOGW(TAG, "'high': direct GPIO HIGH for 1s, disconnect coil 12V first; reset required to return to PWM");
    for (;;) {
        int c = getchar();
        if (c == EOF) { clearerr(stdin); vTaskDelay(pdMS_TO_TICKS(20)); continue; }
        if (c == '\r' || c == '\n') {
            if (!used && !overflow) continue;
            line[used] = 0;
            unsigned duty = 999;
            bool repeat = false;
            if (!overflow) {
                if (!strcmp(line, "0") || !strcmp(line, "stop")) duty = 0;
                else if (!strcmp(line, "2")) duty = 2;
                else if (!strcmp(line, "5")) duty = 5;
                else if (!strcmp(line, "10")) duty = 10;
                else if (!strcmp(line, "high")) duty = TEST_DIRECT_COMMAND;
                else if (!strcmp(line, "cycle")) { duty = COIL_SEQUENCE_DUTY; repeat = true; }
            }
            if (duty != 999) {
                test_command_t cmd = {duty, esp_timer_get_time(), repeat};
                /* 不覆盖尚未消费的stop；队列忙则拒绝本条，禁止累积脉冲。 */
                if (duty == 0) xQueueOverwrite(s_commands, &cmd);
                else if (xQueueSend(s_commands, &cmd, 0) != pdTRUE)
                    ESP_LOGW(TAG, "command queue busy; ignored");
            } else ESP_LOGW(TAG, "invalid command; use high, cycle, 0, 2, 5, 10 or stop");
            used = 0;
            overflow = false;
        } else if (used < sizeof(line) - 1) line[used++] = (char)c;
        else overflow = true;
    }
}

/* 先将Gate拉低、LEDC占空比设零，再启动安全任务，最后开放串口命令。 */
esp_err_t actuator_test_start(void)
{
    ESP_ERROR_CHECK(gpio_set_level(TEST_GPIO, 0));
    ESP_ERROR_CHECK(gpio_set_direction(TEST_GPIO, GPIO_MODE_OUTPUT));
    ledc_timer_config_t timer = {
        .speed_mode = LEDC_LOW_SPEED_MODE, .duty_resolution = LEDC_TIMER_10_BIT,
        .timer_num = LEDC_TIMER_0, .freq_hz = CONFIG_FERROFLUID_PWM_FREQUENCY_HZ,
        .clk_cfg = LEDC_AUTO_CLK,
    };
    ESP_ERROR_CHECK(ledc_timer_config(&timer));
    ledc_channel_config_t channel = {
        .gpio_num = TEST_GPIO, .speed_mode = LEDC_LOW_SPEED_MODE,
        .channel = LEDC_CHANNEL_0, .timer_sel = LEDC_TIMER_0,
        .duty = 0, .hpoint = 0,
    };
    ESP_ERROR_CHECK(ledc_channel_config(&channel));
    /* IDF 6.0.2的线程安全占空比更新API依赖fade服务，即使没有渐变动作。
     * 先安装，再以0%验证实际更新路径；失败时保持关断，不开放串口测试。 */
    esp_err_t err = ledc_fade_func_install(0);
    if (err != ESP_OK) {
        ledc_stop(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_0, 0);
        return err;
    }
    if (!apply_duty(0)) return ESP_FAIL;
    ESP_LOGI(TAG, "LEDC update path ready; startup 0%% verified by driver");
    s_commands = xQueueCreate(1, sizeof(test_command_t));
    if (!s_commands) return ESP_ERR_NO_MEM;
    if (xTaskCreate(output_task, "CoilTestSafety", 3072, NULL, 7, NULL) != pdPASS) {
        vQueueDelete(s_commands);
        return ESP_ERR_NO_MEM;
    }
    ESP_LOGW(TAG, "GLX-P30/22 12V; reported R=188 ohm unresolved; GPIO18 freq=%dHz ceiling=%d%%",
        CONFIG_FERROFLUID_PWM_FREQUENCY_HZ, CONFIG_FERROFLUID_PWM_MAX_DUTY_PERCENT);
    return xTaskCreate(console_task, "CoilTestConsole", 3072, NULL, 3, NULL) == pdPASS
        ? ESP_OK : ESP_ERR_NO_MEM;
}
#else
/* 默认固件不包含试验输出实现。 */
esp_err_t actuator_test_start(void) { return ESP_ERR_NOT_SUPPORTED; }
#endif
