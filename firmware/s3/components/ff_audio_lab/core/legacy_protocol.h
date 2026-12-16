#pragma once
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define FF_LAB_WIRE_SIZE 544u
#define FF_LAB_PCM_MAX 640000u
enum { FF_LAB_PENDING, FF_LAB_DONE, FF_LAB_FAILED };
typedef struct {
    uint32_t session, received, total;
    uint8_t kind, error;
} ff_lab_legacy_reply_t;

int ff_lab_decode_legacy_reply(const uint8_t* wire, size_t bytes, ff_lab_legacy_reply_t* reply);

#ifdef __cplusplus
}
#endif
