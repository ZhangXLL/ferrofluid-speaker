#include "tts_spi_slave.h"
#include "tts_wire.h"
#include "audio_sink_service.h"
#include "sdkconfig.h"
#include "driver/spi_slave.h"
#include "driver/gpio.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <stdlib.h>
static uint8_t *s_tx,*s_rx;
static bool pins_valid(void)
{
    int pins[]={CONFIG_FERROFLUID_TTS_SPI_SCLK_GPIO,CONFIG_FERROFLUID_TTS_SPI_MOSI_GPIO,
        CONFIG_FERROFLUID_TTS_SPI_MISO_GPIO,CONFIG_FERROFLUID_TTS_SPI_CS_GPIO,CONFIG_FERROFLUID_TTS_SPI_READY_GPIO};
    for(unsigned i=0;i<5;++i) {
        int p=pins[i];
        if(!GPIO_IS_VALID_OUTPUT_GPIO(p)||(p>=6&&p<=11)||p==0||p==2||p==5||p==12||p==15||
           p==CONFIG_EXAMPLE_I2S_BCK_PIN||p==CONFIG_EXAMPLE_I2S_LRCK_PIN||p==CONFIG_EXAMPLE_I2S_DATA_PIN||
           p==CONFIG_FERROFLUID_UART_LINK_TX_GPIO||p==CONFIG_FERROFLUID_UART_LINK_RX_GPIO)return false;
        for(unsigned j=0;j<i;++j)if(pins[j]==p)return false;
    }
    return true;
}
static void ready_high(spi_slave_transaction_t *t) {(void)t;gpio_set_level(CONFIG_FERROFLUID_TTS_SPI_READY_GPIO,1);}
static void ready_low(spi_slave_transaction_t *t) {(void)t;gpio_set_level(CONFIG_FERROFLUID_TTS_SPI_READY_GPIO,0);}
static void worker(void *arg)
{
    (void)arg;tts_packet_t packet;uint8_t error=0;
    spi_slave_transaction_t trans={.length=TTS_WIRE_SIZE*8,.tx_buffer=s_tx,.rx_buffer=s_rx};
    for(;;) {
        audio_sink_srv_tts_reply(&packet,error);tts_pack(s_tx,&packet);
        if(spi_slave_queue_trans(SPI2_HOST,&trans,portMAX_DELAY)!=ESP_OK)break;
        spi_slave_transaction_t *done=NULL;
        /* 超时不重用仍属 DMA 的缓冲；音频任务独立执行断流期限。 */
        esp_err_t err;
        do {err=spi_slave_get_trans_result(SPI2_HOST,&done,pdMS_TO_TICKS(100));}while(err==ESP_ERR_TIMEOUT);
        if(err!=ESP_OK)break;
        error=trans.trans_len==TTS_WIRE_SIZE*8 && tts_unpack(&packet,s_rx)?audio_sink_srv_tts_request(&packet):TTS_E_FRAME;
    }
    gpio_set_level(CONFIG_FERROFLUID_TTS_SPI_READY_GPIO,0);
    ESP_LOGE("tts_spi","SPI 接收任务退出，播报由音频任务超时结束");vTaskDelete(NULL);
}
esp_err_t tts_spi_slave_init(void)
{
    if(!pins_valid())return ESP_ERR_INVALID_ARG;
    tts_packet_t check={.type=TTS_POLL};
    if(audio_sink_srv_tts_request(&check)==TTS_E_AUDIO)return ESP_ERR_INVALID_STATE;
    s_tx=heap_caps_malloc(TTS_WIRE_SIZE,MALLOC_CAP_DMA|MALLOC_CAP_INTERNAL);
    s_rx=heap_caps_malloc(TTS_WIRE_SIZE,MALLOC_CAP_DMA|MALLOC_CAP_INTERNAL);
    if(!s_tx||!s_rx) {free(s_tx);free(s_rx);return ESP_ERR_NO_MEM;}
    gpio_config_t ready={.pin_bit_mask=1ULL<<((unsigned)CONFIG_FERROFLUID_TTS_SPI_READY_GPIO&63u),.mode=GPIO_MODE_OUTPUT};
    esp_err_t err=gpio_config(&ready);if(err!=ESP_OK)goto failed;
    gpio_set_level(CONFIG_FERROFLUID_TTS_SPI_READY_GPIO,0);
    spi_bus_config_t bus={.mosi_io_num=CONFIG_FERROFLUID_TTS_SPI_MOSI_GPIO,.miso_io_num=CONFIG_FERROFLUID_TTS_SPI_MISO_GPIO,
        .sclk_io_num=CONFIG_FERROFLUID_TTS_SPI_SCLK_GPIO,.quadwp_io_num=-1,.quadhd_io_num=-1,.max_transfer_sz=TTS_WIRE_SIZE};
    /* slave mode 1 配 master mode 0：实测两板同 mode 时 MISO 恒偏移1位（mode0左移/mode1右移，
     * 与频率无关），说明 ESP32 slave 输出沿与 S3 master 采样沿差半拍。错开一个 CPHA 补偿。 */
    spi_slave_interface_config_t slave={.spics_io_num=CONFIG_FERROFLUID_TTS_SPI_CS_GPIO,.mode=1,.queue_size=1,
        .post_setup_cb=ready_high,.post_trans_cb=ready_low};
    err=spi_slave_initialize(SPI2_HOST,&bus,&slave,SPI_DMA_CH_AUTO);if(err!=ESP_OK)goto failed;
    if(xTaskCreate(worker,"tts_spi",4096,NULL,5,NULL)!=pdPASS) {(void)spi_slave_free(SPI2_HOST);err=ESP_ERR_NO_MEM;goto failed;}
    ESP_LOGI("tts_spi","独立 SPI PCM 接收已启动；未创建第二个 I2S 写任务");return ESP_OK;
failed:free(s_tx);free(s_rx);return err;
}
