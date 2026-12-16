#include "mqtt_command_codec.h"

#include <math.h>
#include <string.h>
#include "cJSON.h"
#include "device_catalog.h"
#include "sdkconfig.h"
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "ir_library_manager.h"
#endif

void mqtt_command_frame_reset(mqtt_command_frame_t *frame)
{
    memset(frame, 0, sizeof(*frame));
}

static bool topic_matches(const char *expected, const char *topic, int length)
{
    return topic && length > 0 && (size_t)length == strlen(expected) &&
        memcmp(expected, topic, (size_t)length) == 0;
}

mqtt_frame_result_t mqtt_command_frame_append(mqtt_command_frame_t *frame,
    const char *expected_topic, const char *topic, int topic_length,
    const char *data, int length, int total, int offset, int message_id, bool retained)
{
    if (offset == 0) mqtt_command_frame_reset(frame);
    if (retained || total <= 0 || total > MQTT_COMMAND_MAX_BYTES ||
        offset < 0 || length <= 0 || length > total || offset > total - length ||
        !data || memchr(data, '\0', (size_t)length) || topic_length < 0) goto reject;
    if (offset == 0) {
        if (!topic_matches(expected_topic, topic, topic_length)) goto reject;
        frame->active = true;
        frame->total = (size_t)total;
        frame->message_id = message_id;
    } else if (!frame->active || frame->message_id != message_id ||
        frame->total != (size_t)total ||
        (topic_length && !topic_matches(expected_topic, topic, topic_length))) goto reject;
    if ((size_t)offset != frame->used) goto reject;
    memcpy(frame->data + frame->used, data, (size_t)length);
    frame->used += (size_t)length;
    frame->data[frame->used] = '\0';
    if (frame->used < frame->total) return MQTT_FRAME_WAITING;
    frame->active = false;
    return MQTT_FRAME_COMPLETE;
reject:
    mqtt_command_frame_reset(frame);
    return MQTT_FRAME_REJECTED;
}

static bool safe_id(const cJSON *value, size_t maximum)
{
    if (!cJSON_IsString(value) || !value->valuestring) return false;
    size_t length = strlen(value->valuestring);
    if (!length || length > maximum) return false;
    for (size_t i = 0; i < length; ++i) {
        unsigned char c = (unsigned char)value->valuestring[i];
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
            (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.')) return false;
    }
    return true;
}

/* cJSON 会把转义的零字符截断，因此在解析前检查字符串转义。 */
static bool contains_escaped_zero(const char *data, size_t length)
{
    for (size_t i = 0; i < length; ++i) {
        if (data[i] != '\\') continue;
        if (i + 5 < length && data[i + 1] == 'u' &&
            memcmp(data + i + 2, "0000", 4) == 0) return true;
        ++i;
    }
    return false;
}

/* 只限制递归预算；JSON 语法仍交给 cJSON 验证。 */
static bool nesting_within_budget(const char *data, size_t length)
{
    unsigned depth = 0;
    bool in_string = false;
    for (size_t i = 0; i < length; ++i) {
        char c = data[i];
        if (in_string) {
            if (c == '\\') ++i;
            else if (c == '"') in_string = false;
        } else if (c == '"') in_string = true;
        else if (c == '{' || c == '[') {
            if (++depth > 8) return false;
        } else if (c == '}' || c == ']') {
            if (!depth) return false;
            --depth;
        }
    }
    return true;
}

cJSON *mqtt_json_object(const char *data, size_t length,
    const char *const *fields, size_t count)
{
    if (!data || !length || length>MQTT_COMMAND_MAX_BYTES || memchr(data,0,length) ||
        contains_escaped_zero(data,length) || !nesting_within_budget(data,length)) return NULL;
    char buffer[MQTT_COMMAND_MAX_BYTES+1];memcpy(buffer,data,length);buffer[length]=0;
    cJSON *root=cJSON_ParseWithLengthOpts(buffer,length+1,NULL,true);
    if (!cJSON_IsObject(root)) {cJSON_Delete(root);return NULL;}
    for (const cJSON *field=root->child;field;field=field->next) {
        bool known=false;
        for (size_t i=0;i<count;++i) if (!strcmp(field->string,fields[i])) known=true;
        if (!known) goto invalid;
        for (const cJSON *other=field->next;other;other=other->next)
            if (!strcmp(field->string,other->string)) goto invalid;
    }
    return root;
invalid:
    cJSON_Delete(root);return NULL;
}

const char *mqtt_command_decode(const char *data, size_t length,
    const char *session_id, uint32_t generation, bool clock_valid, int64_t now_ms,
    command_request_t *request)
{
    memset(request, 0, sizeof(*request));
    request->source = COMMAND_SOURCE_MQTT;
    request->mqtt_generation = generation;
    if (!data || !length || length > MQTT_COMMAND_MAX_BYTES || memchr(data, 0, length) ||
        contains_escaped_zero(data, length) || !nesting_within_budget(data, length))
        return "invalid_payload";
    char buffer[MQTT_COMMAND_MAX_BYTES + 1];
    memcpy(buffer, data, length);
    buffer[length] = '\0';
    cJSON *root = cJSON_ParseWithLengthOpts(buffer, length + 1, NULL, true);
    const char *error = "invalid_payload";
    if (!cJSON_IsObject(root)) goto done;
    const char *allowed[] = {"schema", "request_id", "action", "target", "session_id", "expires_at_unix_ms", "args"};
    for (const cJSON *field = root->child; field; field = field->next) {
        bool known = false;
        for (size_t i = 0; i < sizeof(allowed) / sizeof(allowed[0]); ++i)
            if (!strcmp(field->string, allowed[i])) known = true;
        if (!known) { error = "unknown_field"; goto done; }
        for (const cJSON *other = field->next; other; other = other->next)
            if (!strcmp(field->string, other->string)) { error = "duplicate_field"; goto done; }
    }
    const cJSON *schema = cJSON_GetObjectItemCaseSensitive(root, "schema");
    const cJSON *id = cJSON_GetObjectItemCaseSensitive(root, "request_id");
    const cJSON *action = cJSON_GetObjectItemCaseSensitive(root, "action");
    const cJSON *target = cJSON_GetObjectItemCaseSensitive(root, "target");
    const cJSON *session = cJSON_GetObjectItemCaseSensitive(root, "session_id");
    const cJSON *expiry = cJSON_GetObjectItemCaseSensitive(root, "expires_at_unix_ms");
    const cJSON *args = cJSON_GetObjectItemCaseSensitive(root, "args");
    if (!cJSON_IsNumber(schema) || schema->valuedouble != 1 ||
        !safe_id(id, COMMAND_REQUEST_ID_BYTES - 1) ||
        !cJSON_IsString(action) || !cJSON_IsString(target) ||
        strlen(target->valuestring) >= COMMAND_TARGET_BYTES || !cJSON_IsString(session) ||
        !cJSON_IsNumber(expiry) || !isfinite(expiry->valuedouble) ||
        expiry->valuedouble < 0 || expiry->valuedouble > 9007199254740991.0 ||
        floor(expiry->valuedouble) != expiry->valuedouble ||
        (args && !cJSON_IsObject(args))) goto done;
    memcpy(request->request_id, id->valuestring, strlen(id->valuestring) + 1);
    memcpy(request->target, target->valuestring, strlen(target->valuestring) + 1);
    const struct { const char *name; command_intent_t intent; } actions[] = {
        {"play", COMMAND_MUSIC_PLAY}, {"pause", COMMAND_MUSIC_PAUSE},
        {"next", COMMAND_MUSIC_NEXT}, {"previous", COMMAND_MUSIC_PREVIOUS},
        {"stop", COMMAND_MUSIC_STOP},
        {"turn_on", COMMAND_DEVICE_TURN_ON}, {"turn_off", COMMAND_DEVICE_TURN_OFF}, {"toggle", COMMAND_DEVICE_TOGGLE},
    };
    for (size_t i = 0; i < sizeof(actions) / sizeof(actions[0]); ++i)
        if (!strcmp(action->valuestring, actions[i].name)) request->intent = actions[i].intent;
    if (!request->intent) { error = "unknown_action"; goto done; }
    if ((request->intent <= COMMAND_MUSIC_STOP && strcmp(request->target, "speaker")) ||
        (request->intent >= COMMAND_DEVICE_TURN_ON &&
         !device_catalog_allows(request->target, action->valuestring))) {
        error = "unauthorized_device"; goto done;
    }
    if (!session_id || !*session_id || strcmp(session->valuestring, session_id)) {
        error = "stale_session"; goto done;
    }
    if (!clock_valid || now_ms <= 0) { error = "clock_unavailable"; goto done; }
    int64_t expiry_ms = (int64_t)expiry->valuedouble;
    if (expiry_ms <= now_ms) { error = "expired"; goto done; }
    if (expiry_ms - now_ms > COMMAND_QUEUE_TTL_MAX_MS) { error = "ttl_too_long"; goto done; }
    bool exact_ir = strncmp(target->valuestring, "ir_", 3) == 0;
    if (exact_ir) {
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
        const cJSON *revision = cJSON_GetObjectItemCaseSensitive(args, "ir_revision");
        const cJSON *crc = cJSON_GetObjectItemCaseSensitive(args, "ir_crc");
        unsigned fields=0;
        for(const cJSON *p=args?args->child:NULL;p;p=p->next) {
            if(strcmp(p->string,"ir_revision") && strcmp(p->string,"ir_crc")) goto done;
            ++fields;
        }
        if(fields!=2 || !cJSON_IsNumber(revision) || !cJSON_IsNumber(crc) ||
            !isfinite(revision->valuedouble) || revision->valuedouble<1 || revision->valuedouble>UINT32_MAX ||
            floor(revision->valuedouble)!=revision->valuedouble || !isfinite(crc->valuedouble) ||
            crc->valuedouble<0 || crc->valuedouble>UINT32_MAX || floor(crc->valuedouble)!=crc->valuedouble) goto done;
        uint8_t code;uint32_t current_revision,current_crc;
        if(!ir_library_manager_resolve(target->valuestring,&code,&current_revision,&current_crc) ||
            current_revision!=(uint32_t)revision->valuedouble || current_crc!=(uint32_t)crc->valuedouble) {
            error="stale_ir_binding";goto done;
        }
        request->ir_revision=(uint32_t)revision->valuedouble;request->ir_crc=(uint32_t)crc->valuedouble;
#else
        error="dynamic_ir_disabled";goto done;
#endif
    } else if(args && args->child) goto done;
    request->ttl_ms = (uint32_t)(expiry_ms - now_ms);
    error = NULL;
done:
    cJSON_Delete(root);
    return error;
}
