/* Included in the existing MQTT owner: keep its account, queues and callbacks. */
#include "network_legacy_mqtt.h"
static char legacy_current_ip[16];
bool network_legacy_mqtt_address_current(const char *ip){return *ip&&!strcmp(ip,legacy_current_ip);}
esp_err_t network_legacy_mqtt_readdress(const char *ip){
    if(network_legacy_mqtt_address_current(ip))return ESP_OK;
    if(!s_client||!s_legacy_readdress_plain||s_starting||esp_mqtt_client_get_outbox_size(s_client)>0||
       (s_results&&uxQueueMessagesWaiting(s_results)>0))
        return ESP_ERR_INVALID_STATE;
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    if(s_bridge_jobs&&uxQueueMessagesWaiting(s_bridge_jobs)>0)return ESP_ERR_INVALID_STATE;
#endif
    char uri[40];snprintf(uri,sizeof(uri),"mqtt://%s:1884",ip);
    /* Invalidate the old command generation before changing its transport. */
    set_offline();
    esp_err_t error=esp_mqtt_client_stop(s_client);
    if(error!=ESP_OK)return error;
    error=esp_mqtt_client_set_uri(s_client,uri);
    if(error!=ESP_OK)return error;
    error=esp_mqtt_client_start(s_client);
    if(error==ESP_OK)snprintf(legacy_current_ip,sizeof(legacy_current_ip),"%s",ip);
    return error;
}
