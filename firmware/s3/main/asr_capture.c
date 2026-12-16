#include "asr_capture.h"
#include "esp_heap_caps.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "sdkconfig.h"
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
#include "dialog_session.h"
#endif
#include <stdio.h>
#include <string.h>

static SemaphoreHandle_t s_mutex;
static asr_capture_core_t s_capture;
static bool s_local_busy;
static char s_token[33], s_id[33];
static bool s_followup;
static int64_t now_ms(void) { return esp_timer_get_time() / 1000; }
/* Holders perform only bounded state/copy work. No network, allocation, wait or
 * PCM clearing is performed while owning the mutex. Priority inheritance keeps
 * feed transitions and mandatory lease release from silently dropping data. */
static bool take(void) {
  return s_mutex && xSemaphoreTake(s_mutex, portMAX_DELAY) == pdTRUE;
}
static void give(void) { xSemaphoreGive(s_mutex); }
static void random_hex(char out[33]) {
  uint8_t bytes[16];
  esp_fill_random(bytes, sizeof(bytes));
  for (unsigned i = 0; i < 16; i++)
    snprintf(out + i * 2, 3, "%02x", bytes[i]);
}
esp_err_t asr_capture_init(void) {
  if (s_mutex)
    return ESP_OK;
  int16_t *pcm = heap_caps_calloc(ASR_MAX_SAMPLES, sizeof(int16_t),
                                  MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  if (!pcm)
    return ESP_ERR_NO_MEM;
  SemaphoreHandle_t mutex = xSemaphoreCreateMutex();
  if (!mutex) {
    heap_caps_free(pcm);
    return ESP_ERR_NO_MEM;
  }
  asr_core_init(&s_capture, pcm, ASR_MAX_SAMPLES);
  s_mutex = mutex; /* Publish only after the core and PCM are ready. */
  return ESP_OK;
}
bool asr_capture_console(const char *line) {
  if (strcmp(line, "asr_arm") && strcmp(line, "asr_cancel") &&
      strcmp(line, "asr_status"))
    return false;
  char token[33] = {0}, id[33] = {0};
  bool armed = false;
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
  if(dialog_session_owns_voice()){
    puts("ASR console blocked by dialog lease; use dialog_cancel first");return true;
  }
#endif
  if (!strcmp(line, "asr_arm")) {
    random_hex(token);
    random_hex(id);
  }
  if (!take()) {
    puts("ASR unavailable/busy; no capture armed");
    return true;
  }
  if (!strcmp(line, "asr_arm")) {
    if (!s_local_busy && asr_core_arm(&s_capture, now_ms())) {
      armed = true;
    }
  } else if (!strcmp(line, "asr_cancel"))
    asr_core_cancel(&s_capture, "cancelled");
  if (armed) {
    memcpy(s_token, token, sizeof(token));
    memcpy(s_id, id, sizeof(id));
  }
  const char *phase = asr_core_phase_name(s_capture.phase),
             *reason = s_capture.reason;
  size_t samples = s_capture.samples;
  give();
  if (armed)
    printf("ASR ARMED capture_id=%s token=%s; private one-turn token, next "
           "wake within 30s; transcription only\n",
           id, token);
  else if (!strcmp(line, "asr_arm"))
    puts("ASR arm rejected: unavailable/local command/capture busy");
  else
    printf("ASR state=%s reason=%s samples=%u; token hidden\n", phase, reason,
           (unsigned)samples);
  memset(token, 0, sizeof(token));
  return true;
}
static bool dialog_arm_for(char token[33],char id[33],unsigned wait_ms) {
  char key[33],capture[33];random_hex(key);random_hex(capture);
  if(!take())return false;
  int64_t now=now_ms();
  bool ok=!s_local_busy && asr_core_arm(&s_capture,now);
  if(ok){s_capture.deadline_ms=now+wait_ms;memcpy(s_token,key,33);memcpy(s_id,capture,33);memcpy(token,key,33);memcpy(id,capture,33);s_followup=false;}
  give();memset(key,0,sizeof(key));return ok;
}
bool asr_capture_dialog_arm(char token[33],char id[33]) {
  return dialog_arm_for(token,id,30000);
}
bool asr_capture_auto_arm(char token[33],char id[33],unsigned wait_ms) {
  return dialog_arm_for(token,id,wait_ms);
}
bool asr_capture_dialog_next(char id[33]) {
  char capture[33];random_hex(capture);
  if(!take())return false;
  /* The AFE loop may still hold the previous tail-guard busy sample. The
   * dialog caller checks the current TTS terminal+guard before requesting. */
  bool ok=asr_core_arm(&s_capture,now_ms());
  if(ok){memcpy(s_id,capture,33);memcpy(id,capture,33);s_followup=true;}
  give();return ok;
}
bool asr_capture_consumed(const char *id) {
  if(!take())return false;
  bool ok=id && !strcmp(id,s_id) && !strcmp(s_capture.reason,"consumed") &&
    (s_capture.phase==ASR_CLEARING || s_capture.phase==ASR_IDLE);
  give();return ok;
}
bool asr_capture_followup_pending(void) {
  if(!take())return false;
  bool ok=s_followup && s_capture.phase==ASR_ARMED;
  give();return ok;
}
bool asr_capture_followup_begin(bool reset_ok) {
  if(!take())return false;
  bool ok=s_followup && reset_ok && asr_core_wake(&s_capture,now_ms()) && asr_core_prompt(&s_capture,true,now_ms());
  s_followup=false;
  if(!ok)asr_core_cancel(&s_capture,"prompt_failed");
  give();return ok;
}
void asr_capture_service(bool local_busy) {
  if (!take())
    return;
  s_local_busy = local_busy;
  if (local_busy && s_capture.phase == ASR_ARMED)
    asr_core_cancel(&s_capture, "local_busy");
  asr_core_tick(&s_capture, now_ms());
  if (s_capture.phase == ASR_CLEARING) {
    /* No lease can coexist with CLEARING. Clear outside the mutex while
     * phase remains reserved; arm/HTTP cannot reuse this memory. */
    int16_t *pcm = s_capture.pcm;
    give();
    memset(pcm, 0, ASR_MAX_SAMPLES * sizeof(*pcm));
    if (!take())
      return;
    asr_core_cleared(&s_capture);
  }
  give();
}
bool asr_capture_on_wake(void) {
  if (!take())
    return false;
  bool b = asr_core_wake(&s_capture, now_ms());
  printf("FF_WAKE_DIAG stage=capture accepted=%u phase=%s reason=%s local_busy=%u\n",
         (unsigned)b,asr_core_phase_name(s_capture.phase),s_capture.reason,(unsigned)s_local_busy);
  give();
  return b;
}
bool asr_capture_waiting_prompt(void) {
  if (!take())
    return false;
  bool b = s_capture.phase == ASR_PROMPT;
  give();
  return b;
}
bool asr_capture_prompt_done(bool success) {
  if (!take())
    return false;
  bool b = asr_core_prompt(&s_capture, success, now_ms());
  give();
  return b;
}
bool asr_capture_prompt_buffer(const int16_t *pcm, size_t n, bool speech, bool played) {
  if (!take()) return false;
  bool ok = asr_core_prompt_buffer(&s_capture, pcm, n, speech, played, now_ms());
  give();
  return ok;
}
bool asr_capture_recording(void) {
  if (!take())
    return false;
  bool b = s_capture.phase == ASR_RECORDING;
  give();
  return b;
}
void asr_capture_feed(const int16_t *pcm, size_t n, bool speech) {
  if (!take())
    return;
  asr_core_feed(&s_capture, pcm, n, speech, now_ms());
  give();
}
void asr_capture_cancel(const char *reason) {
  if (!take())
    return;
  asr_core_cancel(&s_capture, reason);
  give();
}
/* Called under the same lock as the state read/lease. A stale request cannot
 * authenticate one session and then acquire a different session after re-arm.
 */
static bool authorized_locked(httpd_req_t *r) {
  char header[41];
  if (httpd_req_get_hdr_value_len(r, "Authorization") != 39 ||
      httpd_req_get_hdr_value_str(r, "Authorization", header, sizeof(header)) !=
          ESP_OK)
    return false;
  unsigned difference = s_token[0] ? 0 : 1;
  for (unsigned i = 0; i < 7; i++)
    difference |= (unsigned char)header[i] ^ (unsigned char)"Bearer "[i];
  for (unsigned i = 0; i < 32; i++)
    difference |= (unsigned char)header[i + 7] ^ (unsigned char)s_token[i];
  memset(header, 0, sizeof(header));
  return difference == 0;
}
static esp_err_t unavailable(httpd_req_t *r, const char *status) {
  httpd_resp_set_status(r, status);
  httpd_resp_set_hdr(r, "Cache-Control", "no-store");
  return httpd_resp_send(r, "ASR unavailable", HTTPD_RESP_USE_STRLEN);
}
static esp_err_t status_handler(httpd_req_t *r) {
  if (!take())
    return unavailable(r, "503 Service Unavailable");
  if (!authorized_locked(r)) {
    give();
    return unavailable(r, "403 Forbidden");
  }
  asr_core_tick(&s_capture, now_ms());
  char body[320];
  int n = snprintf(body, sizeof(body),
                   "{\"schema\":1,\"capture_id\":\"%s\",\"state\":\"%s\","
                   "\"reason\":\"%s\",\"bytes\":%u,\"rate\":16000,\"channels\":"
                   "1,\"bits\":16,\"max_bytes\":256000}",
                   s_id, asr_core_phase_name(s_capture.phase), s_capture.reason,
                   (unsigned)(s_capture.samples * 2));
  give();
  if (n < 0 || (size_t)n >= sizeof(body))
    return ESP_ERR_NO_MEM;
  httpd_resp_set_type(r, "application/json");
  httpd_resp_set_hdr(r, "Cache-Control", "no-store");
  return httpd_resp_send(r, body, n);
}
static esp_err_t pcm_handler(httpd_req_t *r) {
  char id[33];
  if (httpd_req_get_hdr_value_len(r, "X-ASR-Capture") != 32 ||
      httpd_req_get_hdr_value_str(r, "X-ASR-Capture", id, sizeof(id)) != ESP_OK)
    return unavailable(r, "409 Conflict");
  if (!take())
    return unavailable(r, "503 Service Unavailable");
  if (!authorized_locked(r)) {
    give();
    return unavailable(r, "403 Forbidden");
  }
  bool ok = !strcmp(id, s_id) && asr_core_lease(&s_capture, now_ms());
  const uint8_t *pcm = (const uint8_t *)s_capture.pcm;
  size_t bytes = s_capture.samples * 2;
  give();
  if (!ok)
    return unavailable(r, "409 Conflict");
  const int64_t started_ms = now_ms();
  size_t sent = 0;
  printf("ASR download begin expected=%u; one lease, no retry\n",
         (unsigned)bytes);
  char length[16];
  snprintf(length, sizeof(length), "%u", (unsigned)bytes);
  httpd_resp_set_type(r, "application/octet-stream");
  httpd_resp_set_hdr(r, "Cache-Control", "no-store");
  httpd_resp_set_hdr(r, "X-ASR-Capture", id);
  httpd_resp_set_hdr(r, "X-ASR-Bytes", length);
  esp_err_t error = ESP_OK;
  for (size_t at = 0; at < bytes;) {
    if (!take()) {
      error = ESP_ERR_TIMEOUT;
      break;
    }
    bool valid = asr_core_read_valid(&s_capture, now_ms());
    give();
    if (!valid) {
      error = ESP_ERR_INVALID_STATE;
      break;
    }
    size_t n = bytes - at < 2048 ? bytes - at : 2048;
    error = httpd_resp_send_chunk(r, (const char *)pcm + at, n);
    if (error != ESP_OK)
      break;
    at += n;
    sent = at;
  }
  if (take()) {
    if (!asr_core_read_valid(&s_capture, now_ms()))
      error = ESP_ERR_INVALID_STATE;
    asr_core_release(&s_capture);
    give();
  } else
    error = ESP_ERR_TIMEOUT;
  /* Finish chunked framing only for a fully valid lease; truncated downloads
   * must never be mistaken for an accepted ASR recording. */
  if (error == ESP_OK)
    error = httpd_resp_send_chunk(r, NULL, 0);
  printf("ASR download end sent=%u expected=%u elapsed_ms=%lld result=%s\n",
         (unsigned)sent, (unsigned)bytes,
         (long long)(now_ms() - started_ms), error == ESP_OK ? "complete" : "failed");
  return error;
}
esp_err_t asr_capture_register_http(httpd_handle_t server) {
  httpd_uri_t status = {
      .uri = "/api/asr/status", .method = HTTP_GET, .handler = status_handler};
  httpd_uri_t pcm = {
      .uri = "/api/asr/pcm", .method = HTTP_GET, .handler = pcm_handler};
  esp_err_t e = httpd_register_uri_handler(server, &status);
  return e == ESP_OK ? httpd_register_uri_handler(server, &pcm) : e;
}

#include "network_capture_preview.h"
bool asr_capture_auto_preview(const char *id,size_t offset,uint8_t *out,size_t *bytes){
    if(!take())return false;
    asr_core_tick(&s_capture,now_ms());
    bool ok=!strcmp(id,s_id)&&ncp_copy_preview(&s_capture,offset,out,bytes);
    give();return ok;
}
bool asr_capture_auto_info(const char *id,const char **phase,const char **reason,size_t *bytes,bool *speech){
    if(!take())return false;
    bool valid=!strcmp(id,s_id);
    if(valid){asr_core_tick(&s_capture,now_ms());*phase=asr_core_phase_name(s_capture.phase);
        *reason=s_capture.reason;*bytes=s_capture.samples*sizeof(int16_t);
        *speech=s_capture.speech_samples>=ASR_RATE/5;}
    give();return valid;
}
bool asr_capture_auto_take(const char *id,const uint8_t **pcm,size_t *bytes){
    if(!take())return false;
    bool ok=!strcmp(id,s_id)&&asr_core_lease(&s_capture,now_ms());
    if(ok){*pcm=(const uint8_t *)s_capture.pcm;*bytes=s_capture.samples*sizeof(int16_t);}
    give();return ok;
}
bool asr_capture_auto_valid(const char *id){
    if(!take())return false;
    bool ok=!strcmp(id,s_id)&&asr_core_read_valid(&s_capture,now_ms());give();return ok;
}
void asr_capture_auto_release(const char *id){
    if(!take())return;
    if(!strcmp(id,s_id))asr_core_release(&s_capture);
    give();
}
