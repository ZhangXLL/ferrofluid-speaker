#include "network_pairing_runtime.h"
#include "ferrofluid_driver.h"
#include "tuning_port.h"
#include "uart_link.h"
#include "command_dispatcher.h"
#include "sdkconfig.h"
#if CONFIG_FERROFLUID_NETWORK_CONFIG_ENABLED
#include "network_config_diag.h"
#endif
#include "tts_manager.h"
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
#include "dialog_session.h"
#endif
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
#include "asr_capture.h"
#endif
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "ir_library_manager.h"
#endif
#if CONFIG_FERROFLUID_PROVISIONING_ENABLED
#include "wifi_provision.h"
#endif
#include "esp_timer.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "driver/gpio.h"
#include "driver/ledc.h"
#include <stdio.h>
#include <string.h>

#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED && (CONFIG_FERROFLUID_PWM_GPIO != 18 || CONFIG_FERROFLUID_ACTUATOR_TEST)
#error "Music hardware test requires GPIO18 and standalone test disabled"
#endif
#if CONFIG_FERROFLUID_MUSIC_MIN_PERCENT > CONFIG_FERROFLUID_MUSIC_MAX_PERCENT
#error "Music minimum exceeds maximum"
#endif
#define DRIVER_PERIOD_MS 10
#define PWM_FULL_SCALE 1024U
typedef struct { uint16_t duty; int64_t deadline_us; } intensity_request_t;
static QueueHandle_t s_requests;
static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static uint16_t s_logical_duty, s_applied_duty;
static int64_t s_prompt_guard_until;

void ferrofluid_driver_prompt_guard(int64_t until_us)
{
    portENTER_CRITICAL(&s_lock);
    s_prompt_guard_until = until_us;
    portEXIT_CRITICAL(&s_lock);
}

bool ferrofluid_driver_prompt_inhibited(void)
{
    if (ff_tuning_live()) return false;
    int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&s_lock);
    bool inhibited = now < s_prompt_guard_until;
    portEXIT_CRITICAL(&s_lock);
#if CONFIG_FERROFLUID_TTS_ENABLED
    inhibited=inhibited || tts_manager_playback_guard();
#endif
    return inhibited;
}
#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
static int64_t s_armed_until;
static bool s_ready;
/* 0秒表示持续接受音乐事件，不表示GPIO持续高电平。 */
static int64_t session_deadline(int64_t now)
{
    return CONFIG_FERROFLUID_MUSIC_TEST_SECONDS == 0 ? INT64_MAX :
        now + CONFIG_FERROFLUID_MUSIC_TEST_SECONDS * 1000000LL;
}
#endif

bool ferrofluid_driver_start(void) {
#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
    int64_t now=esp_timer_get_time();
    portENTER_CRITICAL(&s_lock);
    bool ready=s_ready;
    if(ready && now>=s_armed_until)s_armed_until=session_deadline(now);
    portEXIT_CRITICAL(&s_lock);
    return ready;
#else
    return false;
#endif
}

/* 单元素最新值邮箱。默认逻辑固件仍限制20%，音乐专用版本按新授权上限。 */
void ferrofluid_driver_request(uint16_t duty, int64_t deadline_us)
{
#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
    const uint16_t ceiling = CONFIG_FERROFLUID_MUSIC_MAX_PERCENT * 10;
#else
    const uint16_t ceiling = CONFIG_FERROFLUID_PWM_MAX_DUTY_PERCENT * 10;
#endif
    intensity_request_t request = {duty > ceiling ? ceiling : duty, deadline_us};
    if (s_requests) xQueueOverwrite(s_requests, &request);
}

#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
/* 串口只改变使能期限，不直接操作输出。start不能延长正在运行的测试。 */
static void music_console_task(void *arg)
{
#if CONFIG_FERROFLUID_TTS_ENABLED || CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    char line[520];
#elif CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED || CONFIG_FERROFLUID_IR_BACKEND_ENABLED
    char line[96];
#else
    char line[16];
#endif
    size_t used=0; bool overflow=false;
    ESP_LOGI("music_control", "Commands: start / stop / 0; avrcp_play / avrcp_pause / avrcp_next / avrcp_prev / avrcp_stop; session=%ds (0=continuous); wait for ready",
             CONFIG_FERROFLUID_MUSIC_TEST_SECONDS);
    for (;;) {
        int c=getchar();
        if(c==EOF) { clearerr(stdin); vTaskDelay(pdMS_TO_TICKS(20)); continue; }
        if(npr_console_feed(c)){used=0;overflow=false;continue;}
        if(c=='\r' || c=='\n') {
            if(!used && !overflow) continue;
            line[used]=0;
            if (!overflow && ff_tuning_console(line)) { used=0; overflow=false; continue; }
#if CONFIG_FERROFLUID_NETWORK_CONFIG_ENABLED
            if(!overflow&&network_config_diag_console(line)){used=0;overflow=false;continue;}
#endif
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
            if(!overflow&&dialog_session_console(line)){used=0;overflow=false;continue;}
#endif
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
            if(!overflow&&asr_capture_console(line)){used=0;overflow=false;continue;}
#endif
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
            if(!overflow&&ir_library_manager_console(line)){used=0;overflow=false;continue;}
#endif
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED || CONFIG_FERROFLUID_IR_BACKEND_ENABLED
            if(!overflow && !strncmp(line,"device ",7)) {
                char target[COMMAND_TARGET_BYTES],action[16],extra[2];
                int fields=sscanf(line+7,"%32s %15s %1s",target,action,extra);
                esp_err_t err=ESP_ERR_INVALID_ARG;
                if(fields==2 && (!strcmp(action,"turn_on") || !strcmp(action,"turn_off") || !strcmp(action,"toggle")))
                    err=command_dispatcher_submit_target(COMMAND_SOURCE_CONSOLE,
                        !strcmp(action,"turn_on")?COMMAND_DEVICE_TURN_ON:!strcmp(action,"turn_off")?COMMAND_DEVICE_TURN_OFF:COMMAND_DEVICE_TOGGLE,target);
                printf("设备请求提交：%s（最终结果看设备/音乐结果日志，不代表实际动作成功）\n",esp_err_to_name(err));
                used=0;overflow=false;continue;
            }
#endif
#if CONFIG_FERROFLUID_TTS_ENABLED
            if(!overflow && (!strncmp(line,"tts ",4)||!strcmp(line,"tts_cancel")||!strcmp(line,"tts_status")||!strcmp(line,"tts_selftest")||!strcmp(line,"tts_stream_selftest")||!strcmp(line,"tts_answer_selftest")||!strcmp(line,"tts_check"))) {
                if(!strcmp(line,"tts_cancel"))tts_manager_cancel();
                else if(!strcmp(line,"tts_status"))tts_manager_print_status();
                else if(!strcmp(line,"tts_check"))printf("TTS 检查结果：%s（不调用云端；配置项1=已填写、0=未填写）\n",esp_err_to_name(tts_manager_check()));
                else if(!strcmp(line,"tts_answer_selftest"))printf("answer_selftest accepted=%s (inspect completion logs)\n",esp_err_to_name(tts_manager_answer_selftest()));
                else if(!strcmp(line,"tts_stream_selftest"))printf("stream_selftest accepted=%s (inspect completion logs)\n",esp_err_to_name(tts_manager_stream_selftest()));
                else if(!strcmp(line,"tts_selftest"))printf("TTS 本地自测：%s（看 tts_status/串口日志确认终态）\n",esp_err_to_name(tts_manager_selftest()));
                else printf("TTS 请求：%s\n",esp_err_to_name(tts_manager_speak(line+4)));
                memset(line,0,sizeof(line));used=0;overflow=false;continue;
            }
#endif
            bool start=!overflow && !strcmp(line,"start");
            bool stop=!overflow && (!strcmp(line,"stop") || !strcmp(line,"0"));
            if (stop && ff_tuning_owned()) ff_tuning_stop();
            uint8_t avrcp_command = 0;
            if (!overflow) {
                if (!strcmp(line, "avrcp_play")) avrcp_command = FERROFLUID_UART_AVRCP_PLAY;
                else if (!strcmp(line, "avrcp_pause")) avrcp_command = FERROFLUID_UART_AVRCP_PAUSE;
                else if (!strcmp(line, "avrcp_next")) avrcp_command = FERROFLUID_UART_AVRCP_FORWARD;
                else if (!strcmp(line, "avrcp_prev")) avrcp_command = FERROFLUID_UART_AVRCP_BACKWARD;
                else if (!strcmp(line, "avrcp_stop")) avrcp_command = FERROFLUID_UART_AVRCP_STOP;
            }
            int64_t now=esp_timer_get_time();
            portENTER_CRITICAL(&s_lock);
            if(stop) s_armed_until=0;
            bool ready=s_ready;
            if(start && ready && now>=s_armed_until)
                s_armed_until=session_deadline(now);
            portEXIT_CRITICAL(&s_lock);
#if CONFIG_FERROFLUID_PROVISIONING_ENABLED
            if (!overflow && !strcmp(line, "wifi_setup")) {
                esp_err_t err = wifi_provision_open();
                printf("Wi-Fi setup request: %s\n", esp_err_to_name(err));
                used=0; overflow=false;
                continue;
            }
#endif
            if (avrcp_command) {
#if CONFIG_FERROFLUID_COMMAND_DISPATCH_ENABLED
                command_intent_t intent = COMMAND_MUSIC_PLAY;
                if (avrcp_command == FERROFLUID_UART_AVRCP_PAUSE) intent = COMMAND_MUSIC_PAUSE;
                else if (avrcp_command == FERROFLUID_UART_AVRCP_FORWARD) intent = COMMAND_MUSIC_NEXT;
                else if (avrcp_command == FERROFLUID_UART_AVRCP_BACKWARD) intent = COMMAND_MUSIC_PREVIOUS;
                else if (avrcp_command == FERROFLUID_UART_AVRCP_STOP) intent = COMMAND_MUSIC_STOP;
                esp_err_t err = command_dispatcher_submit_local(COMMAND_SOURCE_CONSOLE, intent);
#else
                esp_err_t err = ferrofluid_uart_link_send_avrcp(avrcp_command);
#endif
                ESP_LOGI("music_control", "AVRCP command 0x%02x: %s",
                         avrcp_command, esp_err_to_name(err));
            } else ESP_LOGI("music_control", "%s", stop?"stopped":start?
                (ready?"start accepted (active session not extended)":"not ready; retry after initialization"):
                "use start/stop/0");
            used=0; overflow=false;
        } else if(used<sizeof(line)-1) line[used++]=(char)c;
        else overflow=true;
    }
}
#endif

/* 唯一硬件所有者：数据/控制心跳过期、未手动使能或限时结束均输出0。
 * set_duty/update_duty由同一任务串行调用，不依赖fade服务。
 * 更新失败停LEDC并锁死，必须复位；日志是驱动命令值，不是电流实测。 */
static void pwm_queue_task(void *arg)
{
    intensity_request_t latest={0};
    bool healthy=true;
    uint16_t applied=0;
    for (;;) {
        xQueueReceive(s_requests,&latest,pdMS_TO_TICKS(DRIVER_PERIOD_MS));
        int64_t now=esp_timer_get_time();
        uint16_t logical=now<latest.deadline_us?latest.duty:0;
        uint16_t duty=0;
#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
        portENTER_CRITICAL(&s_lock);
        bool armed=now<s_armed_until;
        portEXIT_CRITICAL(&s_lock);
        if(armed && healthy && !ferrofluid_driver_prompt_inhibited()) duty=logical;
        if(duty!=applied) {
            /* 10位分辨率的1024表示恒高；ESP32-S3该分辨率允许此值。 */
            esp_err_t err=ledc_set_duty(LEDC_LOW_SPEED_MODE,LEDC_CHANNEL_0,
                                      PWM_FULL_SCALE*duty/1000);
            if(err==ESP_OK) err=ledc_update_duty(LEDC_LOW_SPEED_MODE,LEDC_CHANNEL_0);
            if(err!=ESP_OK) {
                ledc_stop(LEDC_LOW_SPEED_MODE,LEDC_CHANNEL_0,0);
                healthy=false; duty=0;
                ESP_LOGE("music_control","LEDC fault latched OFF: %s",esp_err_to_name(err));
            }
        }
#endif
        applied=duty;
        portENTER_CRITICAL(&s_lock);
        s_logical_duty=logical; s_applied_duty=applied;
        portEXIT_CRITICAL(&s_lock);
        (void)healthy;
    }
}

/* 默认GPIO=-1时完全不配置输出；音乐测试版本先低电平和0%再启动任务。 */
esp_err_t ferrofluid_driver_init(void)
{
    if(s_requests) return ESP_OK;
#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
    ESP_ERROR_CHECK(gpio_set_level(GPIO_NUM_18,0));
    ESP_ERROR_CHECK(gpio_set_direction(GPIO_NUM_18,GPIO_MODE_OUTPUT));
    ledc_timer_config_t timer={.speed_mode=LEDC_LOW_SPEED_MODE,
        .duty_resolution=LEDC_TIMER_10_BIT,.timer_num=LEDC_TIMER_0,
        .freq_hz=CONFIG_FERROFLUID_PWM_FREQUENCY_HZ,.clk_cfg=LEDC_AUTO_CLK};
    ESP_ERROR_CHECK(ledc_timer_config(&timer));
    ledc_channel_config_t channel={.gpio_num=18,.speed_mode=LEDC_LOW_SPEED_MODE,
        .channel=LEDC_CHANNEL_0,.timer_sel=LEDC_TIMER_0,.duty=0,.hpoint=0};
    ESP_ERROR_CHECK(ledc_channel_config(&channel));
#endif
    s_requests=xQueueCreate(1,sizeof(intensity_request_t));
    if(!s_requests) return ESP_ERR_NO_MEM;
    if(xTaskCreate(pwm_queue_task,"MusicPwm",3072,NULL,7,NULL)!=pdPASS) {
        vQueueDelete(s_requests); s_requests=NULL; return ESP_ERR_NO_MEM;
    }
#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
#if CONFIG_FERROFLUID_TTS_ENABLED
    const unsigned console_stack=6144;
#else
    const unsigned console_stack=3072;
#endif
    if(xTaskCreate(music_console_task,"MusicConsole",console_stack,NULL,3,NULL)!=pdPASS)
        return ESP_ERR_NO_MEM;
#endif
    return ESP_OK;
}

/* 返回软件目标或已提交给驱动的值，不能证明电流或磁场。 */
void ferrofluid_driver_ready(void)
{
#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
    int64_t now=esp_timer_get_time();
    portENTER_CRITICAL(&s_lock);
    /* 重复调用不会撤销用户stop或重启限时测试。 */
    if(!s_ready) {
        s_ready=true;
#if CONFIG_FERROFLUID_MUSIC_AUTO_START
        s_armed_until=session_deadline(now);
#endif
    }
    portEXIT_CRITICAL(&s_lock);
    ESP_LOGI("music_control","ready: armed=%d session_seconds=%d (0=continuous music events)",
             ferrofluid_driver_is_armed(),CONFIG_FERROFLUID_MUSIC_TEST_SECONDS);
    (void)now;
#endif
}

bool ferrofluid_driver_is_armed(void)
{
#if CONFIG_FERROFLUID_AUDIO_PWM_ENABLED
    int64_t now=esp_timer_get_time();
    portENTER_CRITICAL(&s_lock);
    bool armed=now<s_armed_until;
    portEXIT_CRITICAL(&s_lock);
    return armed;
#else
    return false;
#endif
}

uint16_t ferrofluid_driver_get_logical_duty(void)
{
    portENTER_CRITICAL(&s_lock); uint16_t duty=s_logical_duty;
    portEXIT_CRITICAL(&s_lock); return duty;
}
uint16_t ferrofluid_driver_get_duty(void)
{
    portENTER_CRITICAL(&s_lock); uint16_t duty=s_applied_duty;
    portEXIT_CRITICAL(&s_lock); return duty;
}
esp_err_t ferrofluid_driver_set_intensity(uint8_t percent)
{
    if(percent) return ESP_ERR_INVALID_STATE;
    ferrofluid_driver_request(0,0); return ESP_OK;
}
uint8_t ferrofluid_driver_get_intensity(void) { return ferrofluid_driver_get_duty()/10; }
