#pragma once
#include <stddef.h>
#include <stdbool.h>
#include <stdint.h>
#include "cJSON.h"
#define TTS_TEXT_MAX 512
#define TTS_JSON_MAX 98304
bool tts_utf8_text(const char *text, size_t *bytes);
bool tts_base64_encode(const uint8_t *in, size_t n, char *out, size_t cap);
bool tts_base64_decode(const char *in, uint8_t *out, size_t cap, size_t *written);
bool tts_auth_url(const char *key, const char *date, const char *signature, char *out, size_t cap);
char *tts_request_json(const char *app_id, const char *voice, const char *text);
/* code=0/data=null 可忽略；末帧先解音频再标记结束。sid 允许只在首帧出现。 */
bool tts_response_json(const char *json, size_t length, char sid[128], uint8_t *pcm,
                       size_t cap, size_t *used, bool *done, int *cloud_code);
