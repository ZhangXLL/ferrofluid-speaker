#pragma once
#include "esp_err.h"
#include <stdbool.h>
#include <stdint.h>
esp_err_t ir_library_manager_init(void);
bool ir_library_manager_console(const char *);
bool ir_library_manager_resolve(const char *, uint8_t *, uint32_t *, uint32_t *);
/* Async requests share the sole directory/UART worker with the console. */
enum { IR_DIRECTORY_MAX = 16, IR_MANAGER_COMMIT = 10 };
typedef struct { uint8_t id,state; uint32_t revision,crc; char name[25]; } ir_directory_record_t;
typedef struct {
    char request_id[65]; uint8_t op,id; uint32_t tx,revision; char name[25]; int64_t deadline_us;
    bool (*allowed)(void *); void *lease_context;
} ir_manager_request_t;
typedef struct {
    ir_manager_request_t query; esp_err_t transport; uint8_t reply[64];
    ir_directory_record_t records[IR_DIRECTORY_MAX]; uint8_t capacity; bool directory_valid;
} ir_manager_result_t;
typedef void (*ir_manager_callback_t)(const ir_manager_result_t *,void *);
esp_err_t ir_library_manager_submit(const ir_manager_request_t *,ir_manager_callback_t,void *);
