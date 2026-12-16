#pragma once
#define ESP_A2D_MCT_SBC 0
#define ESP_A2D_SBC_CIE_SF_32K 1
#define ESP_A2D_SBC_CIE_SF_44K 2
#define ESP_A2D_SBC_CIE_SF_48K 4
#define ESP_A2D_SBC_CIE_CH_MODE_MONO 1
typedef struct { int type; struct { struct { unsigned samp_freq, ch_mode; } sbc_info; } cie; } esp_a2d_mcc_t;
