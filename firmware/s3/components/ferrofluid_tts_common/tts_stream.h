#pragma once
#include "tts_wire.h"
/* 调用者持锁；纯 C 状态机，音频读取和 SPI 接收共用同一把锁。 */
typedef struct {
    uint8_t ring[TTS_RING_SIZE];
    uint32_t session, total, received, consumed, head, used;
    uint32_t expected_crc, crc, last_offset, last_crc;
    uint16_t last_length;
    uint8_t state, error;
    bool ended, aborting, incremental, cap_query;
    uint32_t limit;
    bool answer,legacy_query;
    uint32_t query_cap,segment_base,segment_crc,boundary_crc,answer_count,answer_index,answer_duration;
    uint64_t segment_ms;
    uint32_t recent[4]; unsigned recent_next;
    uint64_t last_ms, start_ms;
} tts_stream_t;
bool tts_stream_active(const tts_stream_t *s);
uint8_t tts_stream_request(tts_stream_t *s, const tts_packet_t *p, uint64_t now_ms, bool other_busy);
void tts_stream_reply(const tts_stream_t *s, tts_packet_t *p, uint8_t request_error);
void tts_stream_tick(tts_stream_t *s, uint64_t now_ms);
size_t tts_stream_read(tts_stream_t *s, uint8_t *out, size_t capacity);
void tts_stream_finish(tts_stream_t *s, uint8_t error);
