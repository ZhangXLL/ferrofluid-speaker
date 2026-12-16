#pragma once
#include <stdint.h>
/* UART v1 framing/CRC unchanged. IR payload integers are little-endian.
 * IR_SEND: v1,u32 WROOM boot nonce,u32 S3 epoch,u32 transaction,u8 code,u16 TTL_ms,u32 WROOM deadline_ms.
 * IR_RESULT: v1,u32 nonce,u32 S3 epoch,u32 transaction,u8 code,u8 terminal status.
 * Send is never automatically retried; lost outcome must not toggle again. */
enum { IR_WIRE_SEND=9, IR_WIRE_RESULT=10, IR_WIRE_VERSION=1,
       IR_WIRE_REQUEST_BYTES=20, IR_WIRE_RESULT_BYTES=15, IR_WIRE_MAX_TTL_MS=1000 };
enum { IR_RESULT_SENT=0, IR_RESULT_REJECTED=1, IR_RESULT_TIMEOUT=2, IR_RESULT_ERROR=3 };
static inline uint32_t ir_wire_u32(const uint8_t *p)
{ return (uint32_t)p[0]|(uint32_t)p[1]<<8|(uint32_t)p[2]<<16|(uint32_t)p[3]<<24; }
static inline void ir_wire_put32(uint8_t *p,uint32_t v)
{ p[0]=(uint8_t)v;p[1]=(uint8_t)(v>>8);p[2]=(uint8_t)(v>>16);p[3]=(uint8_t)(v>>24); }
