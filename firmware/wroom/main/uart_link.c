#include "uart_link.h"

#include <stdint.h>
#include <string.h>

#include "driver/uart.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include "sdkconfig.h"
#include "avrcp_control.h"
#include "audio_sink_service.h"
#if CONFIG_FERROFLUID_IR_REMOTE_ENABLED
#include "ir_remote.h"
#include "ir_wire.h"
#include "esp_timer.h"
#endif

#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "ir_library_service.h"
#include "ir_library_wire.h"
static esp_err_t library_reply(const uint8_t *,size_t);
#endif

#define UART_LINK_TAG "uart_link"
#define UART_LINK_PORT UART_NUM_2
#define UART_LINK_SOF0 0x55
#define UART_LINK_SOF1 0xAA
#define UART_LINK_VERSION 1
#define UART_LINK_MAX_PAYLOAD 64
#define UART_LINK_RX_BUFFER 1024
#define UART_LINK_TX_BUFFER 1024

enum uart_link_type {
    UART_LINK_HELLO = 1,
    UART_LINK_HELLO_ACK = 2,
    UART_LINK_HEARTBEAT = 3,
    UART_LINK_HEARTBEAT_ACK = 4,
    UART_LINK_AVRCP_COMMAND = 5,
    UART_LINK_COMMAND_ACK = 6,
    UART_LINK_PLAY_PROMPT = 7,
    UART_LINK_PROMPT_EVENT = 8,
};

typedef enum {
    PARSER_SOF0,
    PARSER_SOF1,
    PARSER_VERSION,
    PARSER_TYPE,
    PARSER_SEQ,
    PARSER_LEN_LO,
    PARSER_LEN_HI,
    PARSER_PAYLOAD,
    PARSER_CRC_LO,
    PARSER_CRC_HI,
} parser_state_t;

typedef struct {
    parser_state_t state;
    uint8_t type;
    uint8_t seq;
    uint16_t length;
    uint16_t offset;
    uint16_t crc_received;
    uint8_t payload[UART_LINK_MAX_PAYLOAD];
} frame_parser_t;

static bool s_active;
#if CONFIG_FERROFLUID_UART_LINK_ENABLED
static uint8_t s_sequence;
static uint32_t s_tx_frames;
static uint32_t s_rx_frames;
static uint32_t s_crc_errors;
static uint32_t s_bad_frames;
static uint32_t s_last_s3_frame_ms;
static bool s_last_command_valid;
static uint8_t s_last_command_sequence;
static uint8_t s_last_command;
static uint8_t s_last_command_status;
static TickType_t s_last_command_tick;
static TaskHandle_t s_task;
static SemaphoreHandle_t s_tx_mutex;
static bool s_prompt_ready;

static uint16_t crc16_ccitt(const uint8_t *data, size_t length)
{
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < length; ++i) {
        crc ^= (uint16_t)data[i] << 8;
        for (int bit = 0; bit < 8; ++bit) {
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021) : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

static esp_err_t send_frame(uint8_t type, const uint8_t *payload, uint16_t length,
                            uint8_t *out_sequence)
{
    if (length > UART_LINK_MAX_PAYLOAD) {
        return ESP_ERR_INVALID_SIZE;
    }

    if (xSemaphoreTake(s_tx_mutex, pdMS_TO_TICKS(100)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }

    uint8_t frame[2 + 5 + UART_LINK_MAX_PAYLOAD + 2];
    size_t index = 0;
    frame[index++] = UART_LINK_SOF0;
    frame[index++] = UART_LINK_SOF1;
    frame[index++] = UART_LINK_VERSION;
    frame[index++] = type;
    uint8_t tx_sequence = s_sequence++;
    frame[index++] = tx_sequence;
    frame[index++] = (uint8_t)(length & 0xFF);
    frame[index++] = (uint8_t)(length >> 8);
    if (length > 0 && payload != NULL) {
        memcpy(&frame[index], payload, length);
        index += length;
    }

    uint16_t crc = crc16_ccitt(&frame[2], 5 + length);
    frame[index++] = (uint8_t)(crc & 0xFF);
    frame[index++] = (uint8_t)(crc >> 8);

    int written = uart_write_bytes(UART_LINK_PORT, frame, index);
    xSemaphoreGive(s_tx_mutex);
    if (written != (int)index) {
        return ESP_FAIL;
    }
    if (out_sequence) {
        *out_sequence = tx_sequence;
    }
    ++s_tx_frames;
    return ESP_OK;
}

static void parser_reset(frame_parser_t *parser)
{
    memset(parser, 0, sizeof(*parser));
    parser->state = PARSER_SOF0;
}

#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
static void prompt_event(uint32_t session, uint8_t event, uint8_t status)
{
    uint8_t payload[6] = {session, session >> 8, session >> 16, session >> 24, event, status};
    (void)send_frame(UART_LINK_PROMPT_EVENT, payload, sizeof(payload), NULL);
}
#endif

#if CONFIG_FERROFLUID_IR_REMOTE_ENABLED
static esp_err_t ir_reply(const uint8_t *payload,size_t bytes)
{return send_frame(IR_WIRE_RESULT,payload,(uint16_t)bytes,NULL);}
#endif

#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
static esp_err_t library_reply(const uint8_t *p,size_t n){return send_frame(IL_WIRE_REPLY,p,(uint16_t)n,NULL);}
#endif

static void handle_frame(uint8_t type, uint8_t sequence, const uint8_t *payload, uint16_t length)
{
    s_last_s3_frame_ms = xTaskGetTickCount() * portTICK_PERIOD_MS;
    ++s_rx_frames;

    switch (type) {
    case UART_LINK_HELLO: {
        uint8_t ack[] = { 'W', 'R', 'O', 'O', 'M', 1, s_prompt_ready ? 1 : 0,
            0,0,0,0,0,0,0,0,0 };
#if CONFIG_FERROFLUID_IR_REMOTE_ENABLED
        if (length==7 && memcmp(payload,"S3",2)==0 && payload[2]==1)
            ir_remote_session(ir_wire_u32(payload+3));
        uint32_t boot=ir_remote_boot();ack[7]=boot?1:0;ir_wire_put32(ack+8,boot);
        ir_wire_put32(ack+12,(uint32_t)(esp_timer_get_time()/1000));
#endif
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
        if(ir_library_service_ready())ack[7]|=2;
#endif
        ESP_LOGI(UART_LINK_TAG, "S3 HELLO received; sending HELLO_ACK");
        (void)send_frame(UART_LINK_HELLO_ACK, ack, sizeof(ack), NULL);
        break;
    }
#if CONFIG_FERROFLUID_IR_REMOTE_ENABLED
    case IR_WIRE_SEND:ir_remote_receive(payload,length);break;
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    case IL_WIRE_REQUEST:ir_library_service_receive(payload,length);break;
    case IL_WIRE_EXECUTE:ir_remote_receive_revision(payload,length);break;
#endif
#endif
    case UART_LINK_HEARTBEAT:
        (void)send_frame(UART_LINK_HEARTBEAT_ACK, NULL, 0, NULL);
        break;
    case UART_LINK_AVRCP_COMMAND: {
        uint8_t ack[3] = {0, 1, sequence};
        esp_err_t err = ESP_ERR_INVALID_ARG;
        if (length == 1) {
            ack[0] = payload[0];
            TickType_t now = xTaskGetTickCount();
            bool duplicate = s_last_command_valid &&
                             s_last_command_sequence == sequence &&
                             s_last_command == payload[0] &&
                             (now - s_last_command_tick) <= pdMS_TO_TICKS(2000);
            if (duplicate) {
                ack[1] = s_last_command_status;
                err = ack[1] == 0 ? ESP_OK : ESP_FAIL;
                ESP_LOGW(UART_LINK_TAG,
                         "duplicate AVRCP command 0x%02x seq=%u; replaying ACK",
                         payload[0], sequence);
            } else {
                err = ferrofluid_avrcp_send_passthrough(payload[0]);
                ack[1] = (err == ESP_OK) ? 0 : 1;
                s_last_command_valid = true;
                s_last_command_sequence = sequence;
                s_last_command = payload[0];
                s_last_command_status = ack[1];
                s_last_command_tick = now;
            }
        }
        ESP_LOGI(UART_LINK_TAG, "AVRCP command 0x%02x seq=%u result=%s status=%u",
                 ack[0], sequence, esp_err_to_name(err), ack[1]);
        (void)send_frame(UART_LINK_COMMAND_ACK, ack, sizeof(ack), NULL);
        break;
    }
    case UART_LINK_PLAY_PROMPT:
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
        if (length == 5 && s_prompt_ready) {
            uint32_t session = (uint32_t)payload[0] | (uint32_t)payload[1] << 8 |
                (uint32_t)payload[2] << 16 | (uint32_t)payload[3] << 24;
            (void)audio_sink_srv_prompt_request(session, payload[4]);
        }
#endif
        break;
    default:
        ESP_LOGW(UART_LINK_TAG, "unexpected frame type=%u length=%u", type, length);
        break;
    }
}

static void parser_feed(frame_parser_t *parser, uint8_t byte)
{
    switch (parser->state) {
    case PARSER_SOF0:
        if (byte == UART_LINK_SOF0) {
            parser->state = PARSER_SOF1;
        }
        break;
    case PARSER_SOF1:
        if (byte == UART_LINK_SOF1) {
            parser->state = PARSER_VERSION;
        } else {
            parser->state = (byte == UART_LINK_SOF0) ? PARSER_SOF1 : PARSER_SOF0;
        }
        break;
    case PARSER_VERSION:
        if (byte != UART_LINK_VERSION) {
            ++s_bad_frames;
            parser_reset(parser);
        } else {
            parser->state = PARSER_TYPE;
        }
        break;
    case PARSER_TYPE:
        parser->type = byte;
        parser->state = PARSER_SEQ;
        break;
    case PARSER_SEQ:
        parser->seq = byte;
        parser->state = PARSER_LEN_LO;
        break;
    case PARSER_LEN_LO:
        parser->length = byte;
        parser->state = PARSER_LEN_HI;
        break;
    case PARSER_LEN_HI:
        parser->length |= (uint16_t)byte << 8;
        if (parser->length > UART_LINK_MAX_PAYLOAD) {
            ++s_bad_frames;
            parser_reset(parser);
        } else if (parser->length == 0) {
            parser->state = PARSER_CRC_LO;
        } else {
            parser->offset = 0;
            parser->state = PARSER_PAYLOAD;
        }
        break;
    case PARSER_PAYLOAD:
        parser->payload[parser->offset++] = byte;
        if (parser->offset >= parser->length) {
            parser->state = PARSER_CRC_LO;
        }
        break;
    case PARSER_CRC_LO:
        parser->crc_received = byte;
        parser->state = PARSER_CRC_HI;
        break;
    case PARSER_CRC_HI: {
        parser->crc_received |= (uint16_t)byte << 8;
        uint8_t crc_data[5 + UART_LINK_MAX_PAYLOAD];
        crc_data[0] = UART_LINK_VERSION;
        crc_data[1] = parser->type;
        crc_data[2] = parser->seq;
        crc_data[3] = (uint8_t)(parser->length & 0xFF);
        crc_data[4] = (uint8_t)(parser->length >> 8);
        memcpy(&crc_data[5], parser->payload, parser->length);
        if (crc16_ccitt(crc_data, 5 + parser->length) == parser->crc_received) {
            handle_frame(parser->type, parser->seq, parser->payload, parser->length);
        } else {
            ++s_crc_errors;
        }
        parser_reset(parser);
        break;
    }
    }
}

static void uart_link_task(void *arg)
{
    (void)arg;
    frame_parser_t parser;
    parser_reset(&parser);
    uint8_t rx[128];
    TickType_t next_stats = xTaskGetTickCount() + pdMS_TO_TICKS(5000);

    while (true) {
        int count = uart_read_bytes(UART_LINK_PORT, rx, sizeof(rx), pdMS_TO_TICKS(100));
        for (int i = 0; i < count; ++i) {
            parser_feed(&parser, rx[i]);
        }
        if (xTaskGetTickCount() >= next_stats) {
            ESP_LOGI(UART_LINK_TAG,
                     "stats: rx=%lu tx=%lu crc_errors=%lu bad_frames=%lu last_s3_ms=%lu",
                     (unsigned long)s_rx_frames,
                     (unsigned long)s_tx_frames,
                     (unsigned long)s_crc_errors,
                     (unsigned long)s_bad_frames,
                     (unsigned long)s_last_s3_frame_ms);
            next_stats += pdMS_TO_TICKS(5000);
        }
    }
}
#endif

esp_err_t ferrofluid_uart_link_init(void)
{
#if CONFIG_FERROFLUID_UART_LINK_ENABLED
    uart_config_t config = {
        .baud_rate = CONFIG_FERROFLUID_UART_LINK_BAUDRATE,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    esp_err_t err = uart_param_config(UART_LINK_PORT, &config);
    if (err != ESP_OK) {
        return err;
    }
    err = uart_set_pin(UART_LINK_PORT,
                       CONFIG_FERROFLUID_UART_LINK_TX_GPIO,
                       CONFIG_FERROFLUID_UART_LINK_RX_GPIO,
                       UART_PIN_NO_CHANGE,
                       UART_PIN_NO_CHANGE);
    if (err != ESP_OK) {
        return err;
    }
    err = uart_driver_install(UART_LINK_PORT, UART_LINK_RX_BUFFER, UART_LINK_TX_BUFFER, 0, NULL, 0);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        return err;
    }
    s_tx_mutex = xSemaphoreCreateMutex();
    if (s_tx_mutex == NULL) {
        return ESP_ERR_NO_MEM;
    }
    s_active = true;
#if CONFIG_FERROFLUID_IR_REMOTE_ENABLED
    esp_err_t ir_error=ir_remote_init(ir_reply);
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    if(ir_error==ESP_OK)ir_error=ir_library_service_init(library_reply);
#endif
    ESP_LOGI(UART_LINK_TAG,"IR remote initialized=%s",esp_err_to_name(ir_error));
#endif
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
    esp_err_t prompt_err = audio_sink_srv_prompt_init(prompt_event);
    s_prompt_ready = prompt_err == ESP_OK;
    ESP_LOGI(UART_LINK_TAG, "local prompt initialization: %s", esp_err_to_name(prompt_err));
#endif
    BaseType_t created = xTaskCreate(uart_link_task, "wroom_uart_link", 3072, NULL, 4, &s_task);
    if (created != pdPASS) {
        s_active = false;
        vSemaphoreDelete(s_tx_mutex);
        s_tx_mutex = NULL;
        return ESP_ERR_NO_MEM;
    }
    ESP_LOGI(UART_LINK_TAG, "enabled: UART2 TX=GPIO%d RX=GPIO%d baud=%d",
             CONFIG_FERROFLUID_UART_LINK_TX_GPIO,
             CONFIG_FERROFLUID_UART_LINK_RX_GPIO,
             CONFIG_FERROFLUID_UART_LINK_BAUDRATE);
    return ESP_OK;
#else
    return ESP_ERR_NOT_SUPPORTED;
#endif
}

bool ferrofluid_uart_link_is_active(void)
{
    return s_active;
}

