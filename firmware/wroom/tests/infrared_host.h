#pragma once
#include <assert.h>
#include "ir_host/esp_err.h"
#include "ir_host/esp_log.h"
#include "ir_host/freertos/FreeRTOS.h"
#ifndef CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED
#define CONFIG_FERROFLUID_IR_DUAL_TX_ENABLED 0
#endif
#define pdFALSE 0
#define ESP_ERR_INVALID_RESPONSE 0x108
#define CONFIG_FERROFLUID_IR_CARRIER_HZ 38000
typedef void *QueueHandle_t;
QueueHandle_t xQueueCreate(unsigned,size_t);
int xQueueSend(QueueHandle_t,const void *,unsigned);
int xQueueSendFromISR(QueueHandle_t,const void *,BaseType_t *);
int xQueueReceive(QueueHandle_t,void *,unsigned);
void xQueueReset(QueueHandle_t);
void vQueueDelete(QueueHandle_t);
int xTaskCreate(void (*)(void *),const char *,unsigned,void *,unsigned,void *);
void vTaskDelay(unsigned);
int64_t esp_timer_get_time(void);
const char *esp_err_to_name(esp_err_t);
esp_err_t gpio_set_level(int,unsigned);
esp_err_t gpio_reset_pin(int);
esp_err_t gpio_set_direction(int,int);
#define GPIO_MODE_OUTPUT 1
#define SIG_GPIO_OUT_IDX 256
typedef struct { uint32_t sig_out; } gpio_io_config_t;
esp_err_t gpio_get_io_config(int,gpio_io_config_t *);
void esp_rom_gpio_connect_out_signal(uint32_t,uint32_t,bool,bool);
typedef void *rmt_channel_handle_t;
typedef void *rmt_encoder_handle_t;
typedef union {
    struct { uint32_t duration0:15; uint32_t level0:1; uint32_t duration1:15; uint32_t level1:1; };
    uint32_t val;
} rmt_symbol_word_t;
typedef struct { size_t num_symbols; } rmt_tx_done_event_data_t;
typedef struct { bool (*on_trans_done)(rmt_channel_handle_t,const rmt_tx_done_event_data_t *,void *); } rmt_tx_event_callbacks_t;
esp_err_t rmt_tx_register_event_callbacks(rmt_channel_handle_t,const rmt_tx_event_callbacks_t *,void *);
typedef struct { size_t num_symbols; struct { bool is_last; } flags; } rmt_rx_done_event_data_t;
typedef struct { bool (*on_recv_done)(rmt_channel_handle_t,const rmt_rx_done_event_data_t *,void *); } rmt_rx_event_callbacks_t;
#define RMT_CLK_SRC_DEFAULT 0
typedef struct { int gpio_num,clk_src,resolution_hz;size_t mem_block_symbols; } rmt_rx_channel_config_t;
typedef struct { int gpio_num,clk_src,resolution_hz;size_t mem_block_symbols,trans_queue_depth; } rmt_tx_channel_config_t;
typedef struct { uint32_t signal_range_min_ns,signal_range_max_ns; } rmt_receive_config_t;
typedef struct { int frequency_hz;float duty_cycle; } rmt_carrier_config_t;
typedef struct { int loop_count;struct { unsigned eot_level,queue_nonblocking; } flags; } rmt_transmit_config_t;
typedef struct { int unused; } rmt_copy_encoder_config_t;
esp_err_t rmt_new_rx_channel(const rmt_rx_channel_config_t *,rmt_channel_handle_t *);
esp_err_t rmt_new_tx_channel(const rmt_tx_channel_config_t *,rmt_channel_handle_t *);
esp_err_t rmt_apply_carrier(rmt_channel_handle_t,const rmt_carrier_config_t *);
esp_err_t rmt_rx_register_event_callbacks(rmt_channel_handle_t,const rmt_rx_event_callbacks_t *,void *);
esp_err_t rmt_new_copy_encoder(const rmt_copy_encoder_config_t *,rmt_encoder_handle_t *);
esp_err_t rmt_enable(rmt_channel_handle_t);
esp_err_t rmt_disable(rmt_channel_handle_t);
esp_err_t rmt_receive(rmt_channel_handle_t,void *,size_t,const rmt_receive_config_t *);
esp_err_t rmt_transmit(rmt_channel_handle_t,rmt_encoder_handle_t,const void *,size_t,const rmt_transmit_config_t *);
esp_err_t rmt_tx_wait_all_done(rmt_channel_handle_t,int);
esp_err_t rmt_encoder_reset(rmt_encoder_handle_t);
esp_err_t rmt_del_encoder(rmt_encoder_handle_t);
esp_err_t rmt_del_channel(rmt_channel_handle_t);
