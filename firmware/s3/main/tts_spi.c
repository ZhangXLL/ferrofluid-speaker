#include "tts_spi.h"
#include "tts_wire.h"
#include "answer_protocol.h"
#include "runtime_memory_diag.h"
#include "sdkconfig.h"
#include "driver/spi_master.h"
#include "driver/gpio.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include <stdlib.h>
static spi_device_handle_t s_device;
static uint8_t *s_tx,*s_rx;
static SemaphoreHandle_t s_ready_fell;
static bool s_bus_started,s_isr_attached;
static void ready_isr(void *arg)
{
    (void)arg; BaseType_t wake=pdFALSE;
    xSemaphoreGiveFromISR(s_ready_fell,&wake); if(wake) portYIELD_FROM_ISR();
}
static int64_t now_ms(void) {return esp_timer_get_time()/1000;}
static bool pins_valid(void)
{
    int pins[]={CONFIG_FERROFLUID_TTS_SPI_SCLK_GPIO,CONFIG_FERROFLUID_TTS_SPI_MOSI_GPIO,
        CONFIG_FERROFLUID_TTS_SPI_MISO_GPIO,CONFIG_FERROFLUID_TTS_SPI_CS_GPIO,CONFIG_FERROFLUID_TTS_SPI_READY_GPIO};
    for(unsigned i=0;i<5;++i) {
        int p=pins[i];
        if(!GPIO_IS_VALID_OUTPUT_GPIO(p)||p==0||p==19||p==20||p==48||(p>=26&&p<=37)||
           p==4||p==5||p==7||p==18||p==CONFIG_FERROFLUID_STATUS_LED_GPIO||
           p==CONFIG_FERROFLUID_UART_LINK_TX_GPIO||p==CONFIG_FERROFLUID_UART_LINK_RX_GPIO||
           p==CONFIG_FERROFLUID_VOICE_MIC_BCLK_GPIO||p==CONFIG_FERROFLUID_VOICE_MIC_WS_GPIO||
           p==CONFIG_FERROFLUID_VOICE_MIC_DATA_GPIO) return false;
        for(unsigned j=0;j<i;++j) if(pins[j]==p) return false;
    }
    return true;
}
esp_err_t tts_spi_init(void)
{
    if(s_device)return ESP_ERR_INVALID_STATE;
    if(!pins_valid())return ESP_ERR_INVALID_ARG;
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"spi_tx",TTS_WIRE_SIZE,"internal_dma_buffer");
    s_tx=heap_caps_malloc(TTS_WIRE_SIZE,MALLOC_CAP_DMA|MALLOC_CAP_INTERNAL);
    runtime_memory_diag_end(MEMORY_DIAG_TTS,s_tx?ESP_OK:ESP_ERR_NO_MEM);
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"spi_rx",TTS_WIRE_SIZE,"internal_dma_buffer");
    s_rx=heap_caps_malloc(TTS_WIRE_SIZE,MALLOC_CAP_DMA|MALLOC_CAP_INTERNAL);
    runtime_memory_diag_end(MEMORY_DIAG_TTS,s_rx?ESP_OK:ESP_ERR_NO_MEM);
    if(!s_tx||!s_rx) {free(s_tx);free(s_rx);s_tx=s_rx=NULL;return ESP_ERR_NO_MEM;}
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"spi_semaphore",0,"sdk_owned");
    s_ready_fell=xSemaphoreCreateBinary();
    runtime_memory_diag_end(MEMORY_DIAG_TTS,s_ready_fell?ESP_OK:ESP_ERR_NO_MEM);
    if(!s_ready_fell) {free(s_tx);free(s_rx);s_tx=s_rx=NULL;return ESP_ERR_NO_MEM;}
    gpio_config_t ready={.pin_bit_mask=1ULL<<((unsigned)CONFIG_FERROFLUID_TTS_SPI_READY_GPIO&63u),.mode=GPIO_MODE_INPUT,.pull_down_en=GPIO_PULLDOWN_ENABLE,.intr_type=GPIO_INTR_NEGEDGE};
    esp_err_t err=gpio_config(&ready);if(err!=ESP_OK)goto failed;
    err=gpio_install_isr_service(0);if(err!=ESP_OK && err!=ESP_ERR_INVALID_STATE)goto failed;
    err=gpio_isr_handler_add(CONFIG_FERROFLUID_TTS_SPI_READY_GPIO,ready_isr,NULL);if(err!=ESP_OK)goto failed;
    s_isr_attached=true;
    spi_bus_config_t bus={.mosi_io_num=CONFIG_FERROFLUID_TTS_SPI_MOSI_GPIO,.miso_io_num=CONFIG_FERROFLUID_TTS_SPI_MISO_GPIO,
        .sclk_io_num=CONFIG_FERROFLUID_TTS_SPI_SCLK_GPIO,.quadwp_io_num=-1,.quadhd_io_num=-1,.max_transfer_sz=TTS_WIRE_SIZE};
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"spi_bus",0,"sdk_owned");
    err=spi_bus_initialize(SPI2_HOST,&bus,SPI_DMA_CH_AUTO);
    runtime_memory_diag_end(MEMORY_DIAG_TTS,err);
    if(err!=ESP_OK)goto failed;
    s_bus_started=true;
    /* mode 0（CPOL0/CPHA0）：ESP32 经典 SPI slave 在 CPHA=1 下有数据右移1位的已知问题，两板统一用 mode 0。
     * 1MHz：WROOM 的 MISO(GPIO23) 走 GPIO matrix 有额外输出延迟，2MHz 下 master 采样到未稳定数据会偏移1位，降速给足建立时间。 */
    spi_device_interface_config_t device={.clock_speed_hz=1000000,.mode=0,.spics_io_num=CONFIG_FERROFLUID_TTS_SPI_CS_GPIO,.queue_size=1};
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"spi_device",0,"sdk_owned");
    err=spi_bus_add_device(SPI2_HOST,&device,&s_device);
    runtime_memory_diag_end(MEMORY_DIAG_TTS,err);
    if(err!=ESP_OK)goto failed;
    return ESP_OK;
failed:
    tts_spi_deinit();return err;
}
void tts_spi_deinit(void)
{
    /* Called only before worker creation, never during an active transaction.
     * The global GPIO ISR service may be shared; retain it across retries. */
    if(s_device){(void)spi_bus_remove_device(s_device);s_device=NULL;}
    if(s_bus_started){(void)spi_bus_free(SPI2_HOST);s_bus_started=false;}
    if(s_isr_attached){(void)gpio_isr_handler_remove(CONFIG_FERROFLUID_TTS_SPI_READY_GPIO);s_isr_attached=false;}
    if(s_ready_fell){vSemaphoreDelete(s_ready_fell);s_ready_fell=NULL;}
    free(s_tx);free(s_rx);s_tx=s_rx=NULL;
}
static esp_err_t exchange(const tts_packet_t *request, tts_packet_t *reply)
{
    if(!s_device)return ESP_ERR_INVALID_STATE;
    int64_t until=now_ms()+500;
    while(!gpio_get_level(CONFIG_FERROFLUID_TTS_SPI_READY_GPIO)) {
        if(now_ms()>=until)return ESP_ERR_TIMEOUT;
        vTaskDelay(pdMS_TO_TICKS(1));
    }
    (void)xSemaphoreTake(s_ready_fell,0);
    tts_pack(s_tx,request);spi_transaction_t transaction={.length=TTS_WIRE_SIZE*8,.tx_buffer=s_tx,.rx_buffer=s_rx};
    esp_err_t err=spi_device_transmit(s_device,&transaction);if(err!=ESP_OK)return err;
    /* 下降沿由 ISR 锁存，短脉冲或任务抢占也不会误用上一事务的 READY。 */
    if(!xSemaphoreTake(s_ready_fell,pdMS_TO_TICKS(200)))return ESP_ERR_TIMEOUT;
    bool ok=tts_unpack(reply,s_rx)&&reply->type==TTS_REPLY&&(reply->length==4 || (reply->length==8 && (tts_u32(reply->payload+4)==TTS_STREAM_CAPABILITY || tts_u32(reply->payload+4)==TTS_ANSWER_CAPABILITY)))&&reply->state<=TTS_FAILED&&
        reply->error<=TTS_E_CHECKSUM&&reply->offset<=reply->total&&reply->total<=(request->total>TTS_PCM_MAX?TTS_ANSWER_PCM_MAX:TTS_PCM_MAX)&&
        tts_u32(reply->payload)<=TTS_RING_SIZE;
    if(!ok) {
        /* 临时诊断：打印读回前16字节与CRC，定位MISO(全00/FF)或信号完整性(有TS头但CRC错)。 */
        ESP_LOGW("tts_spi","解析失败 rx[0..15]=%02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x 帧CRC存=%08lx 算=%08lx",
            s_rx[0],s_rx[1],s_rx[2],s_rx[3],s_rx[4],s_rx[5],s_rx[6],s_rx[7],
            s_rx[8],s_rx[9],s_rx[10],s_rx[11],s_rx[12],s_rx[13],s_rx[14],s_rx[15],
            (unsigned long)tts_u32(s_rx+540),(unsigned long)tts_crc(s_rx,540));
    }
    return ok?ESP_OK:ESP_ERR_INVALID_RESPONSE;
}
static esp_err_t request_ack(const tts_packet_t *request, tts_packet_t *reply)
{
    tts_packet_t poll={.type=TTS_POLL,.session=request->session,.total=request->total,.offset=request->session?0:request->offset};
    for(unsigned attempt=0;attempt<3;++attempt) {
        esp_err_t err=exchange(request,reply);
        if(err!=ESP_OK && err!=ESP_ERR_INVALID_RESPONSE)return err;
        err=exchange(&poll,reply);
        if(err==ESP_OK && reply->error!=TTS_E_FRAME)return ESP_OK;
        if(err!=ESP_OK && err!=ESP_ERR_INVALID_RESPONSE)return err;
    }
    return ESP_ERR_INVALID_RESPONSE;
}
esp_err_t tts_spi_probe(void)
{
    tts_packet_t poll={.type=TTS_POLL},reply;
    esp_err_t err=request_ack(&poll,&reply);
    if(err!=ESP_OK)return err;
    bool terminal_error=reply.state==TTS_FAILED&&(reply.error==TTS_E_CANCEL||reply.error==TTS_E_TIMEOUT||reply.error==TTS_E_CHECKSUM);
    return (reply.error&&!terminal_error)||reply.state==TTS_BUFFERING||reply.state==TTS_PLAYING?ESP_ERR_INVALID_STATE:ESP_OK;
}
esp_err_t tts_spi_play(uint32_t session, const uint8_t *pcm, size_t bytes, bool (*cancelled)(void), bool *quiescent)
{
    if(!quiescent)return ESP_ERR_INVALID_ARG;
    *quiescent=false;
    if(!session||!pcm||!bytes||bytes>TTS_PCM_MAX||bytes%2)return ESP_ERR_INVALID_ARG;
    tts_packet_t request={.type=TTS_BEGIN,.session=session,.total=(uint32_t)bytes,.length=4},reply={0};
    const char *stage="begin";bool peer_valid=false;
    tts_put32(request.payload,tts_crc(pcm,bytes));
    esp_err_t err=request_ack(&request,&reply);
    peer_valid=err==ESP_OK;
    if(err!=ESP_OK)goto abort;
    if(reply.error||reply.session!=session||reply.state==TTS_FAILED) {err=ESP_FAIL;goto abort;}
    int64_t deadline=now_ms()+30000;
    stage="data";request.type=TTS_DATA;request.offset=0;
    while(request.offset<bytes) {
        if(cancelled && cancelled()) {err=ESP_ERR_INVALID_STATE;goto abort;}
        if(now_ms()>deadline) {err=ESP_ERR_TIMEOUT;goto abort;}
        request.length=(uint16_t)(bytes-request.offset<TTS_PAYLOAD_MAX?bytes-request.offset:TTS_PAYLOAD_MAX);
        memcpy(request.payload,pcm+request.offset,request.length);
        err=request_ack(&request,&reply);
        peer_valid=err==ESP_OK;
        if(err!=ESP_OK)goto abort;
        if(reply.error==TTS_E_CAPACITY) {vTaskDelay(pdMS_TO_TICKS(10));continue;}
        if(reply.error||reply.session!=session||reply.state==TTS_FAILED||reply.offset!=request.offset+request.length) {err=ESP_FAIL;goto abort;}
        request.offset+=request.length;
    }
    stage="end";request.type=TTS_END;request.length=0;
    err=request_ack(&request,&reply);peer_valid=err==ESP_OK;
    if(err!=ESP_OK||reply.error) {if(err==ESP_OK)err=ESP_FAIL;goto abort;}
    stage="completion";request.type=TTS_POLL;
    do {
        if(cancelled&&cancelled()) {err=ESP_ERR_INVALID_STATE;goto abort;}
        if(now_ms()>deadline) {err=ESP_ERR_TIMEOUT;goto abort;}
        err=exchange(&request,&reply);peer_valid=err==ESP_OK;if(err!=ESP_OK)goto abort;
        if(reply.session!=session||reply.error||reply.state==TTS_FAILED) {err=ESP_FAIL;goto abort;}
        if(reply.state==TTS_DONE) {*quiescent=true;return ESP_OK;}
    }while(true);
abort:
    /* Record the failing reply before cancel/poll replaces it. No text, PCM,
     * credentials or extra SPI transactions are included in this diagnostic. */
    ESP_LOGW("tts_spi","首个失败 stage=%s session=%lu sent=%lu total=%u err=%d peer_valid=%u peer_session=%lu peer_state=%u peer_error=%u peer_offset=%lu",
        stage,(unsigned long)session,(unsigned long)request.offset,(unsigned)bytes,(int)err,peer_valid,
        (unsigned long)reply.session,(unsigned)reply.state,(unsigned)reply.error,(unsigned long)reply.offset);
    /* 取消必须等对端完成 DMA 尾音；失败时仍由 S3 保留 32 秒识别/线圈保护。 */
    request.type=TTS_CANCEL;request.length=0;
    esp_err_t cancel_err=request_ack(&request,&reply);
    int64_t cancel_deadline=now_ms()+1500;
    request.type=TTS_POLL;
    while(cancel_err==ESP_OK&&reply.session==session&&reply.state!=TTS_FAILED&&reply.state!=TTS_DONE&&now_ms()<cancel_deadline)
        cancel_err=exchange(&request,&reply);
    *quiescent=cancel_err==ESP_OK&&reply.session==session&&(reply.state==TTS_FAILED||reply.state==TTS_DONE);
    if(err==ESP_ERR_INVALID_STATE && !*quiescent)
        err=ESP_FAIL;
    return err;
}

/* Included after the existing SPI implementation; uses its single bus owner,
 * request/ack, bounded wire recovery, cancel and peer completion semantics. */
esp_err_t tts_spi_play_incremental(uint32_t session, tts_pcm_source_t source,
                                 void *context, bool (*cancelled)(void), bool *quiescent)
{
    if(!session || !source || !quiescent)return ESP_ERR_INVALID_ARG;
    int64_t started_ms=now_ms();
    *quiescent=false;
    tts_packet_t request={.type=TTS_POLL,.offset=TTS_STREAM_CAPABILITY},reply={0};
    esp_err_t err=request_ack(&request,&reply);
    if(err!=ESP_OK)return err;
    if(reply.length!=8 || tts_u32(reply.payload+4)!=TTS_STREAM_CAPABILITY)
        return ESP_ERR_NOT_SUPPORTED;
    if(reply.state==TTS_BUFFERING || reply.state==TTS_PLAYING ||
       (reply.error && reply.state!=TTS_FAILED))return ESP_ERR_INVALID_STATE;
    /* Cloud setup may exceed the receiver's 2s no-data timeout. Do not claim
     * its output until an initial playback window (or a complete short clip) exists. */
    int64_t first_deadline=now_ms()+20000;
    for(;;) {
        if(cancelled && cancelled()) {*quiescent=true;return ESP_ERR_INVALID_STATE;}
        tts_pcm_view_t first=source(context);
        if(first.failed) {*quiescent=true;return ESP_FAIL;}
        if(first.bytes>=4096 || first.done)break;
        if(now_ms()>=first_deadline) {*quiescent=true;return ESP_ERR_TIMEOUT;}
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    request=(tts_packet_t){.type=TTS_STREAM_BEGIN,.session=session,.total=TTS_PCM_MAX};
    err=request_ack(&request,&reply);
    ESP_LOGI("tts_stream","session=%lu stage=begin_ack elapsed_ms=%lld result=%d",
        (unsigned long)session,(long long)(now_ms()-started_ms),(int)err);
    int64_t deadline=now_ms()+30000;
    uint32_t offset=0,crc=UINT32_MAX;
    if(err!=ESP_OK || reply.error || reply.session!=session) {
        if(err==ESP_OK)err=ESP_FAIL;
        goto abort_incremental;
    }
    for(;;) {
        if(cancelled && cancelled()) {err=ESP_ERR_INVALID_STATE;goto abort_incremental;}
        if(now_ms()>=deadline) {err=ESP_ERR_TIMEOUT;goto abort_incremental;}
        tts_pcm_view_t view=source(context);
        if(view.failed || view.bytes<offset || view.bytes>TTS_PCM_MAX ||
           (view.bytes && !view.pcm) || (view.done && (!view.bytes || view.bytes%2))) {
            err=ESP_FAIL;goto abort_incremental;
        }
        size_t available=(view.bytes-offset)&~(size_t)1;
        if(available) {
            request.type=TTS_DATA;request.offset=offset;
            request.length=(uint16_t)(available<TTS_PAYLOAD_MAX?available:TTS_PAYLOAD_MAX);
            memcpy(request.payload,view.pcm+offset,request.length);
            err=request_ack(&request,&reply);
            if(err!=ESP_OK)goto abort_incremental;
            if(reply.error==TTS_E_CAPACITY) {vTaskDelay(pdMS_TO_TICKS(10));continue;}
            if(reply.error || reply.session!=session || reply.state==TTS_FAILED ||
               reply.offset!=offset+request.length) {err=ESP_FAIL;goto abort_incremental;}
            if(!offset)ESP_LOGI("tts_stream","session=%lu stage=first_spi_ack elapsed_ms=%lld produced=%u sent=%u",
                (unsigned long)session,(long long)(now_ms()-started_ms),(unsigned)view.bytes,request.length);
            crc=tts_crc_update(crc,request.payload,request.length);offset+=request.length;
        } else if(view.done)break;
        else vTaskDelay(pdMS_TO_TICKS(5));
    }
    request.type=TTS_STREAM_END;request.offset=offset;request.length=4;
    tts_put32(request.payload,~crc);
    err=request_ack(&request,&reply);
    ESP_LOGI("tts_stream","session=%lu stage=end_ack elapsed_ms=%lld bytes=%lu result=%d",
        (unsigned long)session,(long long)(now_ms()-started_ms),(unsigned long)offset,(int)err);
    if(err!=ESP_OK || reply.error || reply.session!=session) {
        if(err==ESP_OK)err=ESP_FAIL;
        goto abort_incremental;
    }
    request.type=TTS_POLL;request.length=0;
    for(;;) {
        if(cancelled && cancelled()) {err=ESP_ERR_INVALID_STATE;goto abort_incremental;}
        if(now_ms()>=deadline) {err=ESP_ERR_TIMEOUT;goto abort_incremental;}
        err=exchange(&request,&reply);
        if(err!=ESP_OK)goto abort_incremental;
        if(reply.error || reply.session!=session || reply.state==TTS_FAILED) {
            err=ESP_FAIL;goto abort_incremental;
        }
        if(reply.state==TTS_DONE) {
            *quiescent=true;
            ESP_LOGI("tts_stream","session=%lu stage=peer_done elapsed_ms=%lld bytes=%lu",
                (unsigned long)session,(long long)(now_ms()-started_ms),(unsigned long)offset);
            return ESP_OK;
        }
    }
abort_incremental:
    request.type=TTS_CANCEL;request.length=0;
    esp_err_t stopped=request_ack(&request,&reply);
    int64_t stop_deadline=now_ms()+1500;
    request.type=TTS_POLL;
    while(stopped==ESP_OK && reply.session==session &&
          reply.state!=TTS_FAILED && reply.state!=TTS_DONE && now_ms()<stop_deadline)
        stopped=exchange(&request,&reply);
    *quiescent=stopped==ESP_OK && reply.session==session &&
        (reply.state==TTS_FAILED || reply.state==TTS_DONE);
    if(err==ESP_ERR_INVALID_STATE && !*quiescent)err=ESP_FAIL;
    ESP_LOGI("tts_stream","session=%lu stage=abort elapsed_ms=%lld sent=%lu result=%d quiescent=%u",
        (unsigned long)session,(long long)(now_ms()-started_ms),(unsigned long)offset,(int)err,*quiescent);
    return err;
}

esp_err_t tts_spi_play_answer(uint32_t session,unsigned count,int64_t deadline,
    tts_answer_source_t source,tts_answer_release_t release,void *context,
    bool (*cancel)(void),bool *quiescent,uint32_t *bytes)
{
    *quiescent=false;*bytes=0;
    tts_packet_t p={.type=TTS_POLL,.offset=TTS_ANSWER_CAPABILITY},reply={0};
    esp_err_t err=request_ack(&p,&reply);
    if(err!=ESP_OK)return err;
    if(reply.length!=8 || tts_u32(reply.payload+4)!=TTS_ANSWER_CAPABILITY)return ESP_ERR_NOT_SUPPORTED;
    if(reply.state==TTS_BUFFERING || reply.state==TTS_PLAYING)return ESP_ERR_INVALID_STATE;
    int64_t first_end=now_ms()+20000;
    while(now_ms()<first_end && now_ms()<deadline) {
        tts_pcm_view_t view=source(context,0);
        if(cancel()) {*quiescent=true;return ESP_ERR_INVALID_STATE;}
        if(view.failed) {*quiescent=true;return ESP_FAIL;}
        if(view.bytes>=4096 || view.done)break;
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    if(now_ms()>=first_end || now_ms()>=deadline) {*quiescent=true;return ESP_ERR_TIMEOUT;}
    p=(tts_packet_t){.type=TTS_ANSWER_BEGIN,.session=session,.total=count*TTS_PCM_MAX,.length=4};
    tts_put32(p.payload,(uint32_t)(deadline-now_ms()));
    err=request_ack(&p,&reply);
    uint32_t crc=UINT32_MAX;
    if(err!=ESP_OK || reply.error || reply.session!=session) {if(err==ESP_OK)err=ESP_FAIL;goto abort;}
    ESP_LOGI("tts_answer","session=%lu stage=begin count=%u",(unsigned long)session,count);
    for(unsigned index=0;index<count;++index) {
        uint32_t offset=0,segment_crc=UINT32_MAX;
        int64_t segment_end=now_ms()+30000;
        for(;;) {
            if(cancel()) {err=ESP_ERR_INVALID_STATE;goto abort;}
            if(now_ms()>=deadline || now_ms()>=segment_end) {err=ESP_ERR_TIMEOUT;goto abort;}
            tts_pcm_view_t view=source(context,index);
            if(view.failed || view.bytes<offset || view.bytes>TTS_PCM_MAX ||
               (view.bytes && !view.pcm) || (view.done && (!view.bytes || view.bytes%2))) {err=ESP_FAIL;goto abort;}
            size_t available=(view.bytes-offset)&~(size_t)1;
            if(!available) {
                if(view.done)break;
                vTaskDelay(pdMS_TO_TICKS(5));continue;
            }
            p.type=TTS_DATA;p.offset=*bytes;
            p.length=(uint16_t)(available<TTS_PAYLOAD_MAX?available:TTS_PAYLOAD_MAX);
            memcpy(p.payload,view.pcm+offset,p.length);
            err=request_ack(&p,&reply);
            if(err!=ESP_OK)goto abort;
            if(reply.error==TTS_E_CAPACITY) {vTaskDelay(pdMS_TO_TICKS(5));continue;}
            if(reply.error || reply.session!=session || reply.offset!=*bytes+p.length || reply.state==TTS_FAILED) {err=ESP_FAIL;goto abort;}
            crc=tts_crc_update(crc,p.payload,p.length);
            segment_crc=tts_crc_update(segment_crc,p.payload,p.length);
            offset+=p.length;*bytes+=p.length;
        }
        p.type=TTS_ANSWER_BOUNDARY;p.offset=*bytes;p.length=8;
        tts_put32(p.payload,index);tts_put32(p.payload+4,~segment_crc);
        err=request_ack(&p,&reply);
        if(err!=ESP_OK || reply.error || reply.session!=session) {if(err==ESP_OK)err=ESP_FAIL;goto abort;}
        ESP_LOGI("tts_answer","session=%lu stage=segment_queued index=%u bytes=%lu",
            (unsigned long)session,index,(unsigned long)offset);
        release(context,index);
    }
    p.type=TTS_STREAM_END;p.offset=*bytes;p.length=4;tts_put32(p.payload,~crc);
    err=request_ack(&p,&reply);
    if(err!=ESP_OK || reply.error || reply.session!=session) {if(err==ESP_OK)err=ESP_FAIL;goto abort;}
    p.type=TTS_POLL;p.length=0;
    while(now_ms()<deadline) {
        if(cancel()) {err=ESP_ERR_INVALID_STATE;goto abort;}
        err=exchange(&p,&reply);
        if(err!=ESP_OK)goto abort;
        if(reply.error || reply.session!=session || reply.state==TTS_FAILED) {err=ESP_FAIL;goto abort;}
        if(reply.state==TTS_DONE) {
            *quiescent=true;
            ESP_LOGI("tts_answer","session=%lu stage=drained bytes=%lu",(unsigned long)session,(unsigned long)*bytes);
            return ESP_OK;
        }
    }
    err=ESP_ERR_TIMEOUT;
abort:
    p.type=TTS_CANCEL;p.length=0;
    esp_err_t stopped=request_ack(&p,&reply);
    int64_t stop_end=now_ms()+1500;p.type=TTS_POLL;
    while(stopped==ESP_OK && reply.session==session && reply.state!=TTS_FAILED &&
          reply.state!=TTS_DONE && now_ms()<stop_end)stopped=exchange(&p,&reply);
    *quiescent=stopped==ESP_OK && reply.session==session && (reply.state==TTS_DONE || reply.state==TTS_FAILED);
    ESP_LOGI("tts_answer","session=%lu stage=abort result=%d quiescent=%u",(unsigned long)session,err,*quiescent);
    return err;
}
