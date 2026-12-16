#include "uart_link.h"

#include <stdint.h>
#include <string.h>

#include "driver/uart.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include "sdkconfig.h"
#include "prompt_session.h"
#include "esp_random.h"
#include "ir_wire.h"
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "ir_library_wire.h"
static bool s_library_capable,s_library_ack_ready;
static uint8_t s_library_ack[64];
static uint32_t s_library_sequence;
#endif

#define UART_LINK_TAG "uart_link"
#define UART_LINK_PORT UART_NUM_1
#define UART_LINK_SOF0 0x55
#define UART_LINK_SOF1 0xAA
#define UART_LINK_VERSION 1
#define UART_LINK_MAX_PAYLOAD 64
#define UART_LINK_RX_BUFFER 1024
#define UART_LINK_TX_BUFFER 1024
#define UART_LINK_HELLO_INTERVAL_MS 2000
#define UART_LINK_HEARTBEAT_INTERVAL_MS 1000
#define UART_LINK_COMMAND_ACK_TIMEOUT_MS 250
#define UART_LINK_COMMAND_MAX_ATTEMPTS 3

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
static bool s_peer_seen;
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED
static portMUX_TYPE s_ir_lock=portMUX_INITIALIZER_UNLOCKED;
static uint32_t s_ir_boot,s_ir_epoch,s_ir_transaction,s_ir_peer_ms;
static int64_t s_ir_seen_us;
static uint8_t s_ir_ack[IR_WIRE_RESULT_BYTES];
static bool s_ir_ack_ready;
#endif
static uint8_t s_sequence;
static uint32_t s_tx_frames;
static uint32_t s_rx_frames;
static uint32_t s_crc_errors;
static uint32_t s_bad_frames;
static uint32_t s_command_retries;
static uint32_t s_command_timeouts;
static TaskHandle_t s_task;
static SemaphoreHandle_t s_tx_mutex;
static SemaphoreHandle_t s_command_mutex;
static SemaphoreHandle_t s_command_ack_sem;
static uint8_t s_ack_sequence;
static uint8_t s_ack_command;
static uint8_t s_ack_status;
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
static portMUX_TYPE s_prompt_lock = portMUX_INITIALIZER_UNLOCKED;
static prompt_session_t s_prompt;
static uint32_t s_next_session;
static bool s_prompt_capable;
static int64_t s_prompt_peer_ms;
#endif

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
                            bool reuse_sequence, uint8_t sequence_override,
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
    uint8_t sequence = reuse_sequence ? sequence_override : s_sequence++;
    frame[index++] = sequence;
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
        *out_sequence = sequence;
    }
    ++s_tx_frames;
    return ESP_OK;
}

static void parser_reset(frame_parser_t *parser)
{
    memset(parser, 0, sizeof(*parser));
    parser->state = PARSER_SOF0;
}

static void handle_frame(uint8_t type, uint8_t sequence, const uint8_t *payload, uint16_t length)
{
    (void)sequence;

    ++s_rx_frames;
    if (type == UART_LINK_HELLO_ACK || type == UART_LINK_HEARTBEAT_ACK) {
        if (!s_peer_seen) {
            ESP_LOGI(UART_LINK_TAG, "WROOM UART peer online");
        }
        s_peer_seen = true;
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED
        if (type==UART_LINK_HELLO_ACK) {
            portENTER_CRITICAL(&s_ir_lock);
            bool capable=length>=16 && memcmp(payload,"WROOM",5)==0 && payload[5]==1 && (payload[7]&1);
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
            s_library_capable=capable && (payload[7]&2);
#endif
            s_ir_boot=capable?ir_wire_u32(payload+8):0;s_ir_peer_ms=capable?ir_wire_u32(payload+12):0;s_ir_seen_us=esp_timer_get_time();
            portEXIT_CRITICAL(&s_ir_lock);
        }
#endif
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
        portENTER_CRITICAL(&s_prompt_lock);
        s_prompt_peer_ms = esp_timer_get_time() / 1000;
        if (type == UART_LINK_HELLO_ACK) {
            s_prompt_capable = length >= 7 && memcmp(payload, "WROOM", 5) == 0 &&
                payload[5] == 1 && (payload[6] & 1);
        }
        portEXIT_CRITICAL(&s_prompt_lock);
#endif
    } else if (type == UART_LINK_PROMPT_EVENT) {
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
        if (length == 6) {
            uint32_t session = (uint32_t)payload[0] | (uint32_t)payload[1] << 8 |
                (uint32_t)payload[2] << 16 | (uint32_t)payload[3] << 24;
            portENTER_CRITICAL(&s_prompt_lock);
            prompt_session_event(&s_prompt, session, payload[4], payload[5], esp_timer_get_time() / 1000);
            portEXIT_CRITICAL(&s_prompt_lock);
            ESP_LOGI(UART_LINK_TAG, "提示音会话=%lu 事件=%u 状态=%u",
                     (unsigned long)session, payload[4], payload[5]);
        }
#endif
    } else if (type == IR_WIRE_RESULT) {
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED
        if (length==IR_WIRE_RESULT_BYTES && payload[0]==IR_WIRE_VERSION) {
            portENTER_CRITICAL(&s_ir_lock);
            if (ir_wire_u32(payload+1)==s_ir_boot && ir_wire_u32(payload+5)==s_ir_epoch &&
                ir_wire_u32(payload+9)==s_ir_transaction) {
                memcpy(s_ir_ack,payload,length);s_ir_ack_ready=true;
            }
            portEXIT_CRITICAL(&s_ir_lock);
        }
#endif
    } else if (type == 12) {
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
        if(length==64&&payload[0]==IL_WIRE_VERSION&&payload[63]==0){
            portENTER_CRITICAL(&s_ir_lock);memcpy(s_library_ack,payload,64);s_library_ack_ready=true;portEXIT_CRITICAL(&s_ir_lock);
        }
#endif
    } else if (type == UART_LINK_COMMAND_ACK) {
        if (length == 3) {
            s_ack_command = payload[0];
            s_ack_status = payload[1];
            s_ack_sequence = payload[2];
            ESP_LOGI(UART_LINK_TAG, "AVRCP command 0x%02x ACK status=%u request_seq=%u",
                     s_ack_command, s_ack_status, s_ack_sequence);
            xSemaphoreGive(s_command_ack_sem);
        } else if (length == 2) {
            ESP_LOGW(UART_LINK_TAG, "legacy AVRCP ACK without request sequence command=0x%02x status=%u",
                     payload[0], payload[1]);
        } else {
            ESP_LOGW(UART_LINK_TAG, "invalid command ACK length=%u", length);
        }
    } else {
        ESP_LOGW(UART_LINK_TAG, "unexpected frame type=%u length=%u", type, length);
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
    int64_t next_hello = 0;
    int64_t next_heartbeat = 0;
    int64_t next_stats = 0;

    while (true) {
        int count = uart_read_bytes(UART_LINK_PORT, rx, sizeof(rx), pdMS_TO_TICKS(50));
        for (int i = 0; i < count; ++i) {
            parser_feed(&parser, rx[i]);
        }

        int64_t now_ms = esp_timer_get_time() / 1000;
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
        portENTER_CRITICAL(&s_prompt_lock);
        bool prompt_due = prompt_session_send_due(&s_prompt, now_ms);
        uint32_t prompt_id = s_prompt.id;
        uint8_t prompt_command = s_prompt.accepted ? 0 : 1;
        portEXIT_CRITICAL(&s_prompt_lock);
        if (prompt_due) {
            uint8_t request[5] = {(uint8_t)prompt_id, (uint8_t)(prompt_id >> 8),
                (uint8_t)(prompt_id >> 16), (uint8_t)(prompt_id >> 24), prompt_command};
            (void)send_frame(UART_LINK_PLAY_PROMPT, request, sizeof(request), false, 0, NULL);
        }
#endif
        if (now_ms >= next_hello) {
            uint8_t hello[] = { 'S', '3', 1
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED
                ,0,0,0,0
#endif
            };
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED
            ir_wire_put32(hello+3,s_ir_epoch);
#endif
            (void)send_frame(UART_LINK_HELLO, hello, sizeof(hello), false, 0, NULL);
            next_hello = now_ms + UART_LINK_HELLO_INTERVAL_MS;
        }
        if (now_ms >= next_heartbeat) {
            (void)send_frame(UART_LINK_HEARTBEAT, NULL, 0, false, 0, NULL);
            next_heartbeat = now_ms + UART_LINK_HEARTBEAT_INTERVAL_MS;
        }
        if (now_ms >= next_stats) {
#if !CONFIG_FERROFLUID_VOICE_LOG_FOCUS_ENABLED
            ESP_LOGI(UART_LINK_TAG,
                     "stats: rx=%lu tx=%lu crc_errors=%lu bad_frames=%lu retries=%lu timeouts=%lu peer=%s",
                     (unsigned long)s_rx_frames,
                     (unsigned long)s_tx_frames,
                     (unsigned long)s_crc_errors,
                     (unsigned long)s_bad_frames,
                     (unsigned long)s_command_retries,
                     (unsigned long)s_command_timeouts,
                     s_peer_seen ? "up" : "down");
#endif
            next_stats = now_ms + 5000;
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
    s_command_mutex = xSemaphoreCreateMutex();
    s_command_ack_sem = xSemaphoreCreateBinary();
    if (s_command_mutex == NULL || s_command_ack_sem == NULL) {
        if (s_command_mutex) vSemaphoreDelete(s_command_mutex);
        if (s_command_ack_sem) vSemaphoreDelete(s_command_ack_sem);
        vSemaphoreDelete(s_tx_mutex);
        s_command_mutex = NULL;
        s_command_ack_sem = NULL;
        s_tx_mutex = NULL;
        return ESP_ERR_NO_MEM;
    }
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED
    s_ir_epoch=esp_random();if (!s_ir_epoch) s_ir_epoch=1;
#endif
    s_active = true;
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
    s_next_session = esp_random();
#endif
    BaseType_t created = xTaskCreate(uart_link_task, "s3_uart_link", 3072, NULL, 4, &s_task);
    if (created != pdPASS) {
        s_active = false;
        vSemaphoreDelete(s_command_mutex);
        vSemaphoreDelete(s_command_ack_sem);
        vSemaphoreDelete(s_tx_mutex);
        s_command_mutex = NULL;
        s_command_ack_sem = NULL;
        s_tx_mutex = NULL;
        return ESP_ERR_NO_MEM;
    }
    ESP_LOGI(UART_LINK_TAG, "enabled: UART1 TX=GPIO%d RX=GPIO%d baud=%d",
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

bool ferrofluid_uart_prompt_begin(void)
{
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED && CONFIG_FERROFLUID_UART_LINK_ENABLED
    int64_t now = esp_timer_get_time() / 1000;
    portENTER_CRITICAL(&s_prompt_lock);
    bool available = s_active && s_prompt_capable && now - s_prompt_peer_ms < 4000 &&
        (s_prompt.phase == 0 || s_prompt.phase == 3);
    if (available) prompt_session_begin(&s_prompt, ++s_next_session, now);
    portEXIT_CRITICAL(&s_prompt_lock);
    return available;
#else
    return false;
#endif
}

bool ferrofluid_uart_prompt_played(void)
{
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED && CONFIG_FERROFLUID_UART_LINK_ENABLED
    portENTER_CRITICAL(&s_prompt_lock);
    bool played = prompt_session_played(&s_prompt);
    portEXIT_CRITICAL(&s_prompt_lock);
    return played;
#else
    return false;
#endif
}

bool ferrofluid_uart_prompt_finished(uint8_t *status)
{
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED && CONFIG_FERROFLUID_UART_LINK_ENABLED
    portENTER_CRITICAL(&s_prompt_lock);
    bool finished = prompt_session_finished(&s_prompt, esp_timer_get_time() / 1000);
    if (finished && status) *status = s_prompt.status;
    portEXIT_CRITICAL(&s_prompt_lock);
    return finished;
#else
    (void)status;
    return false;
#endif
}

esp_err_t ferrofluid_uart_link_send_avrcp(uint8_t command)
{
#if CONFIG_FERROFLUID_UART_LINK_ENABLED
    if (!s_active) {
        return ESP_ERR_INVALID_STATE;
    }
    switch (command) {
    case FERROFLUID_UART_AVRCP_PLAY:
    case FERROFLUID_UART_AVRCP_STOP:
    case FERROFLUID_UART_AVRCP_PAUSE:
    case FERROFLUID_UART_AVRCP_FORWARD:
    case FERROFLUID_UART_AVRCP_BACKWARD:
        break;
    default:
        return ESP_ERR_INVALID_ARG;
    }
    if (xSemaphoreTake(s_command_mutex, portMAX_DELAY) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }

    /* Remove an ACK left over from a completed transaction before starting a new one. */
    while (xSemaphoreTake(s_command_ack_sem, 0) == pdTRUE) {
    }

    esp_err_t result = ESP_ERR_TIMEOUT;
    uint8_t request_sequence = 0;
    for (int attempt = 0; attempt < UART_LINK_COMMAND_MAX_ATTEMPTS; ++attempt) {
        esp_err_t send_err = send_frame(UART_LINK_AVRCP_COMMAND, &command, 1,
                                        attempt > 0, request_sequence,
                                        &request_sequence);
        if (send_err != ESP_OK) {
            result = send_err;
            break;
        }
        if (attempt > 0) {
            ++s_command_retries;
            ESP_LOGW(UART_LINK_TAG, "retrying AVRCP command 0x%02x attempt=%d/%d seq=%u",
                     command, attempt + 1, UART_LINK_COMMAND_MAX_ATTEMPTS,
                     request_sequence);
        }

        TickType_t deadline = xTaskGetTickCount() +
                              pdMS_TO_TICKS(UART_LINK_COMMAND_ACK_TIMEOUT_MS);
        while (true) {
            TickType_t now = xTaskGetTickCount();
            if ((int32_t)(deadline - now) <= 0) {
                break;
            }
            if (xSemaphoreTake(s_command_ack_sem, deadline - now) != pdTRUE) {
                break;
            }
            if (s_ack_sequence != request_sequence || s_ack_command != command) {
                continue;
            }
            result = s_ack_status == 0 ? ESP_OK : ESP_FAIL;
            ESP_LOGI(UART_LINK_TAG, "AVRCP command 0x%02x completed status=%u attempts=%d",
                     command, s_ack_status, attempt + 1);
            xSemaphoreGive(s_command_mutex);
            return result;
        }
    }
    if (result == ESP_ERR_TIMEOUT) {
        ++s_command_timeouts;
        ESP_LOGW(UART_LINK_TAG, "AVRCP command 0x%02x ACK timeout after %d attempts",
                 command, UART_LINK_COMMAND_MAX_ATTEMPTS);
    }
    xSemaphoreGive(s_command_mutex);
    return result;
#else
    (void)command;
    return ESP_ERR_NOT_SUPPORTED;
#endif
}

bool ferrofluid_uart_ir_available(void)
{
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED && CONFIG_FERROFLUID_UART_LINK_ENABLED
    portENTER_CRITICAL(&s_ir_lock);
    bool available=s_active && s_ir_boot && esp_timer_get_time()-s_ir_seen_us<5000000LL;
    portEXIT_CRITICAL(&s_ir_lock);return available;
#else
    return false;
#endif
}
esp_err_t ferrofluid_uart_link_send_ir_revision(uint8_t code,uint32_t revision,uint32_t crc,int64_t deadline_us)
{
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED && CONFIG_FERROFLUID_UART_LINK_ENABLED
    if (!ferrofluid_uart_ir_available())return ESP_ERR_INVALID_STATE;
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    if(code!=1&&(code<16||code>254||!revision||!ferrofluid_uart_library_boot()))return ESP_ERR_INVALID_STATE;
#else
    (void)revision;(void)crc;if(code!=1)return ESP_ERR_INVALID_STATE;
#endif
    /* Share UART transaction ownership with AVRCP, but never block RX/parser. */
    if (xSemaphoreTake(s_command_mutex,pdMS_TO_TICKS(50))!=pdTRUE) return ESP_ERR_TIMEOUT;
    int64_t remaining=deadline_us-esp_timer_get_time();
    if (remaining<400000) {xSemaphoreGive(s_command_mutex);return ESP_ERR_TIMEOUT;}
    uint32_t boot,epoch,transaction,peer_now;
    portENTER_CRITICAL(&s_ir_lock);
    peer_now=s_ir_peer_ms+(uint32_t)((esp_timer_get_time()-s_ir_seen_us)/1000);
    boot=s_ir_boot;epoch=s_ir_epoch;transaction=s_ir_transaction==UINT32_MAX?0:++s_ir_transaction;s_ir_ack_ready=false;
    portEXIT_CRITICAL(&s_ir_lock);
    if (!transaction) {xSemaphoreGive(s_command_mutex);return ESP_ERR_INVALID_STATE;}
    uint8_t request[28]={IR_WIRE_VERSION};
    ir_wire_put32(request+1,boot);ir_wire_put32(request+5,epoch);ir_wire_put32(request+9,transaction);
    request[13]=code;unsigned ttl=remaining/1000>1000?1000:(unsigned)(remaining/1000);
    request[14]=(uint8_t)ttl;request[15]=(uint8_t)(ttl>>8);ir_wire_put32(request+16,peer_now+ttl);
    uint8_t type=IR_WIRE_SEND;uint16_t bytes=IR_WIRE_REQUEST_BYTES;
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    if(code!=1){type=IL_WIRE_EXECUTE;bytes=IL_EXEC_BYTES;ir_wire_put32(request+20,revision);ir_wire_put32(request+24,crc);}
#endif
    esp_err_t result=send_frame(type,request,bytes,false,0,NULL);
    int64_t until=esp_timer_get_time()+1200000;
    if (deadline_us<until) until=deadline_us;
    if (result==ESP_OK) {
        result=ESP_ERR_TIMEOUT;
        while (esp_timer_get_time()<until) {
            uint8_t ack[IR_WIRE_RESULT_BYTES];bool ready;
            portENTER_CRITICAL(&s_ir_lock);
            ready=s_ir_ack_ready;memcpy(ack,s_ir_ack,sizeof(ack));s_ir_ack_ready=false;
            portEXIT_CRITICAL(&s_ir_lock);
            if (ready && ir_wire_u32(ack+1)==boot && ir_wire_u32(ack+5)==epoch &&
                ir_wire_u32(ack+9)==transaction && ack[13]==code) {
                result=ack[14]==IR_RESULT_SENT?ESP_OK:ack[14]==IR_RESULT_TIMEOUT?ESP_ERR_TIMEOUT:ack[14]==IR_RESULT_REJECTED?ESP_ERR_INVALID_STATE:ESP_FAIL;break;
            }
            vTaskDelay(pdMS_TO_TICKS(5));
        }
    }
    xSemaphoreGive(s_command_mutex);return result;
#else
    (void)code;(void)revision;(void)crc;(void)deadline_us;return ESP_ERR_NOT_SUPPORTED;
#endif
}

esp_err_t ferrofluid_uart_link_send_ir(uint8_t code,int64_t deadline)
{return code==1?ferrofluid_uart_link_send_ir_revision(code,0,0,deadline):ESP_ERR_INVALID_ARG;}
uint32_t ferrofluid_uart_library_boot(void)
{
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    portENTER_CRITICAL(&s_ir_lock);uint32_t boot=s_library_capable&&s_active&&esp_timer_get_time()-s_ir_seen_us<5000000LL?s_ir_boot:0;portEXIT_CRITICAL(&s_ir_lock);return boot;
#else
    return 0;
#endif
}
esp_err_t ferrofluid_uart_library_request(const uint8_t request[64],uint8_t response[64])
{
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    if(!ferrofluid_uart_library_boot())return ESP_ERR_NOT_SUPPORTED;
    if(xSemaphoreTake(s_command_mutex,pdMS_TO_TICKS(50))!=pdTRUE)return ESP_ERR_TIMEOUT;
    uint8_t p[64];memcpy(p,request,64);portENTER_CRITICAL(&s_ir_lock);
    uint32_t boot=s_ir_boot,epoch=s_ir_epoch;ir_wire_put32(p+2,boot);ir_wire_put32(p+6,epoch);s_library_ack_ready=false;
    uint32_t seq=s_library_sequence==UINT32_MAX?0:++s_library_sequence;ir_wire_put32(p+48,seq);
    ir_wire_put32(p+52,s_ir_peer_ms+(uint32_t)((esp_timer_get_time()-s_ir_seen_us)/1000)+2000);
    portEXIT_CRITICAL(&s_ir_lock);if(!seq){xSemaphoreGive(s_command_mutex);return ESP_ERR_INVALID_STATE;}esp_err_t result=send_frame(IL_WIRE_REQUEST,p,64,false,0,NULL);
    int64_t until=esp_timer_get_time()+1500000;
    if(result==ESP_OK){result=ESP_ERR_TIMEOUT;while(esp_timer_get_time()<until){
        uint8_t ack[64];bool got;portENTER_CRITICAL(&s_ir_lock);got=s_library_ack_ready;memcpy(ack,s_library_ack,64);s_library_ack_ready=false;portEXIT_CRITICAL(&s_ir_lock);
        if(got&&ack[1]==p[1]&&ir_wire_u32(ack+2)==boot&&ir_wire_u32(ack+6)==epoch&&ir_wire_u32(ack+10)==ir_wire_u32(p+10)&&
            ir_wire_u32(ack+35)==seq){memcpy(response,ack,64);result=ESP_OK;break;}
        vTaskDelay(pdMS_TO_TICKS(5));}}
    xSemaphoreGive(s_command_mutex);return result;
#else
    (void)request;(void)response;return ESP_ERR_NOT_SUPPORTED;
#endif
}
