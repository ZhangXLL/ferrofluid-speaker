#include "ferrofluid_control.h"
#include "tuning_port.h"
#include "ferrofluid_driver.h"
#include "ferrofluid_envelope.h"
#include "music_mapping.h"
#include "music_pulse.h"
#include "sdkconfig.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static struct {
    audio_frame_metrics_t metrics;
    int64_t capture_us;
    uint32_t generation;
    bool valid;
} s_latest;
static int64_t s_prompt_capture_cutoff;

void ferrofluid_control_prompt_guard(int64_t until_us)
{
    ferrofluid_driver_prompt_guard(until_us);
    portENTER_CRITICAL(&s_lock);
    s_prompt_capture_cutoff = until_us;
    ++s_latest.generation;
    s_latest.valid = false;
    ferrofluid_driver_request(0, 0);
    portEXIT_CRITICAL(&s_lock);
}

/* 采集故障立即作废邮箱；PWM 任务最迟在下一个 10ms 周期看见它。 */
void ferrofluid_control_invalidate(void)
{
    portENTER_CRITICAL(&s_lock);
    ++s_latest.generation;
    s_latest.valid = false;
    ferrofluid_driver_request(0, 0);
    portEXIT_CRITICAL(&s_lock);
}

/* 采集块携带当前代次，用于阻止故障前已排队的分析结果重新生效。 */
uint32_t ferrofluid_control_generation(void)
{
    portENTER_CRITICAL(&s_lock);
    uint32_t generation = s_latest.generation;
    portEXIT_CRITICAL(&s_lock);
    return generation;
}

/* 只接受当前代次的分析结果；时间戳来自采集而非分析完成时间。 */
void ferrofluid_control_submit(const audio_frame_metrics_t *metrics,
                              int64_t capture_us, uint32_t generation)
{
    portENTER_CRITICAL(&s_lock);
    if (generation == s_latest.generation && (capture_us > s_prompt_capture_cutoff || ff_tuning_live())) {
        s_latest.metrics = *metrics;
        s_latest.capture_us = capture_us;
        s_latest.valid = true;
    }
    portEXIT_CRITICAL(&s_lock);
}

/* 独立控制任务以实际时间步长更新包络，采集/FFT 卡住时也能清零。 */
static void control_task(void *arg)
{
    ferrofluid_envelope_t envelope = {0};
#if CONFIG_FERROFLUID_MUSIC_PULSE
    music_pulse_t pulse = {0};
    ESP_LOGI("music_pulse", "on=%dms off>=%dms; onset-triggered, no sustain",
             CONFIG_FERROFLUID_PULSE_ON_MS, CONFIG_FERROFLUID_PULSE_OFF_MS);
#endif
    int64_t previous = esp_timer_get_time(), log_us = previous;
    uint32_t previous_generation = 0;
    TickType_t wake = xTaskGetTickCount();
    for (;;) {
        int64_t now = esp_timer_get_time();
        portENTER_CRITICAL(&s_lock);
        audio_frame_metrics_t m = s_latest.metrics;
        int64_t captured = s_latest.capture_us;
        uint32_t generation = s_latest.generation;
        bool valid = s_latest.valid;
        portEXIT_CRITICAL(&s_lock);
        bool changed = generation != previous_generation;
        if (changed) envelope.envelope = 0;
        previous_generation = generation;
        int64_t deadline = captured + CONFIG_FERROFLUID_PCM_TIMEOUT_MS * 1000LL;
        valid = valid && captured <= now && now < deadline && !ferrofluid_driver_prompt_inhibited();
        uint16_t target;
        if (ff_tuning_owned()) {
            target = ff_tuning_step(valid && ferrofluid_driver_is_armed(), m.rms, now);
        } else {
        target = ferrofluid_envelope_step(&envelope, m.low_rms, valid,
            (now - previous) / 1000.0f,
            CONFIG_FERROFLUID_NOISE_GATE_PERMILLE / 1000.0f,
            CONFIG_FERROFLUID_FULL_SCALE_PERMILLE / 1000.0f,
            CONFIG_FERROFLUID_ATTACK_MS, CONFIG_FERROFLUID_RELEASE_MS,
            CONFIG_FERROFLUID_GAMMA_PERCENT / 100.0f,
            200);
#if CONFIG_FERROFLUID_MUSIC_PULSE
        unsigned before=pulse.count;
        target=music_pulse_step(&pulse,m.low_rms,
            valid && !changed && ferrofluid_driver_is_armed(),now,captured,
            CONFIG_FERROFLUID_PULSE_ON_MS,CONFIG_FERROFLUID_PULSE_OFF_MS,
            CONFIG_FERROFLUID_NOISE_GATE_PERMILLE/1000.0f,
            CONFIG_FERROFLUID_ONSET_RISE_PERMILLE/1000.0f,
            CONFIG_FERROFLUID_ONSET_RATIO_PERCENT/100.0f,
            CONFIG_FERROFLUID_ONSET_BASELINE_MS);
        if(pulse.count!=before)
            ESP_LOGI("music_pulse","trigger #%u bass=%.4f: pulse %dms",
                     pulse.count,(double)m.low_rms,CONFIG_FERROFLUID_PULSE_ON_MS);
        /* 将脉冲绝对截止时间交给独立驱动任务，控制任务迟到不能续长。 */
        if(target && pulse.on_until<deadline) deadline=pulse.on_until;
#elif CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
        target = music_map_duty(target, CONFIG_FERROFLUID_MUSIC_MIN_PERCENT,
                               CONFIG_FERROFLUID_MUSIC_MAX_PERCENT);
#else
        target = target * CONFIG_FERROFLUID_PWM_MAX_DUTY_PERCENT / 20;
#endif
        }
        previous = now;
        /* 计算后的再次检查阻止故障期间完成的旧结果恢复非零请求。 */
        portENTER_CRITICAL(&s_lock);
        if (generation != s_latest.generation || !s_latest.valid) target = 0;
        int64_t heartbeat_deadline = now + 50000;
        ferrofluid_driver_request(target, deadline < heartbeat_deadline ? deadline : heartbeat_deadline);
        portEXIT_CRITICAL(&s_lock);
        if (now - log_us >= 1000000) {
            ESP_LOGI("fluid_control",
                "valid=%d rate=%lu rms=%.5f bass=%.5f peak=%.3f envelope=%.5f target=%.1f%% queued=%.1f%% applied=%.1f%% (command, not measured)",
                valid, (unsigned long)m.sample_rate, (double)m.rms, (double)m.low_rms,
                (double)m.peak, (double)envelope.envelope, target / 10.0,
                ferrofluid_driver_get_logical_duty() / 10.0, ferrofluid_driver_get_duty() / 10.0);
            log_us = now;
        }
        vTaskDelayUntil(&wake, pdMS_TO_TICKS(10));
    }
}

/* 启动独立控制任务；初始化失败交由启动层终止。硬件另需手动使能。 */
esp_err_t ferrofluid_control_init(void)
{
    return xTaskCreate(control_task, "FluidControl", 4096, NULL, 5, NULL) == pdPASS
        ? ESP_OK : ESP_ERR_NO_MEM;
}
