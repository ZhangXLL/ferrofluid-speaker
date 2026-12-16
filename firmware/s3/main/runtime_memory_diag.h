#pragma once
#include <stddef.h>
#include "esp_err.h"
typedef enum { MEMORY_DIAG_MQTT=0, MEMORY_DIAG_TTS, MEMORY_DIAG_TTS_TLS, MEMORY_DIAG_COUNT } memory_diag_scope_t;
void runtime_memory_diag_init(void);
/* SDK-owned size=0 means opaque/multiple allocations, not a zero-byte request.
 * Budget labels distinguish known buffers/stacks from full SDK allocations.
 * End runs on the owner, or only after its SDK task is stopped/joined.
 * Failure records retain first/last
 * bytes/caps/allocator; heap samples are scope boundaries, NOT failure-time. */
void runtime_memory_diag_begin(memory_diag_scope_t,const char *stage,size_t bytes,const char *kind);
void runtime_memory_diag_end(memory_diag_scope_t,esp_err_t);
void runtime_memory_diag_snapshot(const char *scope,const char *stage);
