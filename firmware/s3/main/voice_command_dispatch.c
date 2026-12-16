#include "voice_command_dispatch.h"
#include "sdkconfig.h"

#include "esp_log.h"

#include "uart_link.h"
#include "command_dispatcher.h"

#if !CONFIG_FERROFLUID_COMMAND_DISPATCH_ENABLED
static const char *TAG = "voice_dispatch";
#endif

esp_err_t ferrofluid_voice_dispatch_local(int command_id)
{
#if CONFIG_FERROFLUID_COMMAND_DISPATCH_ENABLED
    command_intent_t intent;
    switch (command_id) {
    case FERROFLUID_VOICE_COMMAND_PLAY: intent = COMMAND_MUSIC_PLAY; break;
    case FERROFLUID_VOICE_COMMAND_PAUSE: intent = COMMAND_MUSIC_PAUSE; break;
    case FERROFLUID_VOICE_COMMAND_NEXT: intent = COMMAND_MUSIC_NEXT; break;
    case FERROFLUID_VOICE_COMMAND_PREVIOUS: intent = COMMAND_MUSIC_PREVIOUS; break;
    default: return ESP_ERR_INVALID_ARG;
    }
    return command_dispatcher_submit_local(COMMAND_SOURCE_VOICE, intent);
#else
    uint8_t avrcp_command;
    const char *name;

    switch (command_id) {
    case FERROFLUID_VOICE_COMMAND_PLAY:
        avrcp_command = FERROFLUID_UART_AVRCP_PLAY;
        name = "play";
        break;
    case FERROFLUID_VOICE_COMMAND_PAUSE:
        avrcp_command = FERROFLUID_UART_AVRCP_PAUSE;
        name = "pause";
        break;
    case FERROFLUID_VOICE_COMMAND_NEXT:
        avrcp_command = FERROFLUID_UART_AVRCP_FORWARD;
        name = "next";
        break;
    case FERROFLUID_VOICE_COMMAND_PREVIOUS:
        avrcp_command = FERROFLUID_UART_AVRCP_BACKWARD;
        name = "previous";
        break;
    default:
        ESP_LOGW(TAG, "unknown local command id=%d", command_id);
        return ESP_ERR_INVALID_ARG;
    }

    esp_err_t err = ferrofluid_uart_link_send_avrcp(avrcp_command);
    ESP_LOGI(TAG, "local command id=%d name=%s avrcp=0x%02x result=%s",
             command_id, name, avrcp_command, esp_err_to_name(err));
    return err;
#endif
}
