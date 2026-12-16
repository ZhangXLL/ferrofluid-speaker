#pragma once
#include <stdbool.h>

/* Caller serializes these tiny state transitions; never lock across AFE I/O.
 * Every reset clears the previous acknowledgement before asking feed to stop.
 */
typedef struct {
  bool pause, acknowledged, feeding, writing;
} afe_reset_gate_t;
static inline void afe_gate_request(afe_reset_gate_t *g) {
  g->acknowledged = false;
  g->pause = true;
}
static inline bool afe_gate_poll(afe_reset_gate_t *g) {
  g->acknowledged = g->pause;
  return g->pause;
}
static inline bool afe_gate_idle(const afe_reset_gate_t *g) {
  return g->pause && g->acknowledged && !g->feeding && !g->writing;
}
static inline bool afe_gate_feed_begin(afe_reset_gate_t *g) {
  if (g->pause)
    return false;
  g->feeding = true;
  return true;
}
static inline bool afe_gate_write_begin(afe_reset_gate_t *g) {
  if (g->pause)
    return false;
  g->writing = true;
  return true;
}
static inline void afe_gate_resume(afe_reset_gate_t *g) {
  g->acknowledged = false;
  g->pause = false;
}
