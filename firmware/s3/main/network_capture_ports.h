#pragma once
#include "auto_session.h"
#include "esp_http_server.h"
typedef struct {const char *phase,*reason;size_t bytes;bool speech;} ncp_capture_info_t;
bool ncp_reserve(as_dialog_ids_t *,unsigned);
bool ncp_prepare(const as_wake_t *,unsigned,as_dialog_ids_t *);
bool ncp_status(const as_dialog_ids_t *,as_dialog_status_t *);
char *ncp_device(const as_dialog_ids_t *,const char *,int64_t wall_ms);
bool ncp_ready(const as_dialog_ids_t *);
bool ncp_listen(const as_dialog_ids_t *,char [33]);
bool ncp_release(const as_dialog_ids_t *);
bool ncp_busy(void);
bool ncp_guard(void);
bool ncp_info(const as_dialog_ids_t *,ncp_capture_info_t *);
bool ncp_preview(const as_dialog_ids_t *,size_t,uint8_t *,size_t *);
playback_group_t *ncp_media(void);
void ncp_media_update(int64_t);
bool ncp_media_speak(const char *,uint32_t *);
void ncp_media_cancel(void);
esp_err_t ncp_pcm(httpd_req_t *,const as_dialog_ids_t *);

bool ncp_answer_begin(unsigned,unsigned,uint32_t *);
bool ncp_answer_append(unsigned,const char *);
