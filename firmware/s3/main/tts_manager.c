#include "network_user_settings.h"
#include "tts_manager.h"
#include "tts_codec.h"
#include "tts_frag.h"
#include "tts_spi.h"
#include "tts_wire.h"
#include "local_source.h"
#include "runtime_memory_diag.h"
#if CONFIG_FERROFLUID_AUDIO_LAB_OUTPUT
#include "ff_lab_s3_output.h"
#define TTS_OUTPUT_PLAY ff_lab_s3_output_play
#else
#define TTS_OUTPUT_PLAY tts_spi_play
#endif
#ifdef TTS_MANAGER_HOST_TEST
#include "../tests/tts_manager_host.h"
#else
#include "ferrofluid_control.h"
#include "esp_websocket_client.h"
#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "network_clock.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "mbedtls/md.h"
#endif
#include <string.h>
#include <stdio.h>
#include <time.h>
#include <stdlib.h>
#include <math.h>

enum { EV_CONNECTED=1, EV_DONE=2, EV_FAIL=4, EV_CANCEL=8 };
typedef struct {
    uint8_t *pcm; char *json; size_t used; int64_t request_ms; char sid[128];
    tts_frag_t fragments; int cloud_code; bool done, streamed, prefetch, tls_diag_active, tls_diag_connected, tls_diag_failed;
} cloud_job_t;
typedef struct { char text[TTS_TEXT_MAX+1]; uint32_t session; bool selftest, incremental_selftest, continuous; } speak_job_t;
/* 本地自测音：2 秒 16kHz 单声道 440Hz 正弦，16bit 小端，远超 WROOM 环形缓冲以触发背压。 */
#define TTS_SELFTEST_BYTES 64000u
static void selftest_fill(uint8_t *pcm, size_t bytes)
{
    static const double pi=3.14159265358979323846;
    size_t samples=bytes/2;
    for(size_t i=0;i<samples;++i) {
        int16_t v=(int16_t)(8000.0*sin(2.0*pi*440.0*(double)i/16000.0));
        tts_put16(pcm+i*2,(uint16_t)v);
    }
}
static QueueHandle_t s_queue;
static EventGroupHandle_t s_events;
static portMUX_TYPE s_lock=portMUX_INITIALIZER_UNLOCKED;
static bool s_busy, s_checking;
static bool s_initializing,s_initialized;
static int64_t s_guard_until;
static const char *s_state="未初始化";
static uint32_t s_session; static esp_err_t s_result; static size_t s_bytes;
static bool s_complete, s_cancelled;
bool tts_manager_completion(uint32_t session, tts_completion_t *out)
{
    if(!session || !out)return false;
    portENTER_CRITICAL(&s_lock);
    bool match=session==s_session;
    if(match)*out=(tts_completion_t){.session=session,.busy=s_busy,.complete=s_complete,
        .cancelled=s_cancelled,.guarded=esp_timer_get_time()<s_guard_until,.result=s_result,.pcm_bytes=(uint32_t)s_bytes};
    portEXIT_CRITICAL(&s_lock);
    return match;
}
static void state(const char *name, esp_err_t result, size_t bytes)
{
    portENTER_CRITICAL(&s_lock); s_state=name; s_result=result; s_bytes=bytes; portEXIT_CRITICAL(&s_lock);
    ESP_LOGI("tts", "状态=%s session=%lu bytes=%u result=%s",name,(unsigned long)s_session,(unsigned)bytes,esp_err_to_name(result));
}
bool tts_manager_playback_guard(void)
{
    portENTER_CRITICAL(&s_lock); int64_t until=s_guard_until; portEXIT_CRITICAL(&s_lock);
    return esp_timer_get_time()<until;
}
bool tts_manager_busy(void)
{
    portENTER_CRITICAL(&s_lock);bool busy=s_busy||s_checking||esp_timer_get_time()<s_guard_until;portEXIT_CRITICAL(&s_lock);
    return busy;
}
static void playback_guard(int64_t until)
{
    portENTER_CRITICAL(&s_lock); s_guard_until=until; portEXIT_CRITICAL(&s_lock);
    ferrofluid_control_prompt_guard(until);
}
static bool cancelled(void) { return (xEventGroupGetBits(s_events)&EV_CANCEL)!=0; }
static bool clock_valid(void)
{
    return network_clock_is_valid();
}
static bool network_ready(void)
{
    esp_netif_t *net=esp_netif_get_handle_from_ifkey("WIFI_STA_DEF"); esp_netif_ip_info_t info;
    return net && esp_netif_is_netif_up(net) && esp_netif_get_ip_info(net,&info)==ESP_OK && info.ip.addr;
}
static bool credentials_ready(void)
{
    return *(nus_get()?nus_get()->tts_app_id:CONFIG_FERROFLUID_TTS_APP_ID) && *(nus_get()?nus_get()->tts_api_key:CONFIG_FERROFLUID_TTS_API_KEY) &&
           *(nus_get()?nus_get()->tts_api_secret:CONFIG_FERROFLUID_TTS_API_SECRET) && *(nus_get()?nus_get()->tts_voice:CONFIG_FERROFLUID_TTS_VOICE);
}
/* 只列配置项是否填写，不输出内容；该检查不连接云端。 */
esp_err_t tts_manager_check(void)
{
    bool network=network_ready(), clock=clock_valid(), configured=credentials_ready();
    portENTER_CRITICAL(&s_lock);
    bool initialized=s_initialized;
    bool unavailable=s_busy || s_checking || esp_timer_get_time()<s_guard_until;
    bool probe=initialized && !unavailable;
    if(probe)s_checking=true;
    portEXIT_CRITICAL(&s_lock);
    printf("TTS 检查：初始化=%u APPID=%u APIKey=%u APISecret=%u 发音人=%u STA有IP=%u clock_valid=%u 忙或保护=%u\n",
           initialized,!!*(nus_get()?nus_get()->tts_app_id:CONFIG_FERROFLUID_TTS_APP_ID),!!*(nus_get()?nus_get()->tts_api_key:CONFIG_FERROFLUID_TTS_API_KEY),
           !!*(nus_get()?nus_get()->tts_api_secret:CONFIG_FERROFLUID_TTS_API_SECRET),!!*(nus_get()?nus_get()->tts_voice:CONFIG_FERROFLUID_TTS_VOICE),network,clock,unavailable);
    network_clock_print_status();
    esp_err_t spi=probe?tts_spi_probe():ESP_ERR_INVALID_STATE;
    if(probe) {
        portENTER_CRITICAL(&s_lock);s_checking=false;portEXIT_CRITICAL(&s_lock);
        printf("TTS 检查：SPI=%s（仅查询对端，不播放、不连接云端）\n",esp_err_to_name(spi));
    } else printf("TTS 检查：SPI跳过（模块未初始化、任务执行或尾音保护中）\n");
    if(!initialized || unavailable || !configured || !network || !clock)return ESP_ERR_INVALID_STATE;
    return spi;
}
static bool signed_url(char *url, size_t cap)
{
    time_t now=time(NULL); struct tm utc; if(!gmtime_r(&now,&utc)) return false;
    static const char *days[]={"Sun","Mon","Tue","Wed","Thu","Fri","Sat"};
    static const char *months[]={"Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"};
    char date[64],canonical[256],signature[45]; uint8_t digest[32];
    snprintf(date,sizeof(date),"%s, %02d %s %04d %02d:%02d:%02d GMT",days[utc.tm_wday],utc.tm_mday,months[utc.tm_mon],utc.tm_year+1900,utc.tm_hour,utc.tm_min,utc.tm_sec);
    int n=snprintf(canonical,sizeof(canonical),"host: tts-api.xfyun.cn\ndate: %s\nGET /v2/tts HTTP/1.1",date);
    const mbedtls_md_info_t *md=mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
    if(!md||mbedtls_md_hmac(md,(const unsigned char *)(nus_get()?nus_get()->tts_api_secret:CONFIG_FERROFLUID_TTS_API_SECRET),
            strlen((nus_get()?nus_get()->tts_api_secret:CONFIG_FERROFLUID_TTS_API_SECRET)),(const unsigned char *)canonical,n,digest)) return false;
    if(!tts_base64_encode(digest,sizeof(digest),signature,sizeof(signature)))return false;
    return tts_auth_url((nus_get()?nus_get()->tts_api_key:CONFIG_FERROFLUID_TTS_API_KEY),date,signature,url,cap);
}
static esp_websocket_error_codes_t safe_websocket_error(const esp_websocket_event_data_t *data)
{
    /* The SDK leaves TLS/socket fields unset unless error_type is TCP_TRANSPORT.
     * In particular its initial ERROR event precedes that type being assigned. */
    esp_websocket_error_codes_t safe={0};
    safe.error_type=data->error_handle.error_type;
    safe.esp_ws_handshake_status_code=data->error_handle.esp_ws_handshake_status_code;
    if(safe.error_type==WEBSOCKET_ERROR_TYPE_TCP_TRANSPORT) {
        safe.esp_tls_last_esp_err=data->error_handle.esp_tls_last_esp_err;
        safe.esp_tls_stack_err=data->error_handle.esp_tls_stack_err;
        safe.esp_tls_cert_verify_flags=data->error_handle.esp_tls_cert_verify_flags;
        safe.esp_transport_sock_errno=data->error_handle.esp_transport_sock_errno;
    }
    return safe;
}
static void websocket_event(void *arg, esp_event_base_t base, int32_t id, void *event)
{
    (void)base; cloud_job_t *job=arg;
    /* SDK dispatch runs inline on its WebSocket task. Keep that task as the
     * owner through receive/error/close until FINISH, before STOPPED_BIT.
     * The TTS worker's response_wait cannot observe this task's AES failures. */
    if(id==WEBSOCKET_EVENT_BEFORE_CONNECT) {
        if(!job->tls_diag_active) {
            runtime_memory_diag_begin(MEMORY_DIAG_TTS_TLS,"connect",0,"sdk_tls_worker_owned");
            job->tls_diag_active=true;
        }
        return;
    }
    if(job->tls_diag_active) {
        if(id==WEBSOCKET_EVENT_CONNECTED && !job->tls_diag_connected) {
            runtime_memory_diag_end(MEMORY_DIAG_TTS_TLS,ESP_OK);
            runtime_memory_diag_begin(MEMORY_DIAG_TTS_TLS,"receive_until_finish",0,"sdk_tls_worker_owned");
            job->tls_diag_connected=true;
        }
        if(id==WEBSOCKET_EVENT_ERROR || id==WEBSOCKET_EVENT_DISCONNECTED)job->tls_diag_failed=true;
        if(id==WEBSOCKET_EVENT_FINISH) {
            EventBits_t final_bits=xEventGroupGetBits(s_events);
            esp_err_t diag_result=job->tls_diag_failed?ESP_FAIL:
                final_bits&EV_CANCEL?ESP_ERR_INVALID_STATE:final_bits&EV_FAIL?ESP_FAIL:
                final_bits&EV_DONE?ESP_OK:ESP_FAIL;
            runtime_memory_diag_end(MEMORY_DIAG_TTS_TLS,diag_result);
            job->tls_diag_active=false;
        }
    }
    if((id==WEBSOCKET_EVENT_ERROR||id==WEBSOCKET_EVENT_DISCONNECTED) && event) {
        const esp_websocket_event_data_t *d=event;
        esp_websocket_error_codes_t e=safe_websocket_error(d);
        ESP_LOGW("tts","云连接事件=%ld 类型=%d HTTP=%d TLS=%d TLS_stack=%d 证书标志=%d socket_errno=%d（不自动重试）",
            (long)id,(int)e.error_type,e.esp_ws_handshake_status_code,
            (int)e.esp_tls_last_esp_err,e.esp_tls_stack_err,e.esp_tls_cert_verify_flags,e.esp_transport_sock_errno);
    }
    EventBits_t bits=xEventGroupGetBits(s_events);
    if(bits&(EV_DONE|EV_FAIL|EV_CANCEL)) return;
    if(id==WEBSOCKET_EVENT_CONNECTED) {xEventGroupSetBits(s_events,EV_CONNECTED);return;}
    if(id==WEBSOCKET_EVENT_ERROR||id==WEBSOCKET_EVENT_DISCONNECTED||id==WEBSOCKET_EVENT_CLOSED) {
        xEventGroupSetBits(s_events,EV_FAIL);return;
    }
    if(id!=WEBSOCKET_EVENT_DATA) return;
    const esp_websocket_event_data_t *d=event;
    if(d->data_len<0||d->payload_len<0||d->payload_offset<0) {xEventGroupSetBits(s_events,EV_FAIL);return;}
    int ready=tts_frag_add(&job->fragments,job->json,TTS_JSON_MAX+1,d->op_code,d->fin,
                         d->payload_len,d->payload_offset,d->data_ptr,d->data_len);
    if(ready<0) {
        ESP_LOGW("tts_rx_diag","stage=fragment opcode=%u fin=%u frame=%d offset=%d chunk=%d buffered=%u pcm=%u",
            (unsigned)d->op_code,(unsigned)d->fin,d->payload_len,d->payload_offset,d->data_len,
            (unsigned)job->fragments.used,(unsigned)job->used);
        xEventGroupSetBits(s_events,EV_FAIL);return;
    }
    if(ready) {
        size_t produced=job->used;bool done=job->done;
        bool ok=tts_response_json(job->json,job->fragments.used,job->sid,job->pcm,TTS_PCM_MAX,
                                 &produced,&done,&job->cloud_code);
        if(!ok) {xEventGroupSetBits(s_events,EV_FAIL);return;}
        if(!job->used && produced)ESP_LOGI("tts_stream","session=%lu stage=first_cloud_pcm elapsed_ms=%lld bytes=%u",
            (unsigned long)s_session,(long long)(esp_timer_get_time()/1000-job->request_ms),(unsigned)produced);
        if(done && !job->done)ESP_LOGI("tts_stream","session=%lu stage=cloud_done elapsed_ms=%lld bytes=%u",
            (unsigned long)s_session,(long long)(esp_timer_get_time()/1000-job->request_ms),(unsigned)produced);
        portENTER_CRITICAL(&s_lock);job->used=produced;job->done=done;portEXIT_CRITICAL(&s_lock);
    }
    if(job->done) xEventGroupSetBits(s_events,EV_DONE);
}
#if CONFIG_FERROFLUID_INCREMENTAL_TTS
static tts_pcm_view_t incremental_source(void *context)
{
    cloud_job_t *job=context;
    portENTER_CRITICAL(&s_lock);
    tts_pcm_view_t view={.pcm=job->pcm,.bytes=job->used,.done=job->done};
    portEXIT_CRITICAL(&s_lock);
    view.failed=(xEventGroupGetBits(s_events)&(EV_FAIL|EV_CANCEL))!=0;
    return view;
}
#endif
static esp_err_t synthesize(const char *text, cloud_job_t *job)
{
    esp_err_t result=ESP_FAIL; esp_websocket_client_handle_t client=NULL;
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"request",3072,"url_plus_variable_json");
    char *url=calloc(1,3072),*request=tts_request_json((nus_get()?nus_get()->tts_app_id:CONFIG_FERROFLUID_TTS_APP_ID),(nus_get()?nus_get()->tts_voice:CONFIG_FERROFLUID_TTS_VOICE),text);
    runtime_memory_diag_end(MEMORY_DIAG_TTS,url&&request?ESP_OK:ESP_ERR_NO_MEM);
    if(!url||!request) {result=ESP_ERR_NO_MEM;goto cleanup;}
    if(!signed_url(url,3072)) {result=ESP_ERR_INVALID_ARG;goto cleanup;}
    esp_websocket_client_config_t config={.uri=url,.disable_auto_reconnect=true,
        .enable_close_reconnect=false,.crt_bundle_attach=esp_crt_bundle_attach,
        .buffer_size=4096,.task_stack=6144,.network_timeout_ms=5000};
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"websocket_init",4096,"sdk_buffer_budget");
    client=esp_websocket_client_init(&config);
    runtime_memory_diag_end(MEMORY_DIAG_TTS,client?ESP_OK:ESP_ERR_NO_MEM);
    if(!client) {result=ESP_ERR_NO_MEM;goto cleanup;}
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"websocket_event",0,"sdk_owned");
    result=esp_websocket_register_events(client,WEBSOCKET_EVENT_ANY,websocket_event,job);
    runtime_memory_diag_end(MEMORY_DIAG_TTS,result);
    if(result!=ESP_OK)goto cleanup;
#if CONFIG_SPIRAM && CONFIG_FREERTOS_TASK_CREATE_ALLOW_EXT_MEM
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"websocket_start",6144,"private_sdk_psram_stack_plus_internal_tcb");
#else
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"websocket_start",6144,"internal_stack_plus_sdk_tcb");
#endif
    result=esp_websocket_client_start(client);
    runtime_memory_diag_end(MEMORY_DIAG_TTS,result);
    if(result!=ESP_OK)goto cleanup;
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"connect_wait",0,"sdk_tls_worker_owned");
    EventBits_t bits=xEventGroupWaitBits(s_events,EV_CONNECTED|EV_FAIL|EV_CANCEL,pdFALSE,pdFALSE,pdMS_TO_TICKS(10000));
    result=bits&EV_CANCEL?ESP_ERR_INVALID_STATE:(bits&EV_FAIL)?ESP_FAIL:(bits&EV_CONNECTED)?ESP_OK:ESP_ERR_TIMEOUT;
    runtime_memory_diag_end(MEMORY_DIAG_TTS,result);
    if(bits&EV_CANCEL) {result=ESP_ERR_INVALID_STATE;goto cleanup;}
    if(!(bits&EV_CONNECTED)||bits&EV_FAIL) {result=bits&EV_FAIL?ESP_FAIL:ESP_ERR_TIMEOUT;goto cleanup;}
    size_t n=strlen(request);
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"websocket_send",n,"request_bytes");
    job->request_ms=esp_timer_get_time()/1000;
    int sent=esp_websocket_client_send_text(client,request,n,pdMS_TO_TICKS(5000));
    result=sent==(int)n?ESP_OK:ESP_FAIL;
    runtime_memory_diag_end(MEMORY_DIAG_TTS,result);
    if(result!=ESP_OK)goto cleanup;
    #if CONFIG_FERROFLUID_INCREMENTAL_TTS
    if(!job->prefetch) {
    job->streamed=true;
    playback_guard(esp_timer_get_time()+32000000);
    bool quiescent=false;
    result=tts_spi_play_incremental(s_session,incremental_source,job,cancelled,&quiescent);
    if(quiescent)playback_guard(esp_timer_get_time()+600000);
    goto cleanup;
    }
#endif
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"response_wait",0,"sdk_worker_owned");
    bits=xEventGroupWaitBits(s_events,EV_DONE|EV_FAIL|EV_CANCEL,pdFALSE,pdFALSE,pdMS_TO_TICKS(20000));
    result=(bits&EV_DONE)&&!(bits&(EV_FAIL|EV_CANCEL))?ESP_OK:bits&EV_CANCEL?ESP_ERR_INVALID_STATE:bits&EV_FAIL?ESP_FAIL:ESP_ERR_TIMEOUT;
    runtime_memory_diag_end(MEMORY_DIAG_TTS,result);
cleanup:
    if(client) {
        if(result==ESP_OK) (void)esp_websocket_client_close(client,pdMS_TO_TICKS(1000));
        else (void)esp_websocket_client_stop(client);
        (void)esp_websocket_client_destroy(client);
        /* Event dispatch itself allocates: FINISH may be dropped under OOM.
         * destroy waits for STOPPED_BIT, so the SDK task can no longer write
         * this record. Only now may the waiting worker close a missing scope. */
        if(job->tls_diag_active) {
            runtime_memory_diag_snapshot("tts_tls","finish_missing_after_destroy");
            runtime_memory_diag_end(MEMORY_DIAG_TTS_TLS,result);
            job->tls_diag_active=false;
        }
    }
    free(url); cJSON_free(request); return result;
}
#if CONFIG_FERROFLUID_INCREMENTAL_TTS
static tts_pcm_view_t incremental_local_source(void *context)
{
    return tts_local_step(context,esp_timer_get_time()/1000);
}
#endif
#include "answer_manager.inc"
static void worker(void *arg)
{
    (void)arg; speak_job_t input;
    for(;;) {
        xQueueReceive(s_queue,&input,portMAX_DELAY);
        cloud_job_t job={0}; esp_err_t result;
        if(input.continuous) {result=answer_run(&job.used);goto done;}
        if(input.selftest) {
            /* 本地自测：跳过网络/时钟/云端，只验证双板 SPI 链路。 */
            state("本地自测通道",ESP_OK,0);
            runtime_memory_diag_begin(MEMORY_DIAG_TTS,"spi_probe",0,"no_cloud");
            result=tts_spi_probe();runtime_memory_diag_end(MEMORY_DIAG_TTS,result);if(result!=ESP_OK) goto done;
            job.pcm=heap_caps_malloc(TTS_PCM_MAX,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
            if(!job.pcm) {result=ESP_ERR_NO_MEM;goto done;}
            #if CONFIG_FERROFLUID_INCREMENTAL_TTS
            if(input.incremental_selftest) {
                tts_local_source_t source={.pcm=job.pcm,.started_ms=esp_timer_get_time()/1000};
                state("stream_local_test",ESP_OK,0);
                playback_guard(esp_timer_get_time()+32000000);
                bool quiescent=false;
                result=tts_spi_play_incremental(input.session,incremental_local_source,&source,cancelled,&quiescent);
                job.used=source.produced;
                if(quiescent)playback_guard(esp_timer_get_time()+600000);
                goto done;
            }
#endif
            selftest_fill(job.pcm,TTS_SELFTEST_BYTES); job.used=TTS_SELFTEST_BYTES;
            if(cancelled()) {result=ESP_ERR_INVALID_STATE;goto done;}
            playback_guard(esp_timer_get_time()+32000000);
            state("本地自测传输与播放",ESP_OK,job.used);
            bool quiescent=false;
            result=TTS_OUTPUT_PLAY(input.session,job.pcm,job.used,cancelled,&quiescent);
            if(quiescent) playback_guard(esp_timer_get_time()+600000);
            goto done;
        }
        state("检查网络与通道",ESP_OK,0);
        if(cancelled()) {result=ESP_ERR_INVALID_STATE;goto done;}
        if(!network_ready()) {
            ESP_LOGW("tts","合成未发起：STA未连接或尚未取得IP，运行 tts_check 查看就绪状态");
            result=ESP_ERR_INVALID_STATE;goto done;
        }
        if(!clock_valid()) {
            ESP_LOGW("tts","合成未发起：网络校时尚未有效，运行 tts_check 查看 clock_valid");
            result=ESP_ERR_INVALID_STATE;goto done;
        }
        runtime_memory_diag_begin(MEMORY_DIAG_TTS,"spi_probe",0,"no_cloud");
        result=tts_spi_probe();runtime_memory_diag_end(MEMORY_DIAG_TTS,result);if(result!=ESP_OK) goto done;
        runtime_memory_diag_begin(MEMORY_DIAG_TTS,"audio_buffers",TTS_PCM_MAX+TTS_JSON_MAX+1,"psram_pcm_json");
        job.pcm=heap_caps_malloc(TTS_PCM_MAX,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        job.json=heap_caps_malloc(TTS_JSON_MAX+1,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        runtime_memory_diag_end(MEMORY_DIAG_TTS,job.pcm&&job.json?ESP_OK:ESP_ERR_NO_MEM);
        if(!job.pcm||!job.json) {result=ESP_ERR_NO_MEM;goto done;}
        ESP_LOGI("tts","缓冲已分配：内部空闲=%u 最大块=%u PSRAM空闲=%u",(unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT),
            (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT),(unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
        state("云端合成",ESP_OK,0); result=synthesize(input.text,&job);
        memset(input.text,0,sizeof(input.text));
        if(result==ESP_OK && cancelled())result=ESP_ERR_INVALID_STATE;
        if(result==ESP_OK && !job.streamed) {
            /* 覆盖最长播放期限和尾音；即使 SPI 断线，对端也会在 30 秒内结束。 */
            playback_guard(esp_timer_get_time()+32000000);
            state("传输与播放",ESP_OK,job.used);
            bool quiescent=false;
            runtime_memory_diag_begin(MEMORY_DIAG_TTS,"spi_play",job.used,"pcm_payload_not_allocation");
            result=TTS_OUTPUT_PLAY(input.session,job.pcm,job.used,cancelled,&quiescent);
            runtime_memory_diag_end(MEMORY_DIAG_TTS,result);
            /* 成功/已确认取消可提前解除；链路错误则保留硬期限，避免尾音自唤醒。 */
            if(quiescent)
                playback_guard(esp_timer_get_time()+600000);
        }
done:
        if(job.cloud_code) ESP_LOGW("tts","讯飞返回错误码=%d（不输出文本、凭据或鉴权地址）",job.cloud_code);
        free(job.pcm); free(job.json); memset(input.text,0,sizeof(input.text));
        state(result==ESP_OK?"完成":cancelled()?"已取消":"失败",result,job.used);
        bool was_cancelled=cancelled();
        portENTER_CRITICAL(&s_lock); s_complete=true;s_cancelled=was_cancelled;s_busy=false; portEXIT_CRITICAL(&s_lock);
    }
}
esp_err_t tts_manager_init(void)
{
    runtime_memory_diag_init();
    portENTER_CRITICAL(&s_lock);
    bool duplicate=s_initializing||s_initialized;
    if(!duplicate)s_initializing=true;
    portEXIT_CRITICAL(&s_lock);
    if(duplicate)return ESP_ERR_INVALID_STATE;
    /* 底层调试日志可能含签名 URL/HTTP 头，联调也关闭这些日志。 */
    esp_log_level_set("websocket_client",ESP_LOG_NONE); esp_log_level_set("transport_ws",ESP_LOG_NONE);
    esp_log_level_set("HTTP_CLIENT",ESP_LOG_NONE); esp_log_level_set("tts",ESP_LOG_INFO);
    esp_err_t err=tts_spi_init(); if(err!=ESP_OK) {state("SPI 未配置或初始化失败",err,0);goto failed;}
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"init_events",0,"sdk_owned");
    s_events=xEventGroupCreate();
    runtime_memory_diag_end(MEMORY_DIAG_TTS,s_events?ESP_OK:ESP_ERR_NO_MEM);
    if(!s_events){err=ESP_ERR_NO_MEM;goto failed_spi;}
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"init_queue",sizeof(speak_job_t),"queue_payload_plus_sdk_control");
    s_queue=xQueueCreate(1,sizeof(speak_job_t));
    runtime_memory_diag_end(MEMORY_DIAG_TTS,s_queue?ESP_OK:ESP_ERR_NO_MEM);
    if(!s_queue){err=ESP_ERR_NO_MEM;goto failed_spi;}
    s_answer_state=heap_caps_malloc(sizeof(*s_answer_state),MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!s_answer_state){err=ESP_ERR_NO_MEM;goto failed_spi;}
    memset(s_answer_state,0,sizeof(*s_answer_state));
    (void)network_clock_start();
#if CONFIG_SPIRAM && CONFIG_FREERTOS_TASK_CREATE_ALLOW_EXT_MEM
    /* SPI DMA buffers stay internal; the worker does not require a DMA stack. */
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"init_worker",10240,"psram_stack_plus_internal_tcb");
    BaseType_t created=xTaskCreateWithCaps(worker,"tts_worker",10240,NULL,3,NULL,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
#else
    runtime_memory_diag_begin(MEMORY_DIAG_TTS,"init_worker",10240,"internal_stack_plus_sdk_tcb");
    BaseType_t created=xTaskCreate(worker,"tts_worker",10240,NULL,3,NULL);
#endif
    runtime_memory_diag_end(MEMORY_DIAG_TTS,created==pdPASS?ESP_OK:ESP_ERR_NO_MEM);
    if(created!=pdPASS) {
        err=ESP_ERR_NO_MEM;goto failed_spi;
    }
    portENTER_CRITICAL(&s_lock);s_initialized=true;s_initializing=false;portEXIT_CRITICAL(&s_lock);
    state("就绪（仅显式 tts 命令调用云端）",ESP_OK,0); return ESP_OK;
failed_spi:
    free(s_answer_state);s_answer_state=NULL;
    if(s_queue){vQueueDelete(s_queue);s_queue=NULL;}
    if(s_events){vEventGroupDelete(s_events);s_events=NULL;}
    tts_spi_deinit();
failed:
    portENTER_CRITICAL(&s_lock);s_initializing=false;portEXIT_CRITICAL(&s_lock);
    state("初始化失败",err,0);
    runtime_memory_diag_snapshot("tts","init_cleanup_complete");
    return err;
}
esp_err_t tts_manager_speak(const char *text)
{
    return tts_manager_speak_tracked(text,NULL);
}
esp_err_t tts_manager_speak_tracked(const char *text, uint32_t *session)
{
    size_t n; if(!tts_utf8_text(text,&n))return ESP_ERR_INVALID_ARG;
    if(!s_initialized) {ESP_LOGW("tts","合成未发起：模块未初始化，运行 tts_check 检查");return ESP_ERR_INVALID_STATE;}
    if(!credentials_ready()) {
        ESP_LOGW("tts","合成未发起：缺少讯飞账户或发音人配置，请在本机 menuconfig 填写后重建；tts_check 仅显示填写状态");
        return ESP_ERR_INVALID_STATE;
    }
    portENTER_CRITICAL(&s_lock);
    bool busy=s_busy || s_checking || esp_timer_get_time()<s_guard_until;
    if(!busy){s_busy=true;s_complete=false;s_cancelled=false;}
    portEXIT_CRITICAL(&s_lock);if(busy)return ESP_ERR_INVALID_STATE;
    xEventGroupClearBits(s_events,EV_CONNECTED|EV_DONE|EV_FAIL|EV_CANCEL);
    speak_job_t job={0};memcpy(job.text,text,n);do{job.session=esp_random();}while(!job.session);
    portENTER_CRITICAL(&s_lock);s_session=job.session;portEXIT_CRITICAL(&s_lock);
    if(session)*session=job.session;
    if(xQueueSend(s_queue,&job,0)!=pdTRUE) {
        portENTER_CRITICAL(&s_lock);s_busy=false;portEXIT_CRITICAL(&s_lock);return ESP_ERR_TIMEOUT;
    }
    memset(job.text,0,sizeof(job.text));return ESP_OK;
}
static esp_err_t selftest_submit(bool incremental)
{
    if(!s_initialized) return ESP_ERR_INVALID_STATE; /* 不检查云端凭据，仅需 SPI 已初始化 */
    portENTER_CRITICAL(&s_lock);
    bool busy=s_busy || s_checking || esp_timer_get_time()<s_guard_until;
    if(!busy){s_busy=true;s_complete=false;s_cancelled=false;}
    portEXIT_CRITICAL(&s_lock);if(busy)return ESP_ERR_INVALID_STATE;
    xEventGroupClearBits(s_events,EV_CONNECTED|EV_DONE|EV_FAIL|EV_CANCEL);
    speak_job_t job={.selftest=true,.incremental_selftest=incremental};do{job.session=esp_random();}while(!job.session);
    portENTER_CRITICAL(&s_lock);s_session=job.session;portEXIT_CRITICAL(&s_lock);
    if(xQueueSend(s_queue,&job,0)!=pdTRUE) {
        portENTER_CRITICAL(&s_lock);s_busy=false;portEXIT_CRITICAL(&s_lock);return ESP_ERR_TIMEOUT;
    }
    return ESP_OK;
}
esp_err_t tts_manager_selftest(void) {return selftest_submit(false);}
esp_err_t tts_manager_stream_selftest(void)
{
#if CONFIG_FERROFLUID_INCREMENTAL_TTS
    return selftest_submit(true);
#else
    return ESP_ERR_NOT_SUPPORTED;
#endif
}
void tts_manager_cancel(void)
{
    portENTER_CRITICAL(&s_lock);bool busy=s_busy;portEXIT_CRITICAL(&s_lock);
    if(busy&&s_events)xEventGroupSetBits(s_events,EV_CANCEL);
}
void tts_manager_print_status(void)
{
    portENTER_CRITICAL(&s_lock);
    const char *name=s_state;uint32_t session=s_session;size_t bytes=s_bytes;esp_err_t err=s_result;bool busy=s_busy;
    portEXIT_CRITICAL(&s_lock);
    printf("TTS 状态=%s busy=%u session=%lu bytes=%u result=%s\n",name,busy,(unsigned long)session,(unsigned)bytes,esp_err_to_name(err));
}
