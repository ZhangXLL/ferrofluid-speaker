typedef struct {cloud_job_t cloud;unsigned index;bool available,released;} answer_buffer_t;
typedef struct {
    char text[TTS_ANSWER_SEGMENTS][193];
    unsigned count,accepted;
    int64_t deadline;
    bool active,failed,output_done,quiet,local;
    esp_err_t result;
    uint32_t bytes;
    answer_buffer_t slot[2];
} answer_state_t;
static answer_state_t *s_answer_state;
#define s_answer (*s_answer_state)

static tts_pcm_view_t answer_source(void *context,unsigned index)
{
    (void)context;
    portENTER_CRITICAL(&s_lock);
    answer_buffer_t *slot=&s_answer.slot[index%2];
    bool ready=slot->available && slot->index==index;
    tts_pcm_view_t view={.pcm=ready?slot->cloud.pcm:NULL,.bytes=ready?slot->cloud.used:0,
        .done=ready&&slot->cloud.done,.failed=s_answer.failed};
    portEXIT_CRITICAL(&s_lock);return view;
}
static void answer_release(void *context,unsigned index)
{
    (void)context;
    portENTER_CRITICAL(&s_lock);s_answer.slot[index%2].released=true;portEXIT_CRITICAL(&s_lock);
}
static void answer_output_task(void *arg)
{
    (void)arg;bool quiet=false;uint32_t bytes=0;
    esp_err_t result=tts_spi_play_answer(s_session,s_answer.count,s_answer.deadline,
        answer_source,answer_release,NULL,cancelled,&quiet,&bytes);
    portENTER_CRITICAL(&s_lock);
    s_answer.result=result;s_answer.quiet=quiet;s_answer.bytes=bytes;s_answer.output_done=true;
    portEXIT_CRITICAL(&s_lock);
    if(result!=ESP_OK)xEventGroupSetBits(s_events,EV_FAIL);
#if CONFIG_SPIRAM && CONFIG_FREERTOS_TASK_CREATE_ALLOW_EXT_MEM
    vTaskDeleteWithCaps(NULL);
#else
    vTaskDelete(NULL);
#endif
}
static esp_err_t answer_run(size_t *bytes)
{
    esp_err_t result=ESP_ERR_NO_MEM;bool output_started=false;
    char *json=heap_caps_malloc(TTS_JSON_MAX+1,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    for(unsigned i=0;i<2;++i) {
        s_answer.slot[i].cloud.pcm=heap_caps_malloc(TTS_PCM_MAX,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        s_answer.slot[i].released=true;
    }
    if(!json || !s_answer.slot[0].cloud.pcm || !s_answer.slot[1].cloud.pcm)goto cleanup;
    playback_guard(s_answer.deadline*1000+2000000);
#if CONFIG_SPIRAM && CONFIG_FREERTOS_TASK_CREATE_ALLOW_EXT_MEM
    BaseType_t created=xTaskCreateWithCaps(answer_output_task,"tts_answer_out",6144,NULL,3,NULL,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
#else
    BaseType_t created=xTaskCreate(answer_output_task,"tts_answer_out",6144,NULL,3,NULL);
#endif
    if(created!=pdPASS)goto cleanup;
    output_started=true;result=ESP_OK;
    for(unsigned index=0;index<s_answer.count;++index) {
        answer_buffer_t *slot=&s_answer.slot[index%2];
        for(;;) {
            portENTER_CRITICAL(&s_lock);
            bool ready=s_answer.accepted>index && slot->released,stopped=s_answer.output_done;
            portEXIT_CRITICAL(&s_lock);
            if(stopped || cancelled()) {result=ESP_ERR_INVALID_STATE;goto cleanup;}
            if(esp_timer_get_time()/1000>=s_answer.deadline) {result=ESP_ERR_TIMEOUT;goto cleanup;}
            if(ready)break;
            vTaskDelay(pdMS_TO_TICKS(5));
        }
        uint8_t *pcm=slot->cloud.pcm;
        portENTER_CRITICAL(&s_lock);
        slot->cloud=(cloud_job_t){.pcm=pcm,.json=json,.prefetch=true};
        slot->index=index;slot->released=false;slot->available=true;
        portEXIT_CRITICAL(&s_lock);
        xEventGroupClearBits(s_events,EV_CONNECTED|EV_DONE|EV_FAIL);
        ESP_LOGI("tts_answer","session=%lu stage=synthesis_start index=%u",(unsigned long)s_session,index);
        if(s_answer.local) {
            tts_local_source_t local={.pcm=pcm,.started_ms=esp_timer_get_time()/1000};
            for(;;) {
                tts_pcm_view_t view=tts_local_step(&local,esp_timer_get_time()/1000);
                portENTER_CRITICAL(&s_lock);slot->cloud.used=view.bytes;slot->cloud.done=view.done;portEXIT_CRITICAL(&s_lock);
                if(cancelled()){result=ESP_ERR_INVALID_STATE;break;}
                if(view.done){result=ESP_OK;break;}
                vTaskDelay(pdMS_TO_TICKS(5));
            }
        } else result=synthesize(s_answer.text[index],&slot->cloud);
        if(result!=ESP_OK)goto cleanup;
        ESP_LOGI("tts_answer","session=%lu stage=synthesis_closed index=%u",(unsigned long)s_session,index);
    }
cleanup:
    if(output_started) {
        if(result!=ESP_OK) {portENTER_CRITICAL(&s_lock);s_answer.failed=true;portEXIT_CRITICAL(&s_lock);}
        for(;;) {
            portENTER_CRITICAL(&s_lock);bool done=s_answer.output_done;portEXIT_CRITICAL(&s_lock);
            if(done)break;
            vTaskDelay(pdMS_TO_TICKS(5));
        }
        if(s_answer.quiet)playback_guard(esp_timer_get_time()+600000);
        if(result==ESP_OK)result=s_answer.result;
    }
    else playback_guard(0);
    *bytes=s_answer.bytes;
    for(unsigned i=0;i<2;++i)free(s_answer.slot[i].cloud.pcm);
    free(json);
    portENTER_CRITICAL(&s_lock);s_answer.active=false;
    memset(s_answer.text,0,sizeof(s_answer.text));portEXIT_CRITICAL(&s_lock);
    return result;
}
static esp_err_t answer_submit(unsigned count,unsigned duration_ms,bool local,uint32_t *session)
{
    if(!count || count>TTS_ANSWER_SEGMENTS || !duration_ms || duration_ms>TTS_ANSWER_WALL_MS ||
       !s_initialized || (!local && (!credentials_ready() || !network_ready() || !clock_valid())))return ESP_ERR_INVALID_STATE;
    portENTER_CRITICAL(&s_lock);
    bool busy=s_busy||s_checking||esp_timer_get_time()<s_guard_until;
    if(!busy) {
        s_busy=true;s_complete=s_cancelled=false;
        memset(&s_answer,0,sizeof(s_answer));s_answer.active=true;s_answer.count=count;
        s_answer.local=local;if(local)s_answer.accepted=count;
        s_answer.deadline=esp_timer_get_time()/1000+duration_ms;
    }
    portEXIT_CRITICAL(&s_lock);if(busy)return ESP_ERR_INVALID_STATE;
    xEventGroupClearBits(s_events,EV_CONNECTED|EV_DONE|EV_FAIL|EV_CANCEL);
    speak_job_t job={.continuous=true};do{job.session=esp_random();}while(!job.session);
    portENTER_CRITICAL(&s_lock);s_session=job.session;portEXIT_CRITICAL(&s_lock);*session=job.session;
    if(xQueueSend(s_queue,&job,0)!=pdTRUE) {
        portENTER_CRITICAL(&s_lock);s_busy=s_answer.active=false;portEXIT_CRITICAL(&s_lock);
        return ESP_ERR_TIMEOUT;
    }
    return ESP_OK;
}
esp_err_t tts_manager_answer_begin(unsigned count,unsigned duration_ms,uint32_t *session)
{return answer_submit(count,duration_ms,false,session);}
esp_err_t tts_manager_answer_selftest(void)
{uint32_t session;return answer_submit(2,30000,true,&session);}
bool tts_manager_answer_append(unsigned index,const char *text)
{
    if(!s_initialized)return false;
    portENTER_CRITICAL(&s_lock);
    bool valid=s_answer.active && !s_answer.failed && !s_answer.output_done &&
        index==s_answer.accepted && index<s_answer.count;
    if(valid) {memcpy(s_answer.text[index],text,strlen(text)+1);++s_answer.accepted;}
    portEXIT_CRITICAL(&s_lock);return valid;
}
