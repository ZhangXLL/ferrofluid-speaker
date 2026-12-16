#pragma once
#include <stddef.h>
typedef void *RingbufHandle_t;
#define RINGBUF_TYPE_BYTEBUF 0
RingbufHandle_t xRingbufferCreate(unsigned, int);
int vRingbufferReset(RingbufHandle_t);
int xRingbufferSend(RingbufHandle_t, const void *, size_t, unsigned);
void *xRingbufferReceiveUpTo(RingbufHandle_t, size_t *, unsigned, size_t);
void vRingbufferReturnItem(RingbufHandle_t, void *);
void vRingbufferGetInfo(RingbufHandle_t, void *, void *, void *, void *, size_t *);
