#pragma once
#include <assert.h>
#include <stddef.h>
typedef int portMUX_TYPE;
typedef int BaseType_t;
typedef unsigned TickType_t;
extern int command_host_lock_depth;
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(x) do { (void)(x); assert(command_host_lock_depth == 0); ++command_host_lock_depth; } while (0)
#define portEXIT_CRITICAL(x) do { (void)(x); assert(command_host_lock_depth == 1); --command_host_lock_depth; } while (0)
#define pdPASS 1
#define pdTRUE 1
#define portMAX_DELAY 0xffffffffU
#define pdMS_TO_TICKS(x) (x)
