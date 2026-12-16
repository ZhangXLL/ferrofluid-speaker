/*
 * SPDX-FileCopyrightText: 2025-2026 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Unlicense OR CC0-1.0
 */

#include <stdio.h>
#include <string.h>

#include "esp_err.h"
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "nvs_flash.h"
#endif
#include "esp_log.h"
#include "esp_bt_device.h"
#include "esp_gap_bt_api.h"
#include "esp_a2dp_api.h"

#include "bt_app_core_utils.h"
#include "bredr_app_common_utils.h"
#include "a2dp_sink_common_utils.h"
#include "a2dp_utils_tags.h"
#include "uart_link.h"
#include "avrcp_control.h"
#if CONFIG_FERROFLUID_TTS_ENABLED
#include "tts_spi_slave.h"
#endif
#if CONFIG_EXAMPLE_A2DP_SINK_USE_EXTERNAL_CODEC == FALSE
#include "a2dp_sink_int_codec_utils.h"
#else
#include "a2dp_sink_ext_codec_utils.h"
#endif

/* device name */
static const char local_device_name[] = CONFIG_EXAMPLE_LOCAL_DEVICE_NAME;

/* event for stack up */
enum {
    BT_APP_EVT_STACK_UP = 0,
};

/********************************
 * STATIC FUNCTION DECLARATIONS
 *******************************/

/* Device callback function */
static void bt_app_dev_cb(esp_bt_dev_cb_event_t event, esp_bt_dev_cb_param_t *param);

/* GAP callback function */
static void bt_app_gap_cb(esp_bt_gap_cb_event_t event, esp_bt_gap_cb_param_t *param);

/* callback function for A2DP sink */
static void bt_app_a2d_cb(esp_a2d_cb_event_t event, esp_a2d_cb_param_t *param);

#if CONFIG_EXAMPLE_A2DP_SINK_USE_EXTERNAL_CODEC == FALSE
/* callback function for A2DP sink audio data stream */
static void bt_app_a2d_data_cb(const uint8_t *data, uint32_t len);
#else
/* callback function for A2DP sink undecoded audio data */
static void bt_app_a2d_audio_data_cb(esp_a2d_conn_hdl_t conn_hdl, esp_a2d_audio_buff_t *audio_buf);
#endif

/* handler for bluetooth stack enabled events */
static void bt_av_hdl_stack_evt(uint16_t event, void *p_param);

/*******************************
 * STATIC FUNCTION DEFINITIONS
 ******************************/

static void bt_app_dev_cb(esp_bt_dev_cb_event_t event, esp_bt_dev_cb_param_t *param)
{
    /*
     * 蓝牙设备层回调：
     * ESP-IDF 蓝牙协议栈产生设备相关事件时会进入这里，
     * 再交给通用 BR/EDR 事件处理函数完成日志输出和状态处理。
     */
    bredr_app_dev_evt_def_hdl(event, param);
}

static void bt_app_gap_cb(esp_bt_gap_cb_event_t event, esp_bt_gap_cb_param_t *param)
{
    /*
     * GAP 回调：
     * 负责转发蓝牙发现、配对、认证、连接参数等 GAP 事件。
     */
    bredr_app_gap_evt_def_hdl(event, param);
}

static void bt_app_a2d_cb(esp_a2d_cb_event_t event, esp_a2d_cb_param_t *param)
{
    /*
     * A2DP 控制事件回调：
     * 这里只做快速分发，不在蓝牙协议栈回调上下文中执行较重的业务处理。
     * 具体事件会通过工作队列发送给应用任务处理。
     */
    switch (event) {
    case ESP_A2D_PROF_STATE_EVT:
    case ESP_A2D_SNK_PSC_CFG_EVT:
    case ESP_A2D_SNK_SET_DELAY_VALUE_EVT:
    case ESP_A2D_SNK_GET_DELAY_VALUE_EVT: {
        /* A2DP 配置文件和延迟相关事件使用通用处理函数。 */
        bt_app_work_dispatch(bt_a2d_evt_def_hdl, event, param, sizeof(esp_a2d_cb_param_t), NULL, NULL);
        break;
    }
    case ESP_A2D_CONNECTION_STATE_EVT:
    case ESP_A2D_AUDIO_STATE_EVT:
    case ESP_A2D_AUDIO_CFG_EVT:
    case ESP_A2D_SEP_REG_STATE_EVT: {
#if CONFIG_EXAMPLE_A2DP_SINK_USE_EXTERNAL_CODEC == FALSE
        /*
         * 内部 codec 模式：ESP-IDF 已完成 SBC 解码，
         * 后续由内部音频服务把 PCM 数据送入 I2S。
         */
        bt_app_work_dispatch(bt_a2d_evt_int_codec_hdl, event, param, sizeof(esp_a2d_cb_param_t), NULL, NULL);
#else
        /*
         * 外部 codec 模式：事件交给外部 codec 处理路径。
         * 当前项目默认关闭此模式，因为 PCM5102A 只能接收 PCM，
         * 不能直接解码蓝牙传来的 SBC 压缩数据。
         */
        bt_app_work_dispatch(bt_a2d_evt_ext_codec_hdl, event, param, sizeof(esp_a2d_cb_param_t), NULL, NULL);
#endif
        break;
    }
    default:
        /* 收到当前应用未处理的 A2DP 事件时记录错误日志。 */
        ESP_LOGE(BT_AV_TAG, "Invalid A2DP event: %d", event);
        break;
    }
}

#if CONFIG_EXAMPLE_A2DP_SINK_USE_EXTERNAL_CODEC == FALSE
static void bt_app_a2d_data_cb(const uint8_t *data, uint32_t len)
{
    /*
     * 内部 codec 音频数据回调：
     * data 指向已经由 ESP-IDF SBC 解码完成的 PCM 数据，
     * len 是本次回调收到的字节数。数据继续交给音频处理函数，
     * 由其写入 ring buffer，再通过 I2S DMA 输出到 PCM5102A。
     */
    bt_a2d_data_hdl(data, len);
}
#else
static void bt_app_a2d_audio_data_cb(esp_a2d_conn_hdl_t conn_hdl, esp_a2d_audio_buff_t *audio_buf)
{
    /*
     * 外部 codec 音频数据回调：
     * 此时 audio_buf 通常仍是蓝牙收到的压缩音频缓冲区，
     * 交给外部 codec 路径处理；当前默认配置不会使用此函数。
     */
    bt_a2d_audio_data_hdl(conn_hdl, audio_buf);
}
#endif

static void bt_av_hdl_stack_evt(uint16_t event, void *p_param)
{
    /*
     * 蓝牙应用任务事件处理函数：
     * 负责在蓝牙协议栈启动完成后，集中完成设备名、回调、A2DP Sink
     * 和可发现/可连接状态的初始化。
     */
    ESP_LOGD(BT_AV_TAG, "%s event: %d", __func__, event);

    switch (event) {
    /* 蓝牙协议栈启动完成后会发送此事件。 */
    case BT_APP_EVT_STACK_UP: {
        /* 设置手机扫描时看到的蓝牙设备名称。 */
        esp_bt_gap_set_device_name(local_device_name);

        /* 注册经典蓝牙设备层和 GAP 层事件回调。 */
        esp_bt_dev_register_callback(bt_app_dev_cb);
        esp_bt_gap_register_callback(bt_app_gap_cb);

        /* AVRCP must be initialized before the A2DP profile. */
        ESP_ERROR_CHECK(ferrofluid_avrcp_init());

        /* 注册 A2DP 控制事件回调并初始化 A2DP Sink。 */
        esp_a2d_register_callback(&bt_app_a2d_cb);
        assert(esp_a2d_sink_init() == ESP_OK);

#if CONFIG_EXAMPLE_A2DP_SINK_USE_EXTERNAL_CODEC == FALSE
        /*
         * 内部 SBC 解码模式：注册已解码 PCM 数据回调。
         * 该回调的数据最终会通过 I2S 发往 PCM5102A。
         */
        esp_a2d_sink_register_data_callback(bt_app_a2d_data_cb);
#else
        /*
         * 外部 codec 模式：声明本 Sink 支持的 SBC 编解码能力。
         * 这里列出支持的采样率、声道模式、块长度和子带数量。
         */
        esp_a2d_mcc_t mcc = {0};
        mcc.type = ESP_A2D_MCT_SBC;
        mcc.cie.sbc_info.samp_freq = ESP_A2D_SBC_CIE_SF_16K |
                                     ESP_A2D_SBC_CIE_SF_32K |
                                     ESP_A2D_SBC_CIE_SF_44K |
                                     ESP_A2D_SBC_CIE_SF_48K;
        mcc.cie.sbc_info.ch_mode = ESP_A2D_SBC_CIE_CH_MODE_MONO |
                                   ESP_A2D_SBC_CIE_CH_MODE_DUAL_CHANNEL |
                                   ESP_A2D_SBC_CIE_CH_MODE_STEREO |
                                   ESP_A2D_SBC_CIE_CH_MODE_JOINT_STEREO;
        mcc.cie.sbc_info.block_len = ESP_A2D_SBC_CIE_BLOCK_LEN_4 |
                                     ESP_A2D_SBC_CIE_BLOCK_LEN_8 |
                                     ESP_A2D_SBC_CIE_BLOCK_LEN_12 |
                                     ESP_A2D_SBC_CIE_BLOCK_LEN_16;
        mcc.cie.sbc_info.num_subbands = ESP_A2D_SBC_CIE_NUM_SUBBANDS_4 | ESP_A2D_SBC_CIE_NUM_SUBBANDS_8;
        mcc.cie.sbc_info.alloc_mthd = ESP_A2D_SBC_CIE_ALLOC_MTHD_SNR | ESP_A2D_SBC_CIE_ALLOC_MTHD_LOUDNESS;
        mcc.cie.sbc_info.max_bitpool = 250;
        mcc.cie.sbc_info.min_bitpool = 2;
        /* 注册只支持 SBC 的 A2DP 音频流端点和外部音频数据回调。 */
        esp_a2d_sink_register_stream_endpoint(0, &mcc);
        esp_a2d_sink_register_audio_data_callback(bt_app_a2d_audio_data_cb);
#endif

        /* 查询 A2DP Sink 的默认延迟值。 */
        esp_a2d_sink_get_delay_value();

        /* 读取本机蓝牙设备名称，触发对应的设备信息事件。 */
        esp_bt_gap_get_device_name();

        /*
         * 打开可连接和一般可发现模式，等待手机搜索、配对并建立 A2DP 连接。
         */
        esp_bt_gap_set_scan_mode(ESP_BT_CONNECTABLE, ESP_BT_GENERAL_DISCOVERABLE);
        break;
    }
    /* 记录当前应用没有处理的蓝牙栈事件。 */
    default:
        ESP_LOGE(BT_AV_TAG, "%s unhandled event: %d", __func__, event);
        break;
    }
}

/*******************************
 * MAIN ENTRY POINT
 ******************************/

void app_main(void)
{
    /*
     * ESP-IDF 应用入口：
     * 先输出当前硬件和功能配置，再初始化经典蓝牙公共服务，
     * 最后启动蓝牙应用任务并投递“协议栈已启动”事件。
     */
    ESP_LOGI(BT_AV_TAG, "Ferrofluid WROOM A2DP sink booting");
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
#if CONFIG_FERROFLUID_TTS_ENABLED
    ESP_LOGI(BT_AV_TAG, "离线提示音 + SPI 动态 TTS，唯一 I2S 播放任务；实际版本见启动 app 信息");
#else
    ESP_LOGI(BT_AV_TAG, "离线我在提示音，常驻 I2S 播放任务；实际版本见启动 app 信息");
#endif
#endif

    /* 打印当前 I2S 三线连接使用的 GPIO，便于核对硬件接线。 */
    ESP_LOGI(BT_AV_TAG,
             "I2S TX: BCK=GPIO%d, LRCK=GPIO%d, DATA=GPIO%d; PCM5102A only",
             CONFIG_EXAMPLE_I2S_BCK_PIN,
             CONFIG_EXAMPLE_I2S_LRCK_PIN,
             CONFIG_EXAMPLE_I2S_DATA_PIN);

    /* 当前阶段只启用 WROOM 到 PCM5102A 的音频输出，不启用 ESP32-S3 扇出。 */
    ESP_LOGI(BT_AV_TAG, "ESP32-S3 PCM fan-out is intentionally not enabled");

#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    /* Never let the SDK BT helper erase persistent IR/BT data on init failure. */
    ESP_ERROR_CHECK(nvs_flash_init());
#endif
    esp_err_t uart_err = ferrofluid_uart_link_init();
    if (uart_err != ESP_OK && uart_err != ESP_ERR_NOT_SUPPORTED) {
        ESP_LOGE(BT_AV_TAG, "UART link unavailable: %s", esp_err_to_name(uart_err));
    }
#if CONFIG_FERROFLUID_TTS_ENABLED
    if(uart_err==ESP_OK) {
        esp_err_t tts_err=tts_spi_slave_init();
        if(tts_err!=ESP_OK)ESP_LOGW(BT_AV_TAG,"TTS SPI 未启动：%s；蓝牙音乐继续运行",esp_err_to_name(tts_err));
    }
#endif

    /* 初始化经典蓝牙控制器、协议栈公共服务及相关应用资源。 */
    ESP_ERROR_CHECK(bredr_app_common_init());

    /* 启动蓝牙应用工作任务，用于异步处理协议栈事件。 */
    bt_app_task_start_up();

    /*
     * 投递蓝牙栈启动事件：
     * 设备名称、A2DP Profile、数据回调和可连接状态会在工作任务中设置。
     */
    bt_app_work_dispatch(bt_av_hdl_stack_evt, BT_APP_EVT_STACK_UP, NULL, 0, NULL, NULL);
}
