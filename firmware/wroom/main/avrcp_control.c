#include "avrcp_control.h"

#include "esp_avrc_api.h"
#include "esp_log.h"
#include "audio_volume.h"

static const char *TAG = "avrcp";
static volatile bool s_initialized;
static volatile bool s_connected;
static uint8_t s_transaction_label;

static void avrcp_target_callback(esp_avrc_tg_cb_event_t event, esp_avrc_tg_cb_param_t *param)
{
    switch (event) {
    case ESP_AVRC_TG_CONNECTION_STATE_EVT:
        /* A reconnect does not reset gain; the phone may then send its saved value. */
        ESP_LOGI(TAG, "手机音量通道%s，当前音量=%u/127",
                 param->conn_stat.connected ? "已连接" : "已断开", (unsigned)audio_volume_get());
        break;
    case ESP_AVRC_TG_SET_ABSOLUTE_VOLUME_CMD_EVT:
        audio_volume_set(param->set_abs_vol.volume);
        /* Do not print here: rapid slider events share BTC_TASK with decoding.
         * AudioDiag reports the current gain and received-command counter. */
        /* IDF replies to SetAbsoluteVolume. Do not echo a CHANGED notification
         * for a change initiated by this remote controller. */
        break;
    case ESP_AVRC_TG_REGISTER_NOTIFICATION_EVT:
        if (param->reg_ntf.event_id == ESP_AVRC_RN_VOLUME_CHANGE) {
            esp_avrc_rn_param_t response = {0};
            response.volume = audio_volume_get();
            esp_err_t err = esp_avrc_tg_send_rn_rsp(ESP_AVRC_RN_VOLUME_CHANGE,
                                                  ESP_AVRC_RN_RSP_INTERIM, &response);
            if (err != ESP_OK) ESP_LOGE(TAG, "回复手机音量查询失败: %d", err);
        }
        break;
    case ESP_AVRC_TG_PROF_STATE_EVT:
        ESP_LOGI(TAG, "音量目标端初始化状态=%d", param->avrc_tg_init_stat.state);
        break;
    default:
        break;
    }
}

static void avrcp_callback(esp_avrc_ct_cb_event_t event, esp_avrc_ct_cb_param_t *param)
{
    switch (event) {
    case ESP_AVRC_CT_CONNECTION_STATE_EVT:
        s_connected = param->conn_stat.connected;
        ESP_LOGI(TAG, "connection %s", s_connected ? "up" : "down");
        break;
    case ESP_AVRC_CT_PASSTHROUGH_RSP_EVT:
        ESP_LOGI(TAG, "passthrough response key=0x%02x state=%u rsp=%u",
                 param->psth_rsp.key_code, param->psth_rsp.key_state,
                 param->psth_rsp.rsp_code);
        break;
    case ESP_AVRC_CT_PROF_STATE_EVT:
        ESP_LOGI(TAG, "profile state=%d", param->avrc_ct_init_stat.state);
        break;
    default:
        ESP_LOGD(TAG, "event=%d", event);
        break;
    }
}

esp_err_t ferrofluid_avrcp_init(void)
{
    if (s_initialized) {
        return ESP_OK;
    }
    esp_err_t err = esp_avrc_ct_register_callback(avrcp_callback);
    if (err != ESP_OK) {
        return err;
    }
    err = esp_avrc_ct_init();
    if (err != ESP_OK) return err;
    err = esp_avrc_tg_register_callback(avrcp_target_callback);
    if (err == ESP_OK) err = esp_avrc_tg_init();
    if (err != ESP_OK) {
        esp_avrc_ct_deinit();
        return err;
    }
    esp_avrc_rn_evt_cap_mask_t events = {0};
    esp_avrc_rn_evt_bit_mask_operation(ESP_AVRC_BIT_MASK_OP_SET, &events, ESP_AVRC_RN_VOLUME_CHANGE);
    err = esp_avrc_tg_set_rn_evt_cap(&events);
    if (err != ESP_OK) {
        esp_avrc_tg_deinit();
        esp_avrc_ct_deinit();
        return err;
    }
    s_initialized = true;
    ESP_LOGI(TAG, "AVRCP 播放控制与手机音量控制已请求初始化，音量=%u/127", (unsigned)audio_volume_get());
    return ESP_OK;
}

esp_err_t ferrofluid_avrcp_send_passthrough(uint8_t key_code)
{
    if (!s_initialized || !s_connected) {
        return ESP_ERR_INVALID_STATE;
    }
    switch (key_code) {
    case ESP_AVRC_PT_CMD_PLAY:
    case ESP_AVRC_PT_CMD_STOP:
    case ESP_AVRC_PT_CMD_PAUSE:
    case ESP_AVRC_PT_CMD_FORWARD:
    case ESP_AVRC_PT_CMD_BACKWARD:
        break;
    default:
        return ESP_ERR_INVALID_ARG;
    }
    uint8_t tl = s_transaction_label++ & 0x0F;
    esp_err_t err = esp_avrc_ct_send_passthrough_cmd(
        tl, key_code, ESP_AVRC_PT_CMD_STATE_PRESSED);
    if (err != ESP_OK) {
        return err;
    }
    return esp_avrc_ct_send_passthrough_cmd(
        tl, key_code, ESP_AVRC_PT_CMD_STATE_RELEASED);
}

bool ferrofluid_avrcp_is_connected(void)
{
    return s_connected;
}
