#pragma once
#include "esp_err.h"
#include "esp_http_server.h"
#include <stdbool.h>
esp_err_t dialog_session_init(void);
esp_err_t dialog_session_register_http(httpd_handle_t);
bool dialog_session_console(const char *line);
/* Constant bounded state work only; no network, allocation or waiting. */
bool dialog_session_owns_voice(void);
#include "auto_session.h"
/* Confirms an already durably claimed typed wake from the network owner. */
typedef bool (*dialog_auto_authorize_t)(void *,const as_wake_t *);
bool dialog_session_auto_prepare(const as_wake_t *,unsigned remaining_ms,
    dialog_auto_authorize_t,void *,as_dialog_ids_t *);
playback_group_t *dialog_session_auto_media(void);
bool dialog_session_auto_reserve(as_dialog_ids_t *);
bool dialog_session_auto_reserve_for(as_dialog_ids_t *,unsigned wait_ms);
bool dialog_session_auto_status(const as_dialog_ids_t *,as_dialog_status_t *);
bool dialog_session_auto_release(const as_dialog_ids_t *);
bool dialog_session_auto_listen(const as_dialog_ids_t *,char [33]);
/* wall_ms comes from the authenticated network clock, never legacy SNTP. */
char *dialog_session_auto_device(const as_dialog_ids_t *,const char *raw,int64_t wall_ms);
