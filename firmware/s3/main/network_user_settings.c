#include "network_user_settings.h"
#include "nvs.h"
#include <string.h>
#include <stdio.h>

static nus_settings_t current;
static bool present, valid;

static bool ascii(const char *s,size_t cap,bool optional){
    size_t n=0;while(n<cap&&s[n]){if((unsigned char)s[n]<33||(unsigned char)s[n]>126)return false;n++;}
    return n<cap&&(optional||n>0);
}
esp_err_t nus_validate(const nus_settings_t *s){
    if(!s||s->schema!=1||!memchr(s->setup_id,0,sizeof(s->setup_id))||strlen(s->setup_id)!=32)return ESP_ERR_INVALID_ARG;
    if(!ascii(s->mqtt_uri,sizeof(s->mqtt_uri),false))return ESP_ERR_INVALID_ARG;
    unsigned a,b,c,d;int consumed=0;
    if(sscanf(s->mqtt_uri,"mqtt://%u.%u.%u.%u:1884%n",&a,&b,&c,&d,&consumed)!=4||
       consumed!=(int)strlen(s->mqtt_uri)||a>255||b>255||c>255||d>255||
       !(a==10||(a==172&&b>=16&&b<=31)||(a==192&&b==168)))return ESP_ERR_INVALID_ARG;
    for(unsigned i=0;i<32;i++)if(!((s->setup_id[i]>='0'&&s->setup_id[i]<='9')||(s->setup_id[i]>='a'&&s->setup_id[i]<='f')))return ESP_ERR_INVALID_ARG;
    size_t n=0;while(n<sizeof(s->ssid)&&s->ssid[n]){if((unsigned char)s->ssid[n]<32)return ESP_ERR_INVALID_ARG;n++;}
    size_t p=0;while(p<sizeof(s->wifi_password)&&s->wifi_password[p]){if((unsigned char)s->wifi_password[p]<32||(unsigned char)s->wifi_password[p]>126)return ESP_ERR_INVALID_ARG;p++;}
    if(!n||n>=sizeof(s->ssid)||p>=sizeof(s->wifi_password)||
       (*s->wifi_password&&strlen(s->wifi_password)<8)||!ascii(s->mqtt_username,sizeof(s->mqtt_username),false)||
       !ascii(s->mqtt_password,sizeof(s->mqtt_password),false)||!ascii(s->tts_app_id,sizeof(s->tts_app_id),false)||
       !ascii(s->tts_api_key,sizeof(s->tts_api_key),false)||!ascii(s->tts_api_secret,sizeof(s->tts_api_secret),false)||
       !ascii(s->tts_voice,sizeof(s->tts_voice),false))return ESP_ERR_INVALID_ARG;
    return ESP_OK;
}
esp_err_t nus_init(void){
    memset(&current,0,sizeof(current));present=valid=false;
    nvs_handle_t h;esp_err_t e=nvs_open("ff_user_v1",NVS_READONLY,&h);
    if(e==ESP_ERR_NVS_NOT_FOUND)return ESP_OK;
    if(e!=ESP_OK){present=true;return e;}
    size_t n=sizeof(current);e=nvs_get_blob(h,"settings",&current,&n);nvs_close(h);
    if(e==ESP_ERR_NVS_NOT_FOUND)return ESP_OK;
    present=true;
    if(e==ESP_OK&&n==sizeof(current)&&memchr(current.setup_id,0,sizeof(current.setup_id))&&nus_validate(&current)==ESP_OK){valid=true;return ESP_OK;}
    memset(&current,0,sizeof(current));return ESP_FAIL;
}
const nus_settings_t *nus_get(void){return present?&current:NULL;}
bool nus_configured(void){return valid;}
esp_err_t nus_install(const nus_settings_t *s){
    if(present)return ESP_ERR_INVALID_STATE;
    esp_err_t e=nus_validate(s);if(e!=ESP_OK)return e;
    nvs_handle_t h;e=nvs_open("ff_user_v1",NVS_READWRITE,&h);if(e!=ESP_OK)return e;
    e=nvs_set_blob(h,"settings",s,sizeof(*s));if(e==ESP_OK)e=nvs_commit(h);nvs_close(h);
    /* An uncertain commit is never retried in this boot. Read status after reboot. */
    present=true;if(e==ESP_OK){current=*s;valid=true;}return e;
}
