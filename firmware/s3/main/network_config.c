#include "network_config.h"
#include "nvs.h"
#include <stddef.h>
#include <string.h>
#include <stdatomic.h>

#define NET_MAGIC 0x314e4646u
typedef struct { uint32_t magic, schema, length; network_config_t config; uint32_t crc; } record_t;
typedef struct { uint32_t magic, schema, revision, slot, record_crc, crc; } selector_t;
typedef struct { uint32_t magic, schema, crc; } guard_t;
_Static_assert(sizeof(record_t) < 8192, "network record budget");
_Static_assert(sizeof(record_t) == 496 && sizeof(selector_t) == 24 && sizeof(guard_t) == 12,
               "read-only diagnostic payload size contract");
static atomic_flag s_lock = ATOMIC_FLAG_INIT;
static bool s_sealed, s_pending;
static network_config_ticket_t s_ticket;
static const char *const s_slots[] = {"slot_a", "slot_b"};

static uint32_t crc32(const void *data, size_t n)
{
    const uint8_t *p=data; uint32_t c=0xffffffffu;
    while(n--){ c^=*p++; for(unsigned b=0;b<8;b++)c=(c>>1)^(0xedb88320u & (0u-(c&1u))); }
    return ~c;
}
static bool enter(void){return !atomic_flag_test_and_set(&s_lock);}
static void leave(void){atomic_flag_clear(&s_lock);}
static bool bounded_text(const char *p,size_t cap)
{
    size_t n=0; while(n<cap && p[n])n++; if(n==cap)return false;
    /* Strict UTF-8, no control characters, overlong forms or surrogates. */
    for(size_t i=0;i<n;){
        uint32_t c=(unsigned char)p[i++]; unsigned more=0; uint32_t min=0;
        if(c<0x80){if(c<32 || c==127)return false;continue;}
        if(c>=0xc2 && c<=0xdf){more=1;min=0x80;c&=31;}
        else if(c>=0xe0 && c<=0xef){more=2;min=0x800;c&=15;}
        else if(c>=0xf0 && c<=0xf4){more=3;min=0x10000;c&=7;}else return false;
        while(more--){if(i>=n || ((unsigned char)p[i]&0xc0)!=0x80)return false;c=(c<<6)|((unsigned char)p[i++]&63);}
        if(c<min || c>0x10ffff || (c>=0xd800&&c<=0xdfff) || (c>=0x80&&c<=0x9f))return false;
    }return true;
}
static bool broker_valid(const network_config_t *c)
{
    const char *p=c->broker_uri;
    if(!strncmp(p,"mqtts://",8))p+=8;
    else if(!strncmp(p,"mqtt://",7) && c->allow_plaintext)p+=7;else return false;
    uint32_t address=0;
    for(unsigned i=0;i<4;i++){
        unsigned value=0,digits=0; bool zero=*p=='0';
        while(*p>='0'&&*p<='9'){value=value*10+(*p++-'0');if(++digits>3)return false;}
        if(!digits || value>255 || (zero&&digits>1))return false;
        address=(address<<8)|value;
        if(i<3){if(*p++!='.')return false;}
    }
    if(*p==':'){unsigned port=0,digits=0;p++;while(*p>='0'&&*p<='9'){port=port*10+(*p++-'0');if(++digits>5)return false;}if(!digits||!port||port>65535)return false;}
    if(*p)return false;
    bool private_ip=(address>>24)==10 || (address>>20)==0xac1 || (address>>16)==0xc0a8;
    uint32_t mask=0xffffffffu<<(32-c->prefix);
    return private_ip && (address&mask)==c->subnet && address!=c->subnet && address!=(c->subnet|~mask);
}
esp_err_t network_config_validate(const network_config_t *c)
{
    if(!c)return ESP_ERR_INVALID_ARG;
    if(c->schema!=NET_CONFIG_SCHEMA)return NET_CONFIG_SCHEMA_UNSUPPORTED;
    if(!c->revision || c->prefix<8 || c->prefix>30 || c->reserved || c->allow_plaintext>1 || c->state>NET_REVOKED)return ESP_ERR_INVALID_ARG;
    if((c->subnet & ~(0xffffffffu<<(32-c->prefix)))!=0)return ESP_ERR_INVALID_ARG;
    if(!bounded_text(c->device_id,sizeof(c->device_id)) || strlen(c->device_id)!=12)return ESP_ERR_INVALID_ARG;
    for(unsigned i=0;i<12;i++)if(!((c->device_id[i]>='0'&&c->device_id[i]<='9')||(c->device_id[i]>='a'&&c->device_id[i]<='f')))return ESP_ERR_INVALID_ARG;
    if(!bounded_text(c->broker_uri,sizeof(c->broker_uri)) || !bounded_text(c->username,sizeof(c->username)) || !bounded_text(c->password,sizeof(c->password)))return ESP_ERR_INVALID_ARG;
    if(c->state!=NET_ENABLED)return (!*c->broker_uri&&!*c->username&&!*c->password&&!c->allow_plaintext)?ESP_OK:ESP_ERR_INVALID_ARG;
    return broker_valid(c)?ESP_OK:ESP_ERR_INVALID_ARG;
}
static esp_err_t read_exact(nvs_handle_t h,const char *key,void *out,size_t expected)
{
    size_t n=0;esp_err_t e=nvs_get_blob(h,key,NULL,&n);if(e!=ESP_OK)return e;
    if(n!=expected)return NET_CONFIG_CORRUPT;
    e=nvs_get_blob(h,key,out,&n);return e==ESP_OK&&n!=expected?NET_CONFIG_CORRUPT:e;
}
static esp_err_t record_valid(const record_t *r)
{
    if(r->schema!=NET_CONFIG_SCHEMA || r->config.schema!=NET_CONFIG_SCHEMA)return NET_CONFIG_SCHEMA_UNSUPPORTED;
    if(r->magic!=NET_MAGIC || r->length!=sizeof(*r) || r->crc!=crc32(r,offsetof(record_t,crc)))return NET_CONFIG_CORRUPT;
    esp_err_t e=network_config_validate(&r->config);return e==ESP_OK?ESP_OK:NET_CONFIG_CORRUPT;
}
/* Never choose the newer inactive slot. Only the committed selector is truth.
 * Unprovable corruption safely disables remote access; no heuristic rollback. */
static esp_err_t load(nvs_handle_t h,network_config_t *out,selector_t *selected)
{
    guard_t guard={0};esp_err_t e=read_exact(h,"guard",&guard,sizeof(guard));
    if(e==ESP_ERR_NVS_NOT_FOUND){
        const char *keys[]={"active","slot_a","slot_b"};
        for(unsigned i=0;i<3;i++){size_t n=0;if(nvs_get_blob(h,keys[i],NULL,&n)!=ESP_ERR_NVS_NOT_FOUND)return NET_CONFIG_CORRUPT;}
        return NET_CONFIG_UNCONFIGURED;
    }
    if(e!=ESP_OK)return e;
    if(guard.schema!=NET_CONFIG_SCHEMA)return NET_CONFIG_SCHEMA_UNSUPPORTED;
    if(guard.magic!=NET_MAGIC || guard.crc!=crc32(&guard,offsetof(guard_t,crc)))return NET_CONFIG_CORRUPT;
    selector_t s={0};e=read_exact(h,"active",&s,sizeof(s));
    if(e!=ESP_OK)return e==ESP_ERR_NVS_NOT_FOUND?NET_CONFIG_CORRUPT:e;
    if(s.schema!=NET_CONFIG_SCHEMA)return NET_CONFIG_SCHEMA_UNSUPPORTED;
    if(s.magic!=NET_MAGIC || s.slot>1 || !s.revision || s.crc!=crc32(&s,offsetof(selector_t,crc)))return NET_CONFIG_CORRUPT;
    record_t r={0};e=read_exact(h,s_slots[s.slot],&r,sizeof(r));if(e!=ESP_OK)return e;
    e=record_valid(&r);if(e!=ESP_OK)return e;
    if(r.config.revision!=s.revision || r.crc!=s.record_crc)return NET_CONFIG_CORRUPT;
    if(out)*out=r.config;
    if(selected)*selected=s;
    return ESP_OK;
}
static esp_err_t write_verified(nvs_handle_t h,const char *key,const void *data,size_t n)
{
    esp_err_t e=nvs_set_blob(h,key,data,n);if(e!=ESP_OK)return e;
    e=nvs_commit(h);if(e!=ESP_OK)return e;
    /* One bounded stack verification buffer, never log its contents. */
    record_t readback={0};e=read_exact(h,key,&readback,n);
    if(e==ESP_OK && memcmp(data,&readback,n))e=NET_CONFIG_CORRUPT;
    return e;
}
esp_err_t network_config_stage(const network_config_t *c,uint32_t expected,bool busy,network_config_ticket_t *ticket)
{
    if(!ticket)return ESP_ERR_INVALID_ARG;
    if(busy)return NET_CONFIG_BUSY;
    if(!enter())return NET_CONFIG_BUSY;
    esp_err_t e=ESP_OK;nvs_handle_t h=0;bool opened=false;
    if(s_sealed){e=NET_CONFIG_RESTART_REQUIRED;goto done;}
    if(s_pending){e=NET_CONFIG_BUSY;goto done;}
    e=network_config_validate(c);if(e!=ESP_OK)goto done;
    if(expected==UINT32_MAX || c->revision!=expected+1){e=NET_CONFIG_CONFLICT;goto done;}
    e=nvs_open("ff_net_v1",NVS_READWRITE,&h);if(e!=ESP_OK)goto done;opened=true;
    selector_t s={0};e=load(h,NULL,&s);
    if(e==NET_CONFIG_UNCONFIGURED){if(expected){e=NET_CONFIG_CONFLICT;goto done;}}
    else if(e!=ESP_OK){
        /* An initial interrupted guard/slot cannot restore compile fallback.
         * Repair is explicitly limited to a valid v1 guard with no selector. */
        guard_t g={0};size_t n=0;
        if(expected || read_exact(h,"guard",&g,sizeof(g))!=ESP_OK || g.magic!=NET_MAGIC || g.schema!=1 || g.crc!=crc32(&g,offsetof(guard_t,crc)) || nvs_get_blob(h,"active",NULL,&n)!=ESP_ERR_NVS_NOT_FOUND)goto done;
        for(unsigned i=0;i<2;i++){
            record_t pending={0};esp_err_t checked=read_exact(h,s_slots[i],&pending,sizeof(pending));
            if(checked==ESP_ERR_NVS_NOT_FOUND)continue;
            if(checked==ESP_OK)checked=record_valid(&pending);
            if(checked!=ESP_OK){e=checked;goto done;}
        }
    }else if(s.revision!=expected){e=NET_CONFIG_CONFLICT;goto done;}
    guard_t g={.magic=NET_MAGIC,.schema=NET_CONFIG_SCHEMA};g.crc=crc32(&g,offsetof(guard_t,crc));
    e=write_verified(h,"guard",&g,sizeof(g));if(e!=ESP_OK)goto done;
    record_t r={.magic=NET_MAGIC,.schema=NET_CONFIG_SCHEMA,.length=sizeof(record_t)};
    /* Canonical fields and zero padding; never persist caller stack padding. */
    r.config.schema=c->schema;r.config.revision=c->revision;r.config.subnet=c->subnet;r.config.prefix=c->prefix;r.config.state=c->state;r.config.allow_plaintext=c->allow_plaintext;
    strcpy(r.config.device_id,c->device_id);strcpy(r.config.broker_uri,c->broker_uri);strcpy(r.config.username,c->username);strcpy(r.config.password,c->password);
    r.crc=crc32(&r,offsetof(record_t,crc));
    uint32_t slot=expected?1-s.slot:0;
    e=write_verified(h,s_slots[slot],&r,sizeof(r));
    if(e==ESP_OK){s_ticket=(network_config_ticket_t){c->revision,expected,slot,r.crc};*ticket=s_ticket;s_pending=true;}
done:
    if(opened)nvs_close(h);
    leave();return e;
}
esp_err_t network_config_activate(const network_config_ticket_t *ticket,bool busy)
{
    if(!ticket)return ESP_ERR_INVALID_ARG;
    if(busy)return NET_CONFIG_BUSY;
    if(!enter())return NET_CONFIG_BUSY;
    esp_err_t e=ESP_OK;nvs_handle_t h=0;bool opened=false;
    if(s_sealed){e=NET_CONFIG_RESTART_REQUIRED;goto done;}
    if(!s_pending || memcmp(ticket,&s_ticket,sizeof(*ticket))){e=NET_CONFIG_CONFLICT;goto done;}
    e=nvs_open("ff_net_v1",NVS_READWRITE,&h);if(e!=ESP_OK)goto done;opened=true;
    selector_t old={0};e=load(h,NULL,&old);
    if(ticket->base_revision){if(e!=ESP_OK)goto done;if(old.revision!=ticket->base_revision){e=NET_CONFIG_CONFLICT;goto done;}}
    else {
        guard_t guard={0};e=read_exact(h,"guard",&guard,sizeof(guard));if(e!=ESP_OK)goto done;
        if(guard.schema!=NET_CONFIG_SCHEMA){e=NET_CONFIG_SCHEMA_UNSUPPORTED;goto done;}
        if(guard.magic!=NET_MAGIC || guard.crc!=crc32(&guard,offsetof(guard_t,crc))){e=NET_CONFIG_CORRUPT;goto done;}
        size_t n=0;if(nvs_get_blob(h,"active",NULL,&n)!=ESP_ERR_NVS_NOT_FOUND){e=NET_CONFIG_CONFLICT;goto done;}
    }
    record_t r={0};e=read_exact(h,s_slots[ticket->slot],&r,sizeof(r));if(e!=ESP_OK)goto done;
    e=record_valid(&r);if(e!=ESP_OK)goto done;
    if(r.crc!=ticket->crc || r.config.revision!=ticket->revision){e=NET_CONFIG_CONFLICT;goto done;}
    selector_t s={.magic=NET_MAGIC,.schema=NET_CONFIG_SCHEMA,.revision=ticket->revision,.slot=ticket->slot,.record_crc=ticket->crc};s.crc=crc32(&s,offsetof(selector_t,crc));
    e=write_verified(h,"active",&s,sizeof(s));
    /* A failed commit has uncertain durability: discard the ticket, require
     * reread/new CAS or reboot; never retry an activation blindly. */
    s_pending=false;
done:
    if(opened)nvs_close(h);
    leave();return e;
}
esp_err_t network_config_get_effective(network_config_t *config,network_config_source_t *source)
{
    if(!config || !source)return ESP_ERR_INVALID_ARG;
    memset(config,0,sizeof(*config));*source=NET_SOURCE_NONE;
    if(!enter())return NET_CONFIG_BUSY;
    s_sealed=true;
    nvs_handle_t h=0;esp_err_t e=nvs_open("ff_net_v1",NVS_READONLY,&h);
    if(e==ESP_ERR_NVS_NOT_FOUND)e=NET_CONFIG_UNCONFIGURED;
    else if(e==ESP_OK){e=load(h,config,NULL);nvs_close(h);}
    if(e==ESP_OK)*source=config->state==NET_ENABLED?NET_SOURCE_RUNTIME:NET_SOURCE_DISABLED;
    else memset(config,0,sizeof(*config));
    leave();return e;
}
