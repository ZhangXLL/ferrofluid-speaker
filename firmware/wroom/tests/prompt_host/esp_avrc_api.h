#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"
typedef enum { ESP_AVRC_CT_CONNECTION_STATE_EVT, ESP_AVRC_CT_PASSTHROUGH_RSP_EVT,
               ESP_AVRC_CT_PROF_STATE_EVT } esp_avrc_ct_cb_event_t;
typedef enum { ESP_AVRC_TG_CONNECTION_STATE_EVT, ESP_AVRC_TG_SET_ABSOLUTE_VOLUME_CMD_EVT,
               ESP_AVRC_TG_REGISTER_NOTIFICATION_EVT, ESP_AVRC_TG_PROF_STATE_EVT } esp_avrc_tg_cb_event_t;
typedef union {
    struct { bool connected; } conn_stat;
    struct { uint8_t key_code, key_state, rsp_code; } psth_rsp;
    struct { int state; } avrc_ct_init_stat;
} esp_avrc_ct_cb_param_t;
typedef union {
    struct { bool connected; } conn_stat;
    struct { uint8_t volume; } set_abs_vol;
    struct { uint8_t event_id; uint32_t event_parameter; } reg_ntf;
    struct { int state; } avrc_tg_init_stat;
} esp_avrc_tg_cb_param_t;
typedef void (*esp_avrc_ct_cb_t)(esp_avrc_ct_cb_event_t, esp_avrc_ct_cb_param_t *);
typedef void (*esp_avrc_tg_cb_t)(esp_avrc_tg_cb_event_t, esp_avrc_tg_cb_param_t *);
typedef struct { uint16_t bits; } esp_avrc_rn_evt_cap_mask_t;
typedef union { uint8_t volume; } esp_avrc_rn_param_t;
typedef enum { ESP_AVRC_BIT_MASK_OP_SET } esp_avrc_bit_mask_op_t;
typedef enum { ESP_AVRC_RN_VOLUME_CHANGE=13 } esp_avrc_rn_event_ids_t;
typedef enum { ESP_AVRC_RN_RSP_INTERIM, ESP_AVRC_RN_RSP_CHANGED } esp_avrc_rn_rsp_t;
enum { ESP_AVRC_PT_CMD_PLAY=0x44, ESP_AVRC_PT_CMD_STOP=0x45, ESP_AVRC_PT_CMD_PAUSE=0x46,
       ESP_AVRC_PT_CMD_FORWARD=0x4b, ESP_AVRC_PT_CMD_BACKWARD=0x4c,
       ESP_AVRC_PT_CMD_STATE_PRESSED=0, ESP_AVRC_PT_CMD_STATE_RELEASED=1 };
esp_err_t esp_avrc_ct_register_callback(esp_avrc_ct_cb_t);
esp_err_t esp_avrc_ct_init(void);
esp_err_t esp_avrc_ct_deinit(void);
esp_err_t esp_avrc_tg_register_callback(esp_avrc_tg_cb_t);
esp_err_t esp_avrc_tg_init(void);
esp_err_t esp_avrc_tg_deinit(void);
bool esp_avrc_rn_evt_bit_mask_operation(esp_avrc_bit_mask_op_t, esp_avrc_rn_evt_cap_mask_t *, esp_avrc_rn_event_ids_t);
esp_err_t esp_avrc_tg_set_rn_evt_cap(const esp_avrc_rn_evt_cap_mask_t *);
esp_err_t esp_avrc_tg_send_rn_rsp(esp_avrc_rn_event_ids_t, esp_avrc_rn_rsp_t, esp_avrc_rn_param_t *);
esp_err_t esp_avrc_ct_send_passthrough_cmd(uint8_t, uint8_t, uint8_t);
