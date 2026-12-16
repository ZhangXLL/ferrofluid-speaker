#include "network_pairing_runtime.h"
#include "network_afe_fetch.h"
#include "network_capture_continuity.h"
#include "voice_sr_test.h"

#include "sdkconfig.h"
#include "tts_manager.h"
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
#include "dialog_session.h"
#endif
#include "afe_reset_gate.h"
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
#include "asr_capture.h"
static bool s_asr_prompt_turn,s_asr_record_turn;
static bool s_asr_handoff_buffering;
static int64_t s_asr_handoff_started_us;
static uint32_t s_asr_drop_baseline,s_asr_feed_error_baseline;
#endif

#if CONFIG_FERROFLUID_VOICE_SR_TEST_ENABLED

#include <inttypes.h>
#include <math.h>
#include <string.h>

#include "esp_afe_config.h"
#include "esp_afe_sr_models.h"
#include "esp_wn_models.h"
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
#include "esp_mn_models.h"
#include "esp_mn_speech_commands.h"
#include "voice_command_dispatch.h"
#endif
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "voice_pcm_stream.h"
#include "freertos/FreeRTOS.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "model_path.h"
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
#include "uart_link.h"
#include "ferrofluid_control.h"
static bool s_prompt_wait;
#endif

static const char *TAG = "voice_sr";

enum {
    SR_STREAM_BYTES = VOICE_PCM_STREAM_BYTES,
    SR_FEED_TASK_STACK = 8192,
    SR_FETCH_TASK_STACK = 8192,
};

static StreamBufferHandle_t s_pcm_stream;
static int16_t *s_feed_buffer;
static const esp_afe_sr_iface_t *s_afe_handle;
static esp_afe_sr_data_t *s_afe_data;
static srmodel_list_t *s_models;
static TaskHandle_t s_feed_task;
static TaskHandle_t s_fetch_task;
static volatile bool s_active;
static volatile uint32_t s_queue_drops;
static volatile uint32_t s_feed_timeouts;
static volatile uint32_t s_feed_errors;
/* Reset never races feed or a microphone stream write. Only the fetch task
 * resets; it drains AFE output while waiting, so a blocked feed can finish. */
static portMUX_TYPE s_afe_gate=portMUX_INITIALIZER_UNLOCKED;
static afe_reset_gate_t s_afe_state;
static bool afe_pause_requested(void){
    portENTER_CRITICAL(&s_afe_gate);bool b=s_afe_state.pause;portEXIT_CRITICAL(&s_afe_gate);return b;
}
static bool afe_reset_quiescent(void){
    portENTER_CRITICAL(&s_afe_gate);afe_gate_request(&s_afe_state);portEXIT_CRITICAL(&s_afe_gate);
    bool idle=false;int64_t deadline=esp_timer_get_time()+600000;
    while(esp_timer_get_time()<deadline){
        portENTER_CRITICAL(&s_afe_gate);idle=afe_gate_idle(&s_afe_state);portEXIT_CRITICAL(&s_afe_gate);
        if(idle)break;
        (void)s_afe_handle->fetch_with_delay(s_afe_data,0);
        vTaskDelay(pdMS_TO_TICKS(1));
    }
    bool ok=false;
    if(idle){
        uint8_t discard[256];
        while(xStreamBufferReceive(s_pcm_stream,discard,sizeof(discard),0)){}
        ok=s_afe_handle->reset_buffer(s_afe_data)>0;
    }
    portENTER_CRITICAL(&s_afe_gate);afe_gate_resume(&s_afe_state);portEXIT_CRITICAL(&s_afe_gate);
    if(!ok)ESP_LOGW(TAG,"AFE reset deferred/failed; this recognition turn is cancelled");
    return ok;
}
static volatile uint64_t s_pushed_samples;
static volatile uint64_t s_fetched_samples;

#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_ENABLED
static int16_t *s_command_pcm;
static size_t s_command_capacity_samples;
static size_t s_command_samples;
static int64_t s_command_deadline_us;
static bool s_command_active;
#endif

#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
static const esp_mn_iface_t *s_mn_iface;
static model_iface_data_t *s_mn_data;
static int16_t *s_mn_buffer;
static size_t s_mn_chunk_samples;
static size_t s_mn_buffered_samples;
static bool s_mn_commands_allocated;
static bool s_local_command_active;
static int64_t s_local_command_started_us;
static int64_t s_local_command_deadline_us;
static uint32_t s_local_command_count;
static uint32_t s_local_command_chunks;
static bool s_local_command_speech_seen;
static uint32_t s_local_command_detect_calls;
static uint64_t s_local_command_sum_squares;
static uint32_t s_local_command_samples;
static int32_t s_local_command_peak;
#endif

#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
static esp_err_t init_multinet_commands(void)
{
    char *model_name = esp_srmodel_filter(s_models, ESP_MN_PREFIX, ESP_MN_CHINESE);
    if (!model_name) {
        ESP_LOGE(TAG, "Chinese MultiNet model is not available in model partition");
        return ESP_ERR_NOT_FOUND;
    }
    s_mn_iface = esp_mn_handle_from_name(model_name);
    if (!s_mn_iface) {
        ESP_LOGE(TAG, "MultiNet interface lookup failed for %s", model_name);
        return ESP_FAIL;
    }
    ESP_LOGI(TAG, "MultiNet Chinese command grammar: pinyin via commands_add; timeout_ms=%d",
             CONFIG_FERROFLUID_VOICE_SR_COMMAND_WINDOW_MS);
    s_mn_data = s_mn_iface->create(model_name, CONFIG_FERROFLUID_VOICE_SR_COMMAND_WINDOW_MS);
    if (!s_mn_data) {
        ESP_LOGE(TAG, "MultiNet instance creation failed for %s", model_name);
        return ESP_ERR_NO_MEM;
    }

    esp_err_t err = esp_mn_commands_alloc(s_mn_iface, s_mn_data);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "MultiNet command list allocation failed: %s", esp_err_to_name(err));
        return err;
    }
    s_mn_commands_allocated = true;

    /* Register the pinyin as the actual Chinese model command string, as in
     * ESP-SR's commands_cn.txt. Keep Chinese labels only for our own logs. */
    const struct {
        int id;
        const char *phrase;
        const char *phonemes;
    } commands[] = {
        { FERROFLUID_VOICE_COMMAND_PLAY, "播放音乐", "bo fang yin yue" },
        { FERROFLUID_VOICE_COMMAND_PAUSE, "暂停播放", "zan ting bo fang" },
        { FERROFLUID_VOICE_COMMAND_NEXT, "下一首", "xia yi shou" },
        { FERROFLUID_VOICE_COMMAND_PREVIOUS, "上一首", "shang yi shou" },
    };
    for (size_t i = 0; i < sizeof(commands) / sizeof(commands[0]); ++i) {
        err = esp_mn_commands_add(commands[i].id, commands[i].phonemes);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "MultiNet command rejected id=%d phrase=%s: %s",
                     commands[i].id, commands[i].phrase, esp_err_to_name(err));
            return err;
        }
        ESP_LOGI(TAG, "MultiNet command registered: id=%d phrase=%s pinyin=%s",
                 commands[i].id, commands[i].phrase, commands[i].phonemes);
    }
    esp_mn_error_t *update_error = esp_mn_commands_update();
    if (update_error && update_error->num > 0) {
        ESP_LOGE(TAG, "MultiNet command graph rejected %d phrase(s)", update_error->num);
        return ESP_ERR_INVALID_ARG;
    }
    s_mn_iface->print_active_speech_commands(s_mn_data);
    ESP_LOGI(TAG, "MultiNet command graph applied: commands=%u",
             (unsigned)(sizeof(commands) / sizeof(commands[0])));

    s_mn_chunk_samples = (size_t)s_mn_iface->get_samp_chunksize(s_mn_data);
    if (s_mn_chunk_samples == 0) {
        ESP_LOGE(TAG, "MultiNet returned an invalid chunk size");
        return ESP_FAIL;
    }
    s_mn_buffer = heap_caps_malloc(s_mn_chunk_samples * sizeof(int16_t),
                                   MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (!s_mn_buffer) {
        ESP_LOGE(TAG, "MultiNet audio buffer allocation failed: %u bytes",
                 (unsigned)(s_mn_chunk_samples * sizeof(int16_t)));
        return ESP_ERR_NO_MEM;
    }
    ESP_LOGI(TAG, "MultiNet local commands enabled: model=%s rate=%d chunk=%u",
             model_name, s_mn_iface->get_samp_rate(s_mn_data),
             (unsigned)s_mn_chunk_samples);
    return ESP_OK;
}

static void deinit_multinet_commands(void)
{
    if (s_mn_buffer) {
        heap_caps_free(s_mn_buffer);
        s_mn_buffer = NULL;
    }
    s_mn_chunk_samples = 0;
    s_mn_buffered_samples = 0;
    if (s_mn_commands_allocated) {
        esp_mn_commands_free();
        s_mn_commands_allocated = false;
    }
    if (s_mn_data && s_mn_iface) {
        s_mn_iface->destroy(s_mn_data);
    }
    s_mn_data = NULL;
    s_mn_iface = NULL;
}

static void start_local_command_window(void)
{
    if (!s_mn_iface || !s_mn_data || s_local_command_active) {
        return;
    }
    s_mn_iface->clean(s_mn_data);
    s_mn_buffered_samples = 0;
    s_local_command_chunks = 0;
    s_local_command_speech_seen = false;
    s_local_command_detect_calls = 0;
    s_local_command_sum_squares = 0;
    s_local_command_samples = 0;
    s_local_command_peak = 0;
    s_local_command_started_us = esp_timer_get_time();
    s_local_command_deadline_us = s_local_command_started_us +
                                  CONFIG_FERROFLUID_VOICE_SR_COMMAND_WINDOW_MS * 1000LL;
    s_local_command_active = true;
    ESP_LOGI(TAG, "local command stream started: duration_ms=%d chunk_samples=%u",
             CONFIG_FERROFLUID_VOICE_SR_COMMAND_WINDOW_MS,
             (unsigned)s_mn_chunk_samples);
}

static void end_local_command_without_match(const char *reason)
{
    /* get_results() exposes the decoder's current output. Timeout snapshots
     * are diagnostic only and must never be dispatched as playback commands. */
    esp_mn_results_t *results = s_mn_iface->get_results(s_mn_data);
    if (results) {
        ESP_LOGI(TAG, "MultiNet snapshot: reason=%s state=%d candidates=%d text=%.255s raw=%.255s",
                 reason, (int)results->state, results->num, results->string, results->raw_string);
    }
    double rms = s_local_command_samples
                     ? sqrt((double)s_local_command_sum_squares / s_local_command_samples) / 32768.0
                     : 0.0;
    ESP_LOGI(TAG, "local command stream ended: no command reason=%s elapsed_ms=%" PRId64
             " speech_seen=%d chunks=%lu detect_calls=%lu afe_rms=%.5f afe_peak=%.5f",
             reason, (esp_timer_get_time() - s_local_command_started_us) / 1000,
             s_local_command_speech_seen ? 1 : 0,
             (unsigned long)s_local_command_chunks,
             (unsigned long)s_local_command_detect_calls,
             rms, (double)s_local_command_peak / 32768.0);
    s_local_command_active = false;
}

static void feed_local_command(const int16_t *samples, size_t count)
{
    if (!s_local_command_active || !s_mn_iface || !s_mn_data || !s_mn_buffer) {
        return;
    }
    size_t offset = 0;
    while (offset < count && s_local_command_active) {
        size_t room = s_mn_chunk_samples - s_mn_buffered_samples;
        size_t copy = (count - offset < room) ? count - offset : room;
        memcpy(s_mn_buffer + s_mn_buffered_samples, samples + offset,
               copy * sizeof(int16_t));
        s_mn_buffered_samples += copy;
        offset += copy;
        if (s_mn_buffered_samples < s_mn_chunk_samples) {
            continue;
        }

        for (size_t i = 0; i < s_mn_chunk_samples; ++i) {
            int32_t sample = s_mn_buffer[i];
            int32_t magnitude = sample < 0 ? -sample : sample;
            s_local_command_sum_squares += (uint64_t)((int64_t)sample * sample);
            if (magnitude > s_local_command_peak) s_local_command_peak = magnitude;
        }
        s_local_command_samples += (uint32_t)s_mn_chunk_samples;
        esp_mn_state_t state = s_mn_iface->detect(s_mn_data, s_mn_buffer);
        ++s_local_command_detect_calls;
        if (s_local_command_active) {
            ++s_local_command_chunks;
        }
        s_mn_buffered_samples = 0;
        if (state == ESP_MN_STATE_DETECTED) {
            esp_mn_results_t *results = s_mn_iface->get_results(s_mn_data);
            if (results && results->num > 0) {
                ESP_LOGI(TAG, "local command detected: id=%d phrase=%d prob=%.3f text=%s raw=%s",
                         results->command_id[0], results->phrase_id[0],
                         (double)results->prob[0], results->string, results->raw_string);
                esp_err_t err = ferrofluid_voice_dispatch_local(results->command_id[0]);
                ++s_local_command_count;
                ESP_LOGI(TAG, "local command dispatched: count=%lu result=%s",
                         (unsigned long)s_local_command_count, esp_err_to_name(err));
            } else {
                ESP_LOGW(TAG, "MultiNet detected without a result");
            }
            s_local_command_active = false;
        } else if (state == ESP_MN_STATE_TIMEOUT) {
            end_local_command_without_match("multinet_timeout");
        }
    }
    if (s_local_command_active && esp_timer_get_time() >= s_local_command_deadline_us) {
        end_local_command_without_match("window_timeout");
    }
}
#endif

static void log_memory(const char *phase)
{
    ESP_LOGI(TAG,
             "memory %s: free8=%u largest8=%u free_internal=%u largest_internal=%u free_psram=%u min8=%u",
             phase,
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM),
             (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_8BIT));
}

static void feed_task(void *arg)
{
    (void)arg;
    const int feed_samples = s_afe_handle->get_feed_chunksize(s_afe_data);
    const size_t feed_bytes = (size_t)feed_samples * sizeof(int16_t);
    /* Allocated and checked before either task is created or active is logged. */
    int16_t *buffer = s_feed_buffer;

    ESP_LOGI(TAG, "AFE feed task: samples=%d bytes=%u channels=%d rate=%d",
             feed_samples, (unsigned)feed_bytes,
             s_afe_handle->get_feed_channel_num(s_afe_data),
             s_afe_handle->get_samp_rate(s_afe_data));

    for (;;) {
        portENTER_CRITICAL(&s_afe_gate);
        bool gate_paused=afe_gate_poll(&s_afe_state);
        portEXIT_CRITICAL(&s_afe_gate);
        if(gate_paused){vTaskDelay(pdMS_TO_TICKS(1));continue;}
        size_t filled = 0;
        while (filled < feed_bytes) {
            size_t received = xStreamBufferReceive(s_pcm_stream,
                                                   (uint8_t *)buffer + filled,
                                                   feed_bytes - filled,
                                                   pdMS_TO_TICKS(100));
            if (received == 0) {
                s_feed_timeouts++;
                if(afe_pause_requested())break;
                continue;
            }
            filled += received;
            if(afe_pause_requested())break;
        }
        portENTER_CRITICAL(&s_afe_gate);
        bool paused=s_afe_state.pause;
        if(!paused && filled==feed_bytes)paused=!afe_gate_feed_begin(&s_afe_state);
        portEXIT_CRITICAL(&s_afe_gate);
        if(paused || filled!=feed_bytes)continue;
        int result = s_afe_handle->feed(s_afe_data, buffer);
        portENTER_CRITICAL(&s_afe_gate);s_afe_state.feeding=false;portEXIT_CRITICAL(&s_afe_gate);
        if (result < 0) s_feed_errors++;
    }
}

static void fetch_task(void *arg)
{
    (void)arg;
    int64_t log_us = esp_timer_get_time();
    int last_vad = -1;
    uint64_t vad_speech = 0;
    uint64_t vad_silence = 0;
    uint64_t fetch_errors = 0;
#if CONFIG_FERROFLUID_TTS_ENABLED
    bool tts_was_guarded=false;
#endif

    ESP_LOGI(TAG, "AFE fetch task started; VAD telemetry enabled");
    for (;;) {
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
        asr_capture_service(s_local_command_active||s_prompt_wait||tts_manager_playback_guard());
#endif
        /* Prompt terminal is a UART event, not an AFE event. Keep consuming
         * frames, but do not hide that event behind a one-second fetch wait. */
        unsigned fetch_wait_ms = 1000;
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED && CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
        bool prompt_played_before_fetch = s_prompt_wait && s_asr_prompt_turn && ferrofluid_uart_prompt_played();
#endif
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
        if(s_prompt_wait)fetch_wait_ms=100;
#endif
        naf_begin();
        afe_fetch_result_t *result = s_afe_handle->fetch_with_delay(
            s_afe_data, pdMS_TO_TICKS(fetch_wait_ms));
        naf_result_t fetched=naf_result(result!=NULL,result?result->ret_value:ESP_FAIL);
        const char *fetch_failure=naf_failure(fetched);
#if CONFIG_FERROFLUID_TTS_ENABLED
        if(tts_manager_playback_guard()) {
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
            asr_capture_cancel("tts_guard");s_asr_prompt_turn=false;s_asr_record_turn=false;
#endif
            if(!tts_was_guarded) {
                s_afe_handle->disable_wakenet(s_afe_data);
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
                s_local_command_active=false;s_mn_buffered_samples=0;
                if(s_mn_iface && s_mn_data)s_mn_iface->clean(s_mn_data);
#endif
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_ENABLED
                s_command_active=false;
#endif
                tts_was_guarded=true;
            }
            /* 持续 feed/fetch，消耗回采音频，但不识别播报中的唤醒词或命令。 */
            continue;
        }
        if(tts_was_guarded) {
            (void)afe_reset_quiescent();s_afe_handle->enable_wakenet(s_afe_data);
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
            s_prompt_wait=false;
#endif
            tts_was_guarded=false;continue;
        }
#endif
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
        if (s_prompt_wait) {
            bool played = false;
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
            played = s_asr_prompt_turn && ferrofluid_uart_prompt_played();
            if(played && prompt_played_before_fetch){
                if(!s_asr_handoff_buffering){
                    s_asr_handoff_buffering=true;s_asr_handoff_started_us=esp_timer_get_time();
                    s_asr_drop_baseline=s_queue_drops;s_asr_feed_error_baseline=s_feed_errors;
                }
                if(fetch_failure)asr_capture_cancel(fetch_failure);
                else if(fetched==NAF_FRAME && (result->data_size<=0 || result->data_size%sizeof(int16_t)))asr_capture_cancel("audio_frame_invalid");
                else {
                    const char *gap=ncp_stream_gap(s_queue_drops,s_feed_errors,s_asr_drop_baseline,s_asr_feed_error_baseline);
                    if(gap){
                        ESP_LOGW(TAG,"ASR discontinuity: %s drops=%lu feed_errors=%lu",gap,
                            (unsigned long)(s_queue_drops-s_asr_drop_baseline),(unsigned long)(s_feed_errors-s_asr_feed_error_baseline));
                        asr_capture_cancel(gap);
                    }else if(fetched==NAF_FRAME)(void)asr_capture_prompt_buffer(result->data,(size_t)result->data_size/sizeof(int16_t),result->vad_state==VAD_SPEECH || ncp_audio_speech(result->data,result->data_size),true);
                }
            }
#endif
            uint8_t status = 0;
            if (ferrofluid_uart_prompt_finished(&status)) {
                // Preserve post-played leading speech for cloud ASR. Local
                // MultiNet still resets before opening its fresh grammar.
                bool reset_ok=played || afe_reset_quiescent();
                s_afe_handle->enable_wakenet(s_afe_data);
                ferrofluid_control_prompt_guard(esp_timer_get_time() + 200000);
                s_prompt_wait = false;
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
                if(s_asr_prompt_turn){
                    s_asr_prompt_turn=false;
                    bool started=asr_capture_prompt_done(status==0&&played&&reset_ok);
                    s_asr_record_turn=started;
                    if(started)s_afe_handle->disable_wakenet(s_afe_data);
                    s_asr_drop_baseline=s_queue_drops;s_asr_feed_error_baseline=s_feed_errors;
                    ESP_LOGI(TAG,"ASR prompt terminal status=%u capture=%s; transcription only",status,started?"started":"cancelled");
                    ESP_LOGI(TAG,"ASR prompt handoff buffered=%d settle_ms=%lld; no post-played buffer reset",s_asr_handoff_buffering,
                        s_asr_handoff_buffering?(long long)((esp_timer_get_time()-s_asr_handoff_started_us)/1000):0LL);
                    s_asr_handoff_buffering=false;
                }else
#endif
                if(reset_ok)start_local_command_window();
                ESP_LOGI(TAG, "我在提示音结束：状态=%u reset=%d", status,reset_ok);
            }
            continue;
        }
#endif
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
        if(asr_capture_followup_pending()){
            bool reset_ok=afe_reset_quiescent();
            s_asr_record_turn=asr_capture_followup_begin(reset_ok);
            if(s_asr_record_turn)s_afe_handle->disable_wakenet(s_afe_data);
            s_asr_drop_baseline=s_queue_drops;s_asr_feed_error_baseline=s_feed_errors;
            continue;
        }
        if(s_asr_record_turn){
            if(asr_capture_recording()){
                if(fetch_failure)asr_capture_cancel(fetch_failure);
                else if(fetched==NAF_FRAME && (result->data_size<=0 || result->data_size%sizeof(int16_t)))asr_capture_cancel("audio_frame_invalid");
                else {
                    const char *gap=ncp_stream_gap(s_queue_drops,s_feed_errors,s_asr_drop_baseline,s_asr_feed_error_baseline);
                    if(gap){
                        ESP_LOGW(TAG,"ASR discontinuity: %s drops=%lu feed_errors=%lu",gap,
                            (unsigned long)(s_queue_drops-s_asr_drop_baseline),(unsigned long)(s_feed_errors-s_asr_feed_error_baseline));
                        asr_capture_cancel(gap);
                    }else if(fetched==NAF_FRAME)asr_capture_feed(result->data,(size_t)result->data_size/sizeof(int16_t),result->vad_state==VAD_SPEECH || ncp_audio_speech(result->data,result->data_size));
                }
            }
            if(!asr_capture_recording()){
                s_asr_record_turn=false;
                (void)afe_reset_quiescent();s_afe_handle->enable_wakenet(s_afe_data);
            }
            continue; /* Also discard the final/cancelled ASR frame before local recovery. */
        }
#endif
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
        /* First armed wake goes to ASR below. While waiting for the gateway,
         * consume microphone output without opening a local MultiNet window. */
        if(dialog_session_owns_voice() && !asr_capture_followup_pending()){
            if(result && result->wakeup_state==WAKENET_DETECTED && asr_capture_on_wake()){
                npr_wake_detected();
                s_local_command_active=false;s_mn_buffered_samples=0;
                if(s_mn_iface&&s_mn_data)s_mn_iface->clean(s_mn_data);
                ferrofluid_control_prompt_guard(esp_timer_get_time()+5700000);
                if(ferrofluid_uart_prompt_begin()){
                    s_afe_handle->disable_wakenet(s_afe_data);s_prompt_wait=true;s_asr_prompt_turn=true;s_asr_handoff_buffering=false;
                }else asr_capture_cancel("prompt_unavailable");
            }
            continue;
        }
#endif
        if (!result || result->ret_value == ESP_FAIL) {
            fetch_errors++;
            continue;
        }

        const size_t result_samples = (size_t)result->data_size / sizeof(int16_t);
        s_fetched_samples += result_samples;

#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
        if (s_local_command_active && result->vad_state == VAD_SPEECH) {
            s_local_command_speech_seen = true;
        }
        if (result->data && result_samples > 0) {
            feed_local_command(result->data, result_samples);
        }
#endif

#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_ENABLED
        if (s_command_active) {
            size_t room = s_command_capacity_samples - s_command_samples;
            size_t copy_samples = result_samples < room ? result_samples : room;
            if (copy_samples > 0) {
                memcpy(s_command_pcm + s_command_samples, result->data,
                       copy_samples * sizeof(int16_t));
                s_command_samples += copy_samples;
            }
            int64_t capture_now = esp_timer_get_time();
            if (capture_now >= s_command_deadline_us || room == copy_samples) {
                s_command_active = false;
                ESP_LOGI(TAG, "command PCM capture complete: samples=%u bytes=%u speech_state=%s",
                         (unsigned)s_command_samples,
                         (unsigned)(s_command_samples * sizeof(int16_t)),
                         result->vad_state == VAD_SPEECH ? "speech" : "silence");
            }
        }
#endif
        if (result->vad_state == VAD_SPEECH) {
            vad_speech++;
        } else {
            vad_silence++;
        }
        if ((int)result->vad_state != last_vad) {
            ESP_LOGI(TAG, "AFE VAD state=%s volume_dbfs=%.2f wake=%d",
                     result->vad_state == VAD_SPEECH ? "speech" : "silence",
                     (double)result->data_volume,
                     result->wakeup_state == WAKENET_DETECTED ? 1 : 0);
            last_vad = (int)result->vad_state;
        }
        if (result->wakeup_state == WAKENET_DETECTED) {
            npr_wake_detected();
            ESP_LOGI(TAG, "AFE wake event: model=%d word=%d length=%d",
                     result->wakenet_model_index, result->wake_word_index,
                     result->wake_word_length);
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
            if(!s_local_command_active && asr_capture_on_wake()){
                s_local_command_active=false;s_mn_buffered_samples=0;
                if(s_mn_iface&&s_mn_data)s_mn_iface->clean(s_mn_data);
                ferrofluid_control_prompt_guard(esp_timer_get_time()+5700000);
                if(ferrofluid_uart_prompt_begin()){
                    s_afe_handle->disable_wakenet(s_afe_data);s_prompt_wait=true;s_asr_prompt_turn=true;s_asr_handoff_buffering=false;
                    ESP_LOGI(TAG,"ASR wake: waiting for real successful prompt terminal");
                }else{
                    asr_capture_cancel("prompt_unavailable");
                    ferrofluid_control_prompt_guard(esp_timer_get_time()+200000);
                }
                continue;
            }
#endif
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_ENABLED
            if (!s_command_active) {
                s_command_samples = 0;
                s_command_deadline_us = esp_timer_get_time() +
                                        CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_MS * 1000LL;
                s_command_active = true;
                ESP_LOGI(TAG, "command PCM capture started: duration_ms=%d capacity_samples=%u",
                         CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_MS,
                         (unsigned)s_command_capacity_samples);
            }
#endif
        
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
#if CONFIG_FERROFLUID_LOCAL_PROMPT_ENABLED
            if (!s_local_command_active) {
                ferrofluid_control_prompt_guard(esp_timer_get_time() + 5700000);
                if (ferrofluid_uart_prompt_begin()) {
                    s_afe_handle->disable_wakenet(s_afe_data);
                    s_prompt_wait = true;
                    ESP_LOGI(TAG, "唤醒后等待我在提示音，识别和线圈暂时屏蔽");
                } else {
                    ferrofluid_control_prompt_guard(esp_timer_get_time() + 200000);
                    ESP_LOGW(TAG, "WROOM 提示音能力不可用，进入原命令窗口");
                    start_local_command_window();
                }
            }
#else
            start_local_command_window();
#endif
#endif
        }

        int64_t now = esp_timer_get_time();
        if (now - log_us >= 5000000LL) {
            size_t buffered = xStreamBufferBytesAvailable(s_pcm_stream);
            ESP_LOGI(TAG,
                     "AFE stats: fetched=%" PRIu64 " speech=%" PRIu64
                     " silence=%" PRIu64 " fetch_errors=%" PRIu64
                     " feed_timeout=%lu feed_errors=%lu queue_drop=%lu"
                     " stream=%u/%u pushed=%" PRIu64,
                     s_fetched_samples, vad_speech, vad_silence, fetch_errors,
                     (unsigned long)s_feed_timeouts,
                     (unsigned long)s_feed_errors,
                     (unsigned long)s_queue_drops,
                     (unsigned)buffered, (unsigned)SR_STREAM_BYTES,
                     s_pushed_samples);
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_ENABLED
            ESP_LOGI(TAG, "command capture: active=%d samples=%u/%u",
                     s_command_active ? 1 : 0,
                     (unsigned)s_command_samples,
                     (unsigned)s_command_capacity_samples);
#endif
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
            ESP_LOGI(TAG, "local command: active=%d count=%lu",
                     s_local_command_active ? 1 : 0,
                     (unsigned long)s_local_command_count);
#endif
            log_memory("runtime");
            log_us = now;
        }
    }
}

bool voice_sr_test_is_active(void)
{
    return s_active;
}

void voice_sr_test_push_pcm16(const int16_t *samples, size_t count)
{
    if (!s_active || !s_pcm_stream || !samples || count == 0) return;
    portENTER_CRITICAL(&s_afe_gate);
    if(!afe_gate_write_begin(&s_afe_state)){portEXIT_CRITICAL(&s_afe_gate);return;}
    portEXIT_CRITICAL(&s_afe_gate);
    size_t bytes = count * sizeof(int16_t);
    if (xStreamBufferSpacesAvailable(s_pcm_stream) < bytes) {
        s_queue_drops++;
        portENTER_CRITICAL(&s_afe_gate);s_afe_state.writing=false;portEXIT_CRITICAL(&s_afe_gate);
        return;
    }
    if (xStreamBufferSend(s_pcm_stream, samples, bytes, 0) != bytes) {
        s_queue_drops++;
        portENTER_CRITICAL(&s_afe_gate);s_afe_state.writing=false;portEXIT_CRITICAL(&s_afe_gate);
        return;
    }
    portENTER_CRITICAL(&s_afe_gate);s_afe_state.writing=false;portEXIT_CRITICAL(&s_afe_gate);
    s_pushed_samples += count;
}

esp_err_t voice_sr_test_init(void)
{
    if (s_active) return ESP_OK;
    esp_err_t init_err = ESP_ERR_NO_MEM;
    if (CONFIG_FERROFLUID_VOICE_MIC_SAMPLE_RATE_HZ != 16000) {
        ESP_LOGE(TAG, "ESP-SR requires 16000 Hz microphone input");
        return ESP_ERR_INVALID_ARG;
    }

    log_memory("before_model");
    s_models = esp_srmodel_init("model");
    if (!s_models) {
        ESP_LOGE(TAG, "ESP-SR model partition 'model' could not be loaded");
        return ESP_ERR_NOT_FOUND;
    }
    ESP_LOGI(TAG, "ESP-SR models loaded: count=%d", s_models->num);
    for (int i = 0; i < s_models->num; ++i) {
        ESP_LOGI(TAG, "model[%d]=%s info=%s", i,
                 s_models->model_name[i],
                 s_models->model_info[i] ? s_models->model_info[i] : "");
    }
    log_memory("after_model");

    afe_config_t *config = afe_config_init("M", s_models, AFE_TYPE_SR,
                                           AFE_MODE_LOW_COST);
    if (!config) {
        ESP_LOGE(TAG, "AFE configuration creation failed");
        esp_srmodel_deinit(s_models);
        s_models = NULL;
        return ESP_ERR_NO_MEM;
    }
    config->aec_init = false; /* No playback reference in this phase. */
    config->se_init = false;  /* Single INMP441 microphone. */
    config->vad_init = true;
#if CONFIG_FERROFLUID_VOICE_SR_WAKE_TEST_ENABLED
    char *wakenet_model = esp_srmodel_filter(s_models, ESP_WN_PREFIX, "wn9_xiaoyutongxue_tts2");
    if (!wakenet_model) {
        ESP_LOGE(TAG, "WakeNet model wn9_xiaoyutongxue_tts2 is not available");
        afe_config_free(config);
        esp_srmodel_deinit(s_models);
        s_models = NULL;
        return ESP_ERR_NOT_FOUND;
    }
    config->wakenet_init = true;
    config->wakenet_model_name = wakenet_model;
    config->wakenet_mode = DET_MODE_90;
    ESP_LOGI(TAG, "WakeNet detection enabled: %s", wakenet_model);
#else
    config->wakenet_init = false; /* Model is loaded; wake detection is disabled. */
#endif
    config->afe_perferred_core = 1;
    config->memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
    afe_config_print(config);

    s_afe_handle = esp_afe_handle_from_config(config);
    if (!s_afe_handle) {
        afe_config_free(config);
        ESP_LOGE(TAG, "AFE interface lookup failed");
        esp_srmodel_deinit(s_models);
        s_models = NULL;
        return ESP_FAIL;
    }
    s_afe_data = s_afe_handle->create_from_config(config);
    afe_config_free(config);
    if (!s_afe_data) {
        ESP_LOGE(TAG, "AFE instance allocation failed");
        esp_srmodel_deinit(s_models);
        s_models = NULL;
        return ESP_ERR_NO_MEM;
    }
    s_afe_handle->print_pipeline(s_afe_data);
    ESP_LOGI(TAG, "AFE created: feed=%d fetch=%d feed_channels=%d fetch_channels=%d rate=%d",
             s_afe_handle->get_feed_chunksize(s_afe_data),
             s_afe_handle->get_fetch_chunksize(s_afe_data),
             s_afe_handle->get_feed_channel_num(s_afe_data),
             s_afe_handle->get_fetch_channel_num(s_afe_data),
             s_afe_handle->get_samp_rate(s_afe_data));
    log_memory("after_afe");

#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
    esp_err_t command_err = init_multinet_commands();
    if (command_err != ESP_OK) {
        ESP_LOGE(TAG, "local MultiNet command initialization failed: %s",
                 esp_err_to_name(command_err));
        init_err = command_err;
        goto fail;
    }
#endif

    init_err = voice_pcm_stream_create(&s_pcm_stream);
    if (init_err != ESP_OK) {
        log_memory("pcm_stream_failed");
        ESP_LOGE(TAG, "AFE PCM stream allocation failed: %s; usable=%u storage=%s",
                 esp_err_to_name(init_err), (unsigned)SR_STREAM_BYTES,
#if CONFIG_SPIRAM
                 "PSRAM"
#else
                 "internal"
#endif
        );
        goto fail;
    }
    ESP_LOGI(TAG, "AFE PCM stream ready: usable=%u storage=%s control=internal",
             (unsigned)xStreamBufferSpacesAvailable(s_pcm_stream),
#if CONFIG_SPIRAM
             "PSRAM"
#else
             "internal"
#endif
    );
    const int feed_samples = s_afe_handle->get_feed_chunksize(s_afe_data);
    if (feed_samples <= 0 || feed_samples > SR_STREAM_BYTES / (int)sizeof(int16_t)) {
        init_err = ESP_ERR_INVALID_SIZE;
        ESP_LOGE(TAG, "AFE feed chunk size invalid: %d", feed_samples);
        goto fail;
    }
    s_feed_buffer = heap_caps_malloc((size_t)feed_samples * sizeof(int16_t),
                                    MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (!s_feed_buffer) {
        init_err = ESP_ERR_NO_MEM;
        log_memory("feed_buffer_failed");
        ESP_LOGE(TAG, "AFE feed buffer allocation failed: %u bytes",
                 (unsigned)((size_t)feed_samples * sizeof(int16_t)));
        goto fail;
    }
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_ENABLED
    s_command_capacity_samples = (size_t)CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_MS *
                                 16000U / 1000U;
    s_command_pcm = heap_caps_malloc(s_command_capacity_samples * sizeof(int16_t),
                                     MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!s_command_pcm) {
        init_err = ESP_ERR_NO_MEM;
        ESP_LOGE(TAG, "command PCM buffer allocation failed: %u bytes",
                 (unsigned)(s_command_capacity_samples * sizeof(int16_t)));
        goto fail;
    }
#endif
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
    esp_err_t asr_error=asr_capture_init();
    if(asr_error!=ESP_OK){ESP_LOGW(TAG,"ASR unavailable: %s; local commands remain",esp_err_to_name(asr_error));}
#endif
    if (xTaskCreate(feed_task, "SrFeed", SR_FEED_TASK_STACK, NULL, 5,
                   &s_feed_task) != pdPASS ||
        xTaskCreate(fetch_task, "SrFetch", SR_FETCH_TASK_STACK, NULL, 5,
                   &s_fetch_task) != pdPASS) {
        ESP_LOGE(TAG, "AFE task creation failed");
        init_err = ESP_ERR_NO_MEM;
        goto fail;
    }

    s_active = true;
    ESP_LOGI(TAG, "ESP-SR AFE/VAD/WakeNet active; input=M 16kHz mono; local_dispatch=%s",
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
             "enabled"
#else
             "disabled"
#endif
    );
    return ESP_OK;

fail:
    if (s_feed_task) {
        vTaskDelete(s_feed_task);
        s_feed_task = NULL;
    }
    if (s_fetch_task) {
        vTaskDelete(s_fetch_task);
        s_fetch_task = NULL;
    }
    voice_pcm_stream_destroy();
    s_pcm_stream = NULL;
    if (s_feed_buffer) {
        heap_caps_free(s_feed_buffer);
        s_feed_buffer = NULL;
    }
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_CAPTURE_ENABLED
    if (s_command_pcm) {
        heap_caps_free(s_command_pcm);
        s_command_pcm = NULL;
    }
    s_command_capacity_samples = 0;
#endif
#if CONFIG_FERROFLUID_VOICE_SR_COMMAND_DISPATCH_ENABLED
    deinit_multinet_commands();
#endif
    s_afe_handle->destroy(s_afe_data);
    s_afe_data = NULL;
    esp_srmodel_deinit(s_models);
    s_models = NULL;
    return init_err;
}

#else

bool voice_sr_test_is_active(void) { return false; }
void voice_sr_test_push_pcm16(const int16_t *samples, size_t count)
{
    (void)samples;
    (void)count;
}
esp_err_t voice_sr_test_init(void) { return ESP_OK; }

#endif
