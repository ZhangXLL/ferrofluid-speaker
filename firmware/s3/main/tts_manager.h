#pragma once
#include "sdkconfig.h"
#include "esp_err.h"
#include <stdbool.h>
#include <stdint.h>
#if CONFIG_FERROFLUID_TTS_ENABLED
esp_err_t tts_manager_init(void);
esp_err_t tts_manager_speak(const char *text);
/* Correlated completion is published only after tts_spi_play returns. */
typedef struct { uint32_t session; bool busy, complete, cancelled, guarded; esp_err_t result; uint32_t pcm_bytes; } tts_completion_t;
esp_err_t tts_manager_speak_tracked(const char *text, uint32_t *session);
bool tts_manager_completion(uint32_t session, tts_completion_t *out);
/* 任务3：生成本地固定 PCM（正弦音）直接走 SPI 播放，不联网、不需凭据，
 * 用于验证双板 SPI 的 READY/CRC/背压/取消/超时/终态。 */
esp_err_t tts_manager_selftest(void);
void tts_manager_cancel(void);
void tts_manager_print_status(void);
/* 无云调用；空闲时查询 SPI，对运行中的传输和尾音保护不发事务。 */
esp_err_t tts_manager_check(void);
bool tts_manager_playback_guard(void);
bool tts_manager_busy(void);
#endif

esp_err_t tts_manager_stream_selftest(void);

esp_err_t tts_manager_answer_begin(unsigned,unsigned,uint32_t *);
bool tts_manager_answer_append(unsigned,const char *);
esp_err_t tts_manager_answer_selftest(void);
