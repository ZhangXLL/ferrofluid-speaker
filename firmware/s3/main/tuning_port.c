#include "tuning_port.h"
#include <stdio.h>
#include <string.h>
#include "esp_random.h"
#include "esp_timer.h"
#include "ferrofluid_driver.h"
#include "freertos/FreeRTOS.h"
#include "sdkconfig.h"

static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static ff_tune_state s_state;

bool ff_tuning_owned(void) {
    portENTER_CRITICAL(&s_lock);
    bool owned = s_state.owned;
    portEXIT_CRITICAL(&s_lock);
    return owned;
}

bool ff_tuning_live(void) {
    int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&s_lock);
    bool live = ff_tune_live(&s_state, now);
    portEXIT_CRITICAL(&s_lock);
    return live;
}

void ff_tuning_stop(void) {
    portENTER_CRITICAL(&s_lock);
    ff_tune_stop(&s_state);
    portEXIT_CRITICAL(&s_lock);
    ferrofluid_driver_request(0, 0);
}

uint16_t ff_tuning_step(bool valid, float rms, int64_t now) {
    uint32_t random = esp_random();
    portENTER_CRITICAL(&s_lock);
    uint16_t duty = ff_tune_step(&s_state, valid, rms, now, random);
    portEXIT_CRITICAL(&s_lock);
    return duty;
}

/* Numeric-only responses; never forward the rest of the device console. */
static void status(bool ok) {
    int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&s_lock);
    ff_tune_state s = s_state;
    portEXIT_CRITICAL(&s_lock);
    printf(
        "FF_TUNE "
        "{\"protocol\":1,\"ok\":%s,\"revision\":%u,\"owned\":%s,\"active\":%s,\"audio\":%s,"
        "\"target\":%u,\"applied\":%u,\"ceiling\":%u,\"carrier_hz\":%u,\"armed\":%s}\n",
        ok ? "true" : "false", s.config.revision, s.owned ? "true" : "false",
        ff_tune_live(&s, now) ? "true" : "false", s.sound ? "true" : "false", s.target,
        ferrofluid_driver_get_duty(), CONFIG_FERROFLUID_MUSIC_MAX_PERCENT,
        CONFIG_FERROFLUID_PWM_FREQUENCY_HZ, ferrofluid_driver_is_armed() ? "true" : "false");
}

bool ff_tuning_console(const char* line) {
    if (strncmp(line, "fluid_", 6))
        return false;
    ff_tune_config c;
    unsigned revision;
    char extra;
    bool ok = false;
    if (!strcmp(line, "fluid_status")) {
        ok = true;
    } else if (!strcmp(line, "fluid_off")) {
        ff_tuning_stop();
        ok = true;
    } else if (!strcmp(line, "fluid_restore")) {
        portENTER_CRITICAL(&s_lock);
        memset(&s_state, 0, sizeof(s_state));
        portEXIT_CRITICAL(&s_lock);
        ferrofluid_driver_request(0, 0);
        ok = true;
    } else if (sscanf(line, "fluid_ping %u %c", &revision, &extra) == 1) {
        portENTER_CRITICAL(&s_lock);
        ok = ff_tune_ping(&s_state, revision, esp_timer_get_time());
        portEXIT_CRITICAL(&s_lock);
    } else if (sscanf(line, "fluid_set %u %u %u %u %u %u %u %c", &c.revision, &c.mode, &c.minimum,
                      &c.maximum, &c.millihz, &c.gate_ppm, &c.high_percent, &extra) == 7 &&
               ff_tune_validate(&c, CONFIG_FERROFLUID_MUSIC_MAX_PERCENT)) {
        portENTER_CRITICAL(&s_lock);
        ff_tune_set(&s_state, &c, esp_timer_get_time());
        portEXIT_CRITICAL(&s_lock);
        ok = true;
    }
    status(ok);
    return true;
}

#include "cJSON.h"

cJSON *ff_tuning_control(const char *op,const ff_tune_config *config,unsigned revision) {
    bool ok=true;
    int64_t now=esp_timer_get_time();
    if(!strcmp(op,"apply")&&!ferrofluid_driver_start())ok=false;
    portENTER_CRITICAL(&s_lock);
    if(!strcmp(op,"apply")&&ok){
        ff_tune_set(&s_state,config,now);
        s_state.expires_us=now+10000000LL;
    }else if(!strcmp(op,"ping")){
        ok=ff_tune_ping(&s_state,revision,now);
        if(ok)s_state.expires_us=now+10000000LL;
    }else if(!strcmp(op,"off"))ff_tune_stop(&s_state);
    else if(!strcmp(op,"restore"))memset(&s_state,0,sizeof(s_state));
    ff_tune_state s=s_state;
    portEXIT_CRITICAL(&s_lock);
    if(!strcmp(op,"off")||!strcmp(op,"restore"))ferrofluid_driver_request(0,0);
    cJSON *out=cJSON_CreateObject();
    cJSON_AddNumberToObject(out,"protocol",1);
    cJSON_AddBoolToObject(out,"ok",ok);
    cJSON_AddNumberToObject(out,"revision",s.config.revision);
    cJSON_AddBoolToObject(out,"owned",s.owned);
    cJSON_AddBoolToObject(out,"active",ff_tune_live(&s,now));
    cJSON_AddBoolToObject(out,"audio",s.sound);
    cJSON_AddNumberToObject(out,"target",s.target);
    cJSON_AddNumberToObject(out,"applied",ferrofluid_driver_get_duty());
    cJSON_AddNumberToObject(out,"ceiling",CONFIG_FERROFLUID_MUSIC_MAX_PERCENT);
    cJSON_AddNumberToObject(out,"carrier_hz",CONFIG_FERROFLUID_PWM_FREQUENCY_HZ);
    cJSON_AddBoolToObject(out,"armed",ferrofluid_driver_is_armed());
    if(!ok)cJSON_AddStringToObject(out,"error","FLUID_SESSION_STOPPED");
    return out;
}
