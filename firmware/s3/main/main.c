#include "network_pairing_runtime.h"
#include "app_config.h"
#include "audio_analyzer.h"
#include "audio_input_i2s.h"
#include "ferrofluid_control.h"
#include "ferrofluid_driver.h"
#include "system_state.h"
#include "voice_mic_i2s.h"
#include "voice_sr_test.h"
#include "esp_err.h"
#include "esp_log.h"
#include "nvs_flash.h"
#include "actuator_test.h"
#include "uart_link.h"
#include "tts_manager.h"
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
#include "dialog_session.h"
#endif
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "ir_library_manager.h"
#endif
#if CONFIG_FERROFLUID_COMMAND_DISPATCH_ENABLED
#include "command_dispatcher.h"
#endif
#if CONFIG_FERROFLUID_MQTT_ENABLED
#include "mqtt_manager.h"
#endif
#if CONFIG_FERROFLUID_WIFI_ENABLED
#include "wifi_manager.h"
#if CONFIG_FERROFLUID_HTTP_STATUS_ENABLED
#include "http_status.h"
#endif
#endif

/* 保留基线的 NVS 初始化与错误恢复，仅存储格式异常时擦除 NVS。 */
static void init_nvs(void)
{
    esp_err_t result = nvs_flash_init();
#if !CONFIG_FERROFLUID_PROVISIONING_ENABLED && !CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    if (result == ESP_ERR_NVS_NO_FREE_PAGES || result == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        result = nvs_flash_init();
    }
#endif
    /* Provisioning credentials must not be silently erased on storage errors. */
    ESP_ERROR_CHECK(result);
}

/* 输出先归零，自测通过才启动实时输入；可选模块随后按配置启动。
 * 正式版在自测和输入初始化完成后自动开放音乐事件；system_state保持不变。 */
void app_main(void)
{
#if CONFIG_FERROFLUID_ACTUATOR_TEST
    /* 独立试验入口，不启动音频控制任务，避免音乐意外驱动线圈。 */
    ESP_ERROR_CHECK(actuator_test_start());
    return;
#endif
#if CONFIG_FERROFLUID_VOICE_LOG_FOCUS_ENABLED
    /* The voice test profile keeps only wake, command, dispatch and ACK logs;
     * it does not change any subsystem behavior. Boot ROM/loader output is
     * unaffected because it happens before app_main(). */
    esp_log_level_set("*", ESP_LOG_NONE);
    esp_log_level_set("ferrofluid_app", ESP_LOG_ERROR);
    esp_log_level_set("voice_mic", ESP_LOG_INFO);
    esp_log_level_set("voice_sr", ESP_LOG_INFO);
    esp_log_level_set("MN_COMMAND", ESP_LOG_INFO);
    esp_log_level_set("voice_dispatch", ESP_LOG_INFO);
    esp_log_level_set("uart_link", ESP_LOG_INFO);
#if CONFIG_FERROFLUID_WIFI_ENABLED
    esp_log_level_set("wifi", ESP_LOG_INFO);
#endif
#endif
    ESP_LOGI("ferrofluid_app", "%s; startup output OFF", APP_VERSION);
#if CONFIG_FERROFLUID_TIME_DOMAIN
    ESP_LOGI("ferrofluid_app", "Analyzer: time-domain bass RMS");
#else
    ESP_LOGI("ferrofluid_app", "Analyzer: FFT");
#endif
    init_nvs();
    if(npr_init()!=ESP_OK)ESP_LOGW("ferrofluid_app","Network pairing unavailable; original functions retained");
    system_state_init();
    ESP_ERROR_CHECK(ferrofluid_driver_init());
    ESP_ERROR_CHECK(ferrofluid_driver_set_intensity(0));
    xEventGroupSetBits(system_state_event_group(), SYSTEM_STATE_PWM_READY_BIT);
    ESP_ERROR_CHECK(audio_analyzer_run_self_test());
    ESP_ERROR_CHECK(ferrofluid_control_init());
    xEventGroupSetBits(system_state_event_group(), SYSTEM_STATE_AUDIO_ANALYZER_READY_BIT);
    ESP_ERROR_CHECK(audio_input_i2s_init());
    if (audio_input_i2s_is_active())
        xEventGroupSetBits(system_state_event_group(), SYSTEM_STATE_I2S_INPUT_ACTIVE_BIT);
    system_state_set_mode(SYSTEM_MODE_READY);
    if (audio_input_i2s_is_active()) ferrofluid_driver_ready();
#if CONFIG_FERROFLUID_COMMAND_DISPATCH_ENABLED
    esp_err_t command_err = command_dispatcher_init();
    if (command_err != ESP_OK) {
        ESP_LOGE("ferrofluid_app", "统一命令队列不可用：%s", esp_err_to_name(command_err));
    }
#endif
#if CONFIG_FERROFLUID_VOICE_SR_TEST_ENABLED
    esp_err_t sr_err = voice_sr_test_init();
    if (sr_err != ESP_OK) {
        ESP_LOGE("ferrofluid_app", "ESP-SR bring-up unavailable: %s; microphone and music remain active",
                 esp_err_to_name(sr_err));
    }
#endif
    esp_err_t voice_err = voice_mic_i2s_init();
    if (voice_err != ESP_OK) {
        ESP_LOGE("ferrofluid_app", "voice microphone unavailable: %s; music remains active",
                 esp_err_to_name(voice_err));
    }
    esp_err_t uart_err = ferrofluid_uart_link_init();
    if (uart_err != ESP_OK && uart_err != ESP_ERR_NOT_SUPPORTED) {
        ESP_LOGE("ferrofluid_app", "UART link unavailable: %s", esp_err_to_name(uart_err));
    }
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    ESP_ERROR_CHECK(ir_library_manager_init());
#endif
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
    esp_err_t dialog_err=dialog_session_init();
    if(dialog_err!=ESP_OK)ESP_LOGW("ferrofluid_app","Dialog unavailable: %s; local voice retained",esp_err_to_name(dialog_err));
#endif
#if CONFIG_FERROFLUID_WIFI_ENABLED
    esp_err_t wifi_err = wifi_manager_start();
    if(wifi_err==ESP_OK&&npr_network_start()!=ESP_OK)ESP_LOGW("ferrofluid_app","Bound network bootstrap unavailable; original functions retained");
    if (wifi_err != ESP_OK) {
        ESP_LOGE("ferrofluid_app", "Wi-Fi station unavailable: %s", esp_err_to_name(wifi_err));
#if CONFIG_FERROFLUID_HTTP_STATUS_ENABLED
    } else {
        esp_err_t http_err = http_status_start();
        if (http_err != ESP_OK) {
            ESP_LOGE("ferrofluid_app", "HTTP status page unavailable: %s", esp_err_to_name(http_err));
        }
#endif
    }
#endif
    
#if CONFIG_FERROFLUID_MQTT_ENABLED
    if (command_err == ESP_OK && wifi_err == ESP_OK) {
        esp_err_t mqtt_err = mqtt_manager_start();
        if (mqtt_err != ESP_OK) {
            ESP_LOGE("ferrofluid_app", "MQTT 不可用：%s；本地功能继续运行", esp_err_to_name(mqtt_err));
        }
    }
#endif
#if CONFIG_FERROFLUID_TTS_ENABLED
    esp_err_t tts_err=tts_manager_init();
    if(tts_err!=ESP_OK) ESP_LOGW("ferrofluid_app","TTS 暂不可用：%s；其他功能继续运行",esp_err_to_name(tts_err));
#endif
    ESP_LOGI("ferrofluid_app", "ready: analyzer self-test passed; PCM=%s; voice_mic=%s; voice_sr=%s; commands: stop / start",
             audio_input_i2s_is_active() ? "RX active" : "disabled",
             voice_mic_i2s_is_active() ? "I2S1 active" : "disabled",
#if CONFIG_FERROFLUID_VOICE_SR_TEST_ENABLED
             voice_sr_test_is_active() ? "AFE/VAD active" : "disabled"
#else
             "disabled"
#endif
    );
}
