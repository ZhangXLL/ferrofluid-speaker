#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum { IR_MAX_PULSES=512, IR_MAX_FRAME_US=200000, IR_MIN_PULSE_US=80, IR_MAX_PULSE_US=30000 };
typedef struct { uint16_t duration_us; uint8_t mark; } ir_pulse_t;
typedef struct {
    ir_pulse_t pulses[IR_MAX_PULSES];
    size_t count;
    uint32_t total_us;
} ir_frame_t;

/* Receiver OUT is normally active low. Ignore leading idle; discard final idle.
 * The caller must reject full/truncated RMT buffers before accepting a frame. */
void ir_frame_reset(ir_frame_t *frame);
bool ir_frame_append(ir_frame_t *frame, unsigned level, unsigned duration_us);
bool ir_frame_finish(ir_frame_t *frame);
/* Standard NEC only (8-bit address and command with complements); raw still wins. */
bool ir_frame_nec(const ir_frame_t *frame, uint8_t *address, uint8_t *command);
