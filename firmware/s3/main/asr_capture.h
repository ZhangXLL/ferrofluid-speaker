#pragma once
#include "asr_capture_core.h"
#include "esp_err.h"
#include "esp_http_server.h"
esp_err_t asr_capture_init(void);
bool asr_capture_console(const char *);
void asr_capture_service(bool local_busy);
bool asr_capture_on_wake(void);
bool asr_capture_waiting_prompt(void);
bool asr_capture_prompt_done(bool success);
bool asr_capture_prompt_buffer(const int16_t *pcm, size_t n, bool speech, bool played);
bool asr_capture_recording(void);
void asr_capture_feed(const int16_t *, size_t, bool);
void asr_capture_cancel(const char *);
esp_err_t asr_capture_register_http(httpd_handle_t);
/* Private dialog control; only the explicitly enabled dialog module calls it. */
bool asr_capture_dialog_arm(char token[33], char id[33]);
bool asr_capture_dialog_next(char id[33]);
bool asr_capture_consumed(const char *id);
bool asr_capture_followup_pending(void);
bool asr_capture_followup_begin(bool reset_ok);

bool asr_capture_auto_info(const char *,const char **,const char **,size_t *,bool *);
bool asr_capture_auto_preview(const char *,size_t,uint8_t *,size_t *);
bool asr_capture_auto_take(const char *,const uint8_t **,size_t *);
bool asr_capture_auto_valid(const char *);
void asr_capture_auto_release(const char *);
bool asr_capture_auto_arm(char [33],char [33],unsigned);
