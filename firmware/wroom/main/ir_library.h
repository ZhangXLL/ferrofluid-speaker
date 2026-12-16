#pragma once
#include "ir_frame.h"
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
enum
{
    IR_LIB_MAX = 16,
    IR_LIB_PULSES = 128,
    IR_LIB_NAME = 25,
    IR_LIB_FIRST = 16,
    IR_LIB_LAST = 254,
    IR_LIB_FORMAT = 1,
    IR_LIB_RECORD_BYTES = 304,
    IR_LIB_LEGACY_BYTES = 48 + 4 * IR_LIB_RECORD_BYTES,
    IR_LIB_BYTES = 48 + IR_LIB_MAX * IR_LIB_RECORD_BYTES
};
typedef enum
{
    IL_OK,
    IL_INVALID,
    IL_BUSY,
    IL_CONFLICT,
    IL_FULL,
    IL_IO,
    IL_NOT_FOUND,
    IL_STALE,
    IL_ABORTED,
    IL_TIMEOUT,
    IL_DISABLED,
    IL_CORRUPT
} il_error_t;
typedef enum
{
    IL_NONE,
    IL_LEARNING,
    IL_TEMP,
    IL_STAGED,
    IL_ACTIVE,
    IL_CANCELLED,
    IL_LOST,
    IL_DELETED
} il_state_t;
typedef struct
{
    uint8_t id, state;
    uint32_t revision, tx, crc, total_us;
    uint16_t count;
    char name[IR_LIB_NAME];
    int16_t pulses[IR_LIB_PULSES];
} il_record_t;
/* read: 0=present, 1=absent, -1=storage error. write must commit before returning. */
typedef int (*il_read_t)(void *, unsigned, uint8_t *, size_t *);
typedef int (*il_write_t)(void *, unsigned, const uint8_t *, size_t);
typedef struct
{
    il_record_t records[IR_LIB_MAX];
    il_record_t temp;
    uint32_t generation, high_tx, pending_tx, last_tx, last_fingerprint;
    uint16_t next_id;
    uint8_t last_op, last_id;
    unsigned bank;
    bool ready, learning, temp_valid;
    il_read_t read;
    il_write_t write;
    void *context;
} ir_library_t;
bool il_name_valid(const char *name);
uint32_t il_crc32(const uint8_t *, size_t);
il_error_t il_init(ir_library_t *, il_read_t, il_write_t, void *);
il_error_t il_begin(ir_library_t *, uint32_t);
il_error_t il_capture(ir_library_t *, uint32_t, const ir_frame_t *);
il_error_t il_cancel(ir_library_t *, uint32_t);
il_error_t il_save(ir_library_t *, uint32_t, const char *, il_record_t *);
il_error_t il_bind(ir_library_t *, uint32_t, uint8_t, uint32_t, il_record_t *);
il_error_t il_rename(ir_library_t *, uint32_t, uint8_t, uint32_t, const char *, il_record_t *);
il_error_t il_delete(ir_library_t *, uint32_t, uint8_t, uint32_t);
il_error_t il_status(const ir_library_t *, uint32_t, il_record_t *);
bool il_load(const ir_library_t *, uint8_t, uint32_t, uint32_t, ir_frame_t *);
