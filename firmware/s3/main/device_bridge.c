#include "device_bridge.h"
#include "mqtt_command_codec.h"
#include "esp_timer.h"
#include "uart_link.h"
#include "freertos/FreeRTOS.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

typedef struct {bool used;command_request_t request;int64_t deadline_us;} pending_t;
static portMUX_TYPE s_bridge_lock=portMUX_INITIALIZER_UNLOCKED;
static pending_t s_pending[8];
static device_observation_t s_observed[DEVICE_CATALOG_MAX];
static char s_session[33];
static uint32_t s_generation;
static bool s_online;
static device_bridge_send_t s_send;
static void *s_context;

void device_bridge_init(device_bridge_send_t send,void *context)
{
    portENTER_CRITICAL(&s_bridge_lock);
    s_send=send;s_context=context;
    memset(s_pending,0,sizeof(s_pending));memset(s_observed,0,sizeof(s_observed));
    s_online=false;s_session[0]=0;s_generation=0;
    portEXIT_CRITICAL(&s_bridge_lock);
}

void device_bridge_session(const char *session,uint32_t generation,bool online)
{
    portENTER_CRITICAL(&s_bridge_lock);
    if (s_generation!=generation || !online) memset(s_observed,0,sizeof(s_observed));
    s_generation=generation;s_online=online;
    snprintf(s_session,sizeof(s_session),"%s",session?session:"");
    portEXIT_CRITICAL(&s_bridge_lock);
}

esp_err_t device_bridge_submit(const command_request_t *request,int64_t deadline,void *context)
{
    (void)context;
    if (!request || !device_catalog_allows(request->target,command_intent_name(request->intent)))
        return ESP_ERR_INVALID_ARG;
    const device_catalog_entry_t *device=device_catalog_find(request->target);
    if (!device || device->backend!=DEVICE_BACKEND_HA) return ESP_ERR_NOT_SUPPORTED;
    if(deadline<=esp_timer_get_time())return ESP_ERR_TIMEOUT;
    device_bridge_tick();
    int slot=-1;
    device_bridge_send_t send;void *send_context;
    portENTER_CRITICAL(&s_bridge_lock);
    bool valid=s_online && request->mqtt_generation==s_generation;
    send=s_send;send_context=s_context;
    if (valid && send) for(int i=0;i<8;++i) if(!s_pending[i].used) {slot=i;break;}
    if(slot>=0) s_pending[slot]=(pending_t){true,*request,deadline};
    portEXIT_CRITICAL(&s_bridge_lock);
    if(!valid || !send) return ESP_ERR_INVALID_STATE;
    if(slot<0) return ESP_ERR_NO_MEM;
    esp_err_t err=send(request,deadline,send_context);
    if(err!=ESP_OK) {
        portENTER_CRITICAL(&s_bridge_lock);s_pending[slot].used=false;portEXIT_CRITICAL(&s_bridge_lock);
    }
    return err;
}

void device_bridge_tick(void)
{
    int64_t now=esp_timer_get_time();
    portENTER_CRITICAL(&s_bridge_lock);
    for(int i=0;i<8;++i) if(s_pending[i].used &&
        (now>=s_pending[i].deadline_us || !s_online || s_pending[i].request.mqtt_generation!=s_generation))
        s_pending[i].used=false;
    portEXIT_CRITICAL(&s_bridge_lock);
}

static const char *text(const cJSON *root,const char *key)
{
    const cJSON *v=cJSON_GetObjectItemCaseSensitive(root,key);
    return cJSON_IsString(v)?v->valuestring:NULL;
}

static bool integer(const cJSON *v,int64_t *out)
{
    if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||v->valuedouble<0||
        v->valuedouble>9007199254740991.0||floor(v->valuedouble)!=v->valuedouble) return false;
    *out=(int64_t)v->valuedouble;return true;
}

bool device_bridge_feedback(const char *body,size_t length,bool clock_valid,int64_t now_ms)
{
    static const char *const fields[]={"schema","kind","session_id","catalog","target",
        "request_id","action","status","state","available","observed_at_ms"};
    cJSON *root=mqtt_json_object(body,length,fields,sizeof(fields)/sizeof(fields[0]));
    bool valid=false;
    if(!root) return false;
    const char *kind=text(root,"kind"),*session=text(root,"session_id"),*catalog=text(root,"catalog"),
        *target=text(root,"target");
    int64_t schema;
    if(!integer(cJSON_GetObjectItemCaseSensitive(root,"schema"),&schema)||schema!=1||
        !kind||!session||!catalog||strcmp(catalog,device_catalog_hash())||!target||
        !device_catalog_find(target)||device_catalog_find(target)->backend!=DEVICE_BACKEND_HA||!clock_valid) goto done;
    portENTER_CRITICAL(&s_bridge_lock);
    valid=s_online && !strcmp(session,s_session);
    portEXIT_CRITICAL(&s_bridge_lock);
    if(!valid) goto done;
    valid=false;
    if(!strcmp(kind,"state")) {
        if(cJSON_GetObjectItemCaseSensitive(root,"request_id") || cJSON_GetObjectItemCaseSensitive(root,"action") ||
           cJSON_GetObjectItemCaseSensitive(root,"status")) goto done;
        const char *state=text(root,"state");int64_t observed;
        const cJSON *available=cJSON_GetObjectItemCaseSensitive(root,"available");
        if(!state || (strcmp(state,"on")&&strcmp(state,"off")&&strcmp(state,"unknown")&&strcmp(state,"unavailable")) ||
           !cJSON_IsBool(available)||!integer(cJSON_GetObjectItemCaseSensitive(root,"observed_at_ms"),&observed)||
           observed<now_ms-30000 || observed>now_ms+5000 ||
           (cJSON_IsTrue(available)&&(strcmp(state,"on")&&strcmp(state,"off")))) goto done;
        size_t index=0;while(strcmp(device_catalog_get(index)->id,target)) ++index;
        int64_t now_us=esp_timer_get_time();
        portENTER_CRITICAL(&s_bridge_lock);
        if(s_online && !strcmp(session,s_session) && observed>s_observed[index].observed_at_ms) {
            s_observed[index]=(device_observation_t){.available=cJSON_IsTrue(available),
                .observed_at_ms=observed,.received_us=now_us};
            snprintf(s_observed[index].state,sizeof(s_observed[index].state),"%s",state);valid=true;
        }
        portEXIT_CRITICAL(&s_bridge_lock);
    } else if(!strcmp(kind,"result")) {
        if(cJSON_GetObjectItemCaseSensitive(root,"state") || cJSON_GetObjectItemCaseSensitive(root,"available") ||
           cJSON_GetObjectItemCaseSensitive(root,"observed_at_ms")) goto done;
        const char *id=text(root,"request_id"),*action=text(root,"action"),*status=text(root,"status");
        if(!id||!action||!status||(strcmp(status,"acknowledged")&&
            strcmp(status,"error")&&strcmp(status,"unknown"))) goto done;
        command_request_t request={0};bool found=false;
        portENTER_CRITICAL(&s_bridge_lock);
        for(int i=0;i<8;++i) if(s_online && !strcmp(session,s_session) && s_pending[i].used &&
            s_pending[i].request.mqtt_generation==s_generation &&
            !strcmp(id,s_pending[i].request.request_id) && !strcmp(target,s_pending[i].request.target) &&
            !strcmp(action,command_intent_name(s_pending[i].request.intent)) &&
            esp_timer_get_time()<s_pending[i].deadline_us) {
            request=s_pending[i].request;s_pending[i].used=false;found=true;break;
        }
        portEXIT_CRITICAL(&s_bridge_lock);
        if(found) valid=command_dispatcher_complete_device(&request,
            !strcmp(status,"acknowledged")?COMMAND_RESULT_ACKNOWLEDGED:COMMAND_RESULT_ERROR,
            !strcmp(status,"acknowledged")?ESP_OK:ESP_FAIL,
            !strcmp(status,"acknowledged")?"ha_service_ack":!strcmp(status,"unknown")?"ha_outcome_unknown":"ha_service_error");
    }
done:
    cJSON_Delete(root);return valid;
}

cJSON *device_bridge_snapshot(bool clock_valid,int64_t now_ms)
{
    device_observation_t observed[DEVICE_CATALOG_MAX];bool online;
    portENTER_CRITICAL(&s_bridge_lock);
    memcpy(observed,s_observed,sizeof(observed));online=s_online;
    portEXIT_CRITICAL(&s_bridge_lock);
    int64_t now_us=esp_timer_get_time();
    cJSON *root=cJSON_CreateObject(),*devices=cJSON_CreateArray();
    if(!root||!devices) {cJSON_Delete(root);cJSON_Delete(devices);return NULL;}
    cJSON_AddNumberToObject(root,"schema",1);cJSON_AddStringToObject(root,"catalog",device_catalog_hash());
    cJSON_AddItemToObject(root,"devices",devices);
    for(size_t i=0;i<device_catalog_count();++i) {
        const device_catalog_entry_t *d=device_catalog_get(i);device_observation_t *s=&observed[i];
        cJSON *item=cJSON_CreateObject(),*actions=cJSON_CreateArray();
        if(!item||!actions) {cJSON_Delete(item);cJSON_Delete(actions);cJSON_Delete(root);return NULL;}
        cJSON_AddItemToArray(devices,item);cJSON_AddStringToObject(item,"id",d->id);
        cJSON_AddStringToObject(item,"name",d->name);
        if (d->backend==DEVICE_BACKEND_IR) {
            cJSON_AddStringToObject(item,"backend","ir");cJSON_AddBoolToObject(item,"simulated",false);
            cJSON_AddStringToObject(item,"state_source","unobserved");
            cJSON_AddBoolToObject(item,"available",false);cJSON_AddBoolToObject(item,"stale",true);
            cJSON_AddBoolToObject(item,"executor_available",ferrofluid_uart_ir_available());
            cJSON_AddStringToObject(item,"state","unknown");cJSON_AddNumberToObject(item,"observed_at_ms",0);
            cJSON_AddItemToObject(item,"actions",actions);cJSON_AddItemToArray(actions,cJSON_CreateString("toggle"));
            continue;
        }
        cJSON_AddStringToObject(item,"backend","ha");cJSON_AddBoolToObject(item,"simulated",d->simulated);
        cJSON_AddStringToObject(item,"state_source",d->simulated?"ha_simulated":"ha_reported");
        bool fresh=online&&clock_valid&&s->observed_at_ms>0&&now_us-s->received_us<30000000LL&&
            now_ms-s->observed_at_ms<30000 && s->observed_at_ms<=now_ms+5000;
        cJSON_AddBoolToObject(item,"available",fresh&&s->available);cJSON_AddBoolToObject(item,"stale",!fresh);
        cJSON_AddStringToObject(item,"state",fresh?s->state:"unknown");
        cJSON_AddNumberToObject(item,"observed_at_ms",(double)s->observed_at_ms);
        cJSON_AddItemToObject(item,"actions",actions);
        if(d->capabilities&DEVICE_CAP_TURN_ON)cJSON_AddItemToArray(actions,cJSON_CreateString("turn_on"));
        if(d->capabilities&DEVICE_CAP_TURN_OFF)cJSON_AddItemToArray(actions,cJSON_CreateString("turn_off"));
    }
    return root;
}
