#pragma once
#include "esp_err.h"
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
esp_err_t tts_spi_init(void);
/* Only used to unwind manager initialization before any transfer is allowed. */
void tts_spi_deinit(void);
esp_err_t tts_spi_play(uint32_t session, const uint8_t *pcm, size_t bytes, bool (*cancelled)(void), bool *quiescent);
/* 检查对端和接线，不上传文本或消耗云额度。 */
esp_err_t tts_spi_probe(void);

#include "stream_protocol.h"
esp_err_t tts_spi_play_incremental(uint32_t,tts_pcm_source_t,void *,bool (*)(void),bool *);

#include "answer_protocol.h"
esp_err_t tts_spi_play_answer(uint32_t,unsigned,int64_t,tts_answer_source_t,tts_answer_release_t,
                            void *,bool (*)(void),bool *,uint32_t *);
