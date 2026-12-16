#include "network_capture_ports.h"
#include <string.h>
#include <stdio.h>
#if !defined(_WIN32)
#include "dialog_session.h"
#include "asr_capture.h"
#include "tts_manager.h"
static bool authorized(void *context,const as_wake_t *wake){return context==wake;}
bool ncp_reserve(as_dialog_ids_t *ids,unsigned wait_ms){return dialog_session_auto_reserve_for(ids,wait_ms);}
bool ncp_prepare(const as_wake_t *wake,unsigned remaining,as_dialog_ids_t *ids){
    return dialog_session_auto_prepare(wake,remaining,authorized,(void *)wake,ids);
}
bool ncp_status(const as_dialog_ids_t *ids,as_dialog_status_t *out){return dialog_session_auto_status(ids,out);}
char *ncp_device(const as_dialog_ids_t *ids,const char *raw,int64_t wall_ms){return dialog_session_auto_device(ids,raw,wall_ms);}
bool ncp_ready(const as_dialog_ids_t *ids){
    ncp_capture_info_t info;return ncp_info(ids,&info)&&!strcmp(info.phase,"ready")&&info.bytes>=6400;
}
bool ncp_listen(const as_dialog_ids_t *ids,char next[33]){return dialog_session_auto_listen(ids,next);}
bool ncp_release(const as_dialog_ids_t *ids){
    playback_group_t *g=ncp_media();
    if(g->used_capture&&g->state!=PG_COMPLETED&&g->state!=PG_CANCELLED){pg_stop(g);ncp_media_cancel();}
    return dialog_session_auto_release(ids)&&!ncp_busy()&&!ncp_guard();
}
bool ncp_busy(void){return tts_manager_busy();}
bool ncp_guard(void){return tts_manager_playback_guard();}
bool ncp_info(const as_dialog_ids_t *ids,ncp_capture_info_t *out){
    as_dialog_status_t status;
    if(!dialog_session_auto_status(ids,&status)||status.released)return false;
    return asr_capture_auto_info(ids->capture_id,&out->phase,&out->reason,&out->bytes,&out->speech);
}
bool ncp_preview(const as_dialog_ids_t *ids,size_t offset,uint8_t *out,size_t *bytes){
    as_dialog_status_t status;
    return dialog_session_auto_status(ids,&status)&&!status.released&&
        asr_capture_auto_preview(ids->capture_id,offset,out,bytes);
}
playback_group_t *ncp_media(void){return dialog_session_auto_media();}
bool ncp_media_speak(const char *text,uint32_t *session){return tts_manager_speak_tracked(text,session)==ESP_OK;}
bool ncp_answer_begin(unsigned count,unsigned duration,uint32_t *session){return tts_manager_answer_begin(count,duration,session)==ESP_OK;}
bool ncp_answer_append(unsigned index,const char *text){return tts_manager_answer_append(index,text);}
void ncp_media_cancel(void){tts_manager_cancel();}
void ncp_media_update(int64_t now){
    playback_group_t *g=ncp_media();tts_completion_t out={0};
    uint32_t session=g->continuous?g->answer_session:g->used?g->segments[g->used-1].tts_session:0;
    bool found=session&&tts_manager_completion(session,&out),pending=g->state==PG_PLAYING||g->state==PG_STOPPING;
    pg_update(g,now,found?session:0,found&&out.complete,found&&out.result==ESP_OK,
        found&&out.cancelled,ncp_busy(),ncp_guard(),found?out.pcm_bytes:0);
    if(pending&&g->state==PG_UNKNOWN)ncp_media_cancel();
}
esp_err_t ncp_pcm(httpd_req_t *request,const as_dialog_ids_t *ids){
    const uint8_t *pcm=NULL;size_t bytes=0;
    if(!asr_capture_auto_take(ids->capture_id,&pcm,&bytes))return ESP_FAIL;
    char count[16];snprintf(count,sizeof(count),"%u",(unsigned)bytes);
    httpd_resp_set_type(request,"application/octet-stream");
    httpd_resp_set_hdr(request,"Cache-Control","no-store");
    httpd_resp_set_hdr(request,"X-ASR-Capture",ids->capture_id);
    httpd_resp_set_hdr(request,"X-ASR-Bytes",count);
    esp_err_t result=asr_capture_auto_valid(ids->capture_id)?httpd_resp_send(request,(const char *)pcm,(ssize_t)bytes):ESP_FAIL;
    bool valid=asr_capture_auto_valid(ids->capture_id);asr_capture_auto_release(ids->capture_id);
    return valid?result:ESP_FAIL;
}
#endif
