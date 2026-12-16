#ifdef HTTP_STATUS_HOST_TEST
#include "../tests/http_status_host.h"
#else
#include "http_status.h"

#include <stdio.h>
#include <string.h>
#include <sys/time.h>

#include "app_config.h"
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
#include "asr_capture.h"
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
#include "dialog_session.h"
#endif
#endif
#include "esp_check.h"
#include "esp_heap_caps.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "system_state.h"
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
#include "device_bridge.h"
#include <sys/time.h>
#endif
#if CONFIG_FERROFLUID_MQTT_ENABLED
#include "mqtt_manager.h"
#endif
#endif /* HTTP_STATUS_HOST_TEST */
#if CONFIG_FERROFLUID_PROVISIONING_ENABLED
#include "wifi_provision.h"
#include "network_pairing_runtime.h"
#include <stdlib.h>
#include "cJSON.h"
#include "lwip/sockets.h"
#include "http_address.h"

extern const unsigned char provision_html_start[] asm("_binary_provision_html_start");
extern const unsigned char provision_html_end[] asm("_binary_provision_html_end");

/* Restrict setup to connections addressed to the AP interface, not LAN clients. */
static bool ap_request(httpd_req_t *request)
{
    wifi_provision_status_t status;
    wifi_provision_get_status(&status);
    if (!status.session_open || !status.seconds_left) return false;
    struct sockaddr_storage local = {0};
    socklen_t length = sizeof(local);
    if (getsockname(httpd_req_to_sockfd(request), (struct sockaddr *)&local, &length) != 0) return false;
    esp_netif_ip_info_t info;
    esp_netif_t *ap = esp_netif_get_handle_from_ifkey("WIFI_AP_DEF");
    if (!ap || esp_netif_get_ip_info(ap, &info) != ESP_OK ||
        !http_address_matches_ipv4((const struct sockaddr *)&local, length, info.ip.addr)) return false;
    char host[40];
    if (httpd_req_get_hdr_value_str(request, "Host", host, sizeof(host)) != ESP_OK) return false;
    return strcmp(host, "192.168.4.1") == 0 || strcmp(host, "192.168.4.1:80") == 0;
}

static esp_err_t send_json(httpd_req_t *request, cJSON *value)
{
    if (!value) return ESP_ERR_NO_MEM;
    char *body = cJSON_PrintUnformatted(value);
    cJSON_Delete(value);
    if (!body) return ESP_ERR_NO_MEM;
    httpd_resp_set_type(request, "application/json; charset=utf-8");
    httpd_resp_set_hdr(request, "Cache-Control", "no-store");
    esp_err_t err = httpd_resp_send(request, body, HTTPD_RESP_USE_STRLEN);
    cJSON_free(body);
    return err;
}

static esp_err_t provision_status_handler(httpd_req_t *request)
{
    if (!ap_request(request)) return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, "请连接音响热点并开启有效配网会话");
    wifi_provision_status_t s;
    wifi_provision_get_status(&s);
    cJSON *json = cJSON_CreateObject();
    if (!json) return ESP_ERR_NO_MEM;
    cJSON_AddStringToObject(json, "state", s.state);
    cJSON_AddStringToObject(json, "error", s.error);
    cJSON_AddStringToObject(json, "token", s.token);
    cJSON_AddStringToObject(json, "ip", s.ip);
    cJSON_AddBoolToObject(json, "session_open", s.session_open);
    cJSON_AddBoolToObject(json, "busy", s.busy);
    cJSON_AddBoolToObject(json, "has_active", s.has_active);
    cJSON_AddNumberToObject(json, "seconds_left", s.seconds_left);
    cJSON_AddNumberToObject(json, "request_id", s.request_id);
    return send_json(request, json);
}

static esp_err_t provision_submit_handler(httpd_req_t *request)
{
    if (!ap_request(request)) return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, "请连接音响热点并开启有效配网会话");
    char origin[64], token[40], content_type[64];
    if (httpd_req_get_hdr_value_str(request, "Origin", origin, sizeof(origin)) != ESP_OK ||
        (strcmp(origin, "http://192.168.4.1") && strcmp(origin, "http://192.168.4.1:80")) ||
        httpd_req_get_hdr_value_str(request, "X-Provision-Token", token, sizeof(token)) != ESP_OK ||
        httpd_req_get_hdr_value_str(request, "Content-Type", content_type, sizeof(content_type)) != ESP_OK ||
        strcmp(content_type, "application/json") != 0)
        return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, "配网请求来源或格式无效");
    wifi_provision_status_t status;
    wifi_provision_get_status(&status);
    if (strcmp(token, status.token) != 0) return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, "配网会话无效，请刷新页面");
    if (request->content_len <= 0 || request->content_len > 768)
        return httpd_resp_send_err(request, HTTPD_400_BAD_REQUEST, "请求长度无效");
    char body[769] = {0};
    size_t received = 0;
    while (received < request->content_len) {
        int count = httpd_req_recv(request, body + received, request->content_len - received);
        if (count <= 0) return httpd_resp_send_err(request, HTTPD_400_BAD_REQUEST, "请求接收不完整，请重试");
        received += count;
    }
    /* Reject embedded NUL and trailing garbage, including escaped NUL in secrets. */
    if (strlen(body) != received || strstr(body, "\\u0000"))
        return httpd_resp_send_err(request, HTTPD_400_BAD_REQUEST, "配置数据格式无效");
    cJSON *json = cJSON_ParseWithOpts(body, NULL, true);
    wifi_credentials_t credentials = {0};
    const cJSON *ssid = cJSON_GetObjectItemCaseSensitive(json, "ssid");
    const cJSON *password = cJSON_GetObjectItemCaseSensitive(json, "password");
    bool valid = cJSON_IsObject(json) && cJSON_IsString(ssid) && cJSON_IsString(password) &&
                 strlen(ssid->valuestring) <= 32 && strlen(password->valuestring) <= 64;
    if (valid) {
        strlcpy(credentials.ssid, ssid->valuestring, sizeof(credentials.ssid));
        strlcpy(credentials.password, password->valuestring, sizeof(credentials.password));
        valid = wifi_credentials_valid(&credentials);
    }
    cJSON_Delete(json);
    memset(body, 0, sizeof(body));
    if (!valid) return httpd_resp_send_err(request, HTTPD_400_BAD_REQUEST, "Wi-Fi 名称或密码格式无效");
    uint32_t request_id = 0;
    esp_err_t err = wifi_provision_submit(&credentials, token, &request_id);
    memset(&credentials, 0, sizeof(credentials));
    if (err != ESP_OK) return httpd_resp_send_err(request, HTTPD_400_BAD_REQUEST, "配网正在处理中或会话已过期");
    cJSON *response = cJSON_CreateObject();
    if (!response) return ESP_ERR_NO_MEM;
    cJSON_AddNumberToObject(response, "request_id", request_id);
    httpd_resp_set_status(request, "202 Accepted");
    return send_json(request, response);
}


typedef struct {const char *body;const char *token;char *reply;} provision_setup_job_t;
static void provision_setup_run(void *context){
    provision_setup_job_t *job=context;
    wifi_provision_status_t status;wifi_provision_get_status(&status);
    if(status.session_open&&status.seconds_left&&!strcmp(status.token,job->token))
        job->reply=npr_provision_request(job->body,job->token);
}
static esp_err_t provision_setup_handler(httpd_req_t *request){
    if(!ap_request(request))return httpd_resp_send_err(request,HTTPD_403_FORBIDDEN,"AP session required");
    char origin[64],token[40],content_type[64];wifi_provision_status_t status;
    wifi_provision_get_status(&status);
    if(httpd_req_get_hdr_value_str(request,"Origin",origin,sizeof(origin))!=ESP_OK||
       (strcmp(origin,"http://192.168.4.1")&&strcmp(origin,"http://192.168.4.1:80"))||
       httpd_req_get_hdr_value_str(request,"X-Provision-Token",token,sizeof(token))!=ESP_OK||
       strcmp(token,status.token)||
       httpd_req_get_hdr_value_str(request,"Content-Type",content_type,sizeof(content_type))!=ESP_OK||
       strcmp(content_type,"application/json"))
        return httpd_resp_send_err(request,HTTPD_403_FORBIDDEN,"AP token required");
    if(request->content_len<=0||request->content_len>NPR_CONSOLE_BYTES-8)
        return httpd_resp_send_err(request,HTTPD_400_BAD_REQUEST,"Invalid frame length");
    char *body=heap_caps_calloc(1,request->content_len+1,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!body)return ESP_ERR_NO_MEM;
    size_t received=0;bool complete=true;
    while(received<(size_t)request->content_len){
        int n=httpd_req_recv(request,body+received,request->content_len-received);
        if(n<=0){complete=false;break;}received+=(size_t)n;
    }
    if(!complete||strlen(body)!=received){
        memset(body,0,request->content_len);free(body);
        return httpd_resp_send_err(request,HTTPD_400_BAD_REQUEST,"Incomplete frame");
    }
    /* NVS and Security2 use the existing internal worker, never the HTTP PSRAM stack. */
    provision_setup_job_t job={body,token,NULL};
    esp_err_t result=wifi_provision_run_storage_job(provision_setup_run,&job);
    memset(body,0,request->content_len);free(body);memset(token,0,sizeof(token));
    if(result!=ESP_OK||!job.reply){free(job.reply);return httpd_resp_send_err(request,HTTPD_500_INTERNAL_SERVER_ERROR,"Setup unavailable");}
    httpd_resp_set_type(request,"application/json; charset=utf-8");
    httpd_resp_set_hdr(request,"Cache-Control","no-store");
    result=httpd_resp_send(request,job.reply,HTTPD_RESP_USE_STRLEN);
    memset(job.reply,0,strlen(job.reply));cJSON_free(job.reply);return result;
}

static esp_err_t provision_scan_handler(httpd_req_t *request)
{
    if (!ap_request(request)) return httpd_resp_send_err(request, HTTPD_403_FORBIDDEN, "请连接音响热点并开启有效配网会话");
    char query[32];
    if (httpd_req_get_url_query_str(request, query, sizeof(query)) == ESP_OK && strcmp(query, "start=1") == 0)
        (void)wifi_provision_scan();
    char ssids[16][33]; int8_t rssi[16]; bool scanning;
    unsigned count = wifi_provision_scan_results(ssids, rssi, 16, &scanning);
    cJSON *response = cJSON_CreateObject();
    if (!response) return ESP_ERR_NO_MEM;
    cJSON_AddBoolToObject(response, "scanning", scanning);
    cJSON *networks = cJSON_AddArrayToObject(response, "networks");
    for (unsigned i = 0; networks && i < count; i++) {
        cJSON *network = cJSON_CreateObject();
        if (!network) break;
        cJSON_AddStringToObject(network, "ssid", ssids[i]);
        cJSON_AddNumberToObject(network, "rssi", rssi[i]);
        cJSON_AddItemToArray(networks, network);
    }
    return send_json(request, response);
}
#endif

static const char *TAG = "http_status";
static httpd_handle_t s_server;

static esp_err_t status_page_handler(httpd_req_t *request)
{
#if CONFIG_FERROFLUID_PROVISIONING_ENABLED
    if (ap_request(request)) {
        httpd_resp_set_type(request, "text/html; charset=utf-8");
        httpd_resp_set_hdr(request, "Cache-Control", "no-store");
        httpd_resp_set_hdr(request, "X-Frame-Options", "DENY");
        httpd_resp_set_hdr(request, "Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'");
        return httpd_resp_send(request, (const char *)provision_html_start,
                               provision_html_end - provision_html_start - 1);
    }
#endif
    static const char page[] =
        "<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>磁流体音响 · 设备状态</title><h1>磁流体音响</h1>"
        "<h2>设备状态</h2><pre id=\"status\">正在读取状态…</pre>"
        "<script>fetch('/api/status').then(r=>r.json()).then(v=>"
        "{const modes={ready:'就绪',booting:'启动中',wifi_connecting:'连接中',"
        "wifi_connected:'已联网',degraded:'部分功能不可用'};"
        "document.querySelector('#status').textContent='固件版本：'+v.version+'\\n运行状态：'+(modes[v.mode]||v.mode)"
        "+'\\n家庭 Wi-Fi：'+(v.wifi_connected?'已连接':'未连接')+'\\n设备地址：'+v.ip"
        "+'\\n可用内存：'+v.free_heap+' 字节'"
        "+(v.mqtt?'\\nMQTT：'+(!v.mqtt.configured?'未配置':v.mqtt.connected?'已连接':'未连接')"
        "+'\\n网络校时：'+(v.mqtt.clock_valid?'有效':'等待同步')"
        "+'\\n设备编号：'+v.mqtt.device_id+'\\n会话代数：'+v.mqtt.generation:'')})"
        ".catch(()=>document.querySelector('#status').textContent='状态读取失败，请刷新页面')</script>";
    httpd_resp_set_type(request, "text/html; charset=utf-8");
    return httpd_resp_send(request, page, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t status_json_handler(httpd_req_t *request)
{
    esp_netif_t *netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    esp_netif_ip_info_t ip_info = { 0 };
    if (netif) (void)esp_netif_get_ip_info(netif, &ip_info);

    EventBits_t bits = xEventGroupGetBits(system_state_event_group());
    char body[768];
    int length = snprintf(body, sizeof(body),
                          "{\"version\":\"%s\",\"mode\":\"%s\","
                          "\"wifi_connected\":%s,\"wifi_failed\":%s,"
                          "\"ip\":\"%u.%u.%u.%u\",\"free_heap\":%u}",
                          APP_VERSION,
                          system_state_mode_name(system_state_get_mode()),
                          (bits & SYSTEM_STATE_WIFI_CONNECTED_BIT) ? "true" : "false",
                          (bits & SYSTEM_STATE_WIFI_FAILED_BIT) ? "true" : "false",
                          IP2STR(&ip_info.ip),
                          (unsigned)esp_get_free_heap_size());
    if (length < 0 || (size_t)length >= sizeof(body)) return ESP_ERR_NO_MEM;
#if CONFIG_FERROFLUID_MQTT_ENABLED
    mqtt_manager_status_t mqtt;
    mqtt_manager_get_status(&mqtt);
    struct timeval tv={0};
    bool sampled=mqtt.clock_valid && gettimeofday(&tv,NULL)==0;
    int64_t now_unix_ms=sampled?(int64_t)tv.tv_sec*1000+tv.tv_usec/1000:0;
    int appended = snprintf(body + length - 1, sizeof(body) - length + 1,
        ",\"mqtt\":{\"configured\":%s,\"connected\":%s,\"clock_valid\":%s,"
        "\"device_id\":\"%s\",\"session_id\":\"%s\",\"generation\":%lu,"
        "\"received\":%lu,\"rejected\":%lu,\"dropped_results\":%lu,\"now_unix_ms\":%lld}}",
        mqtt.configured ? "true" : "false", mqtt.connected ? "true" : "false",
        mqtt.clock_valid ? "true" : "false", mqtt.device_id, mqtt.session_id,
        (unsigned long)mqtt.generation, (unsigned long)mqtt.received,
        (unsigned long)mqtt.rejected, (unsigned long)mqtt.dropped_results,(long long)now_unix_ms);
    if (appended < 0 || (size_t)appended >= sizeof(body) - length + 1) return ESP_ERR_NO_MEM;
    length = length - 1 + appended;
#endif

    httpd_resp_set_type(request, "application/json; charset=utf-8");
    httpd_resp_set_hdr(request, "Cache-Control", "no-store");
    return httpd_resp_send(request, body, length);
}

#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
static esp_err_t devices_handler(httpd_req_t *request)
{
    mqtt_manager_status_t mqtt;mqtt_manager_get_status(&mqtt);
    struct timeval tv;gettimeofday(&tv,NULL);
    cJSON *json=device_bridge_snapshot(mqtt.clock_valid,(int64_t)tv.tv_sec*1000+tv.tv_usec/1000);
    if(!json)return ESP_ERR_NO_MEM;
    char *body=cJSON_PrintUnformatted(json);cJSON_Delete(json);
    if(!body)return ESP_ERR_NO_MEM;
    httpd_resp_set_type(request,"application/json; charset=utf-8");
    httpd_resp_set_hdr(request,"Cache-Control","no-store");
    esp_err_t err=httpd_resp_send(request,body,HTTPD_RESP_USE_STRLEN);cJSON_free(body);return err;
}
#endif

esp_err_t http_status_start(void)
{
    if (s_server) return ESP_OK;

    httpd_config_t config = HTTPD_DEFAULT_CONFIG();
    config.server_port = 80;
    config.max_uri_handlers = 8;
    config.stack_size = 6144;
    config.recv_wait_timeout = 3;
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
    config.max_uri_handlers = 10;
    config.send_wait_timeout = 2;
#endif
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
    config.max_uri_handlers=13;
#endif
    esp_err_t err = httpd_start(&s_server, &config);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "server start failed: %s", esp_err_to_name(err));
        return err;
    }

    const httpd_uri_t page_uri = {
        .uri = "/",
        .method = HTTP_GET,
        .handler = status_page_handler,
    };
    const httpd_uri_t json_uri = {
        .uri = "/api/status",
        .method = HTTP_GET,
        .handler = status_json_handler,
    };
    ESP_RETURN_ON_ERROR(httpd_register_uri_handler(s_server, &page_uri), TAG, "page handler failed");
    ESP_RETURN_ON_ERROR(httpd_register_uri_handler(s_server, &json_uri), TAG, "JSON handler failed");
#if CONFIG_FERROFLUID_AI_ASR_TEST_ENABLED
    ESP_RETURN_ON_ERROR(asr_capture_register_http(s_server),TAG,"ASR handlers failed");
#endif
#if CONFIG_FERROFLUID_AI_DIALOG_ENABLED
    ESP_RETURN_ON_ERROR(dialog_session_register_http(s_server),TAG,"Dialog handlers failed");
#endif
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    const httpd_uri_t devices_uri={.uri="/api/devices",.method=HTTP_GET,.handler=devices_handler};
    ESP_RETURN_ON_ERROR(httpd_register_uri_handler(s_server,&devices_uri),TAG,"设备目录接口注册失败");
#endif
#if CONFIG_FERROFLUID_PROVISIONING_ENABLED
    const httpd_uri_t setup_uris[] = {
        {.uri = "/api/provision/status", .method = HTTP_GET, .handler = provision_status_handler},
        {.uri = "/api/provision/wifi", .method = HTTP_POST, .handler = provision_submit_handler},
        {.uri = "/api/provision/setup", .method = HTTP_POST, .handler = provision_setup_handler},
        {.uri = "/api/wifi/scan", .method = HTTP_GET, .handler = provision_scan_handler},
    };
    for (unsigned i = 0; i < sizeof(setup_uris)/sizeof(setup_uris[0]); i++)
        ESP_RETURN_ON_ERROR(httpd_register_uri_handler(s_server, &setup_uris[i]), TAG, "setup handler failed");
#endif
    ESP_LOGI(TAG, "status page: http://<device-ip>/");
    return ESP_OK;
}
