#pragma once
#include "esp_http_server.h"
#include "network_binding_routes.h"
#include "esp_https_server.h"
#include "mbedtls/x509_crt.h"
typedef struct {httpd_handle_t handle;nb_routes_t *routes;char *(*broker_request)(const char *);
    char *(*wake_request)(const char *);
    char *(*auto_request)(const char *);
    char *(*capture_request)(const char *);
    char *(*media_request)(const char *);
    char *(*manual_ir_request)(const char *);
    char *(*fluid_request)(const char *);
    esp_err_t (*capture_pcm)(httpd_req_t *,const char *);} nb_https_t;
esp_err_t nb_https_start(nb_https_t *,nb_routes_t *,const char *cert,const char *key,const char *ca,uint16_t port);
esp_err_t nb_https_stop(nb_https_t *);
bool nb_https_peer_matches(const mbedtls_x509_crt *,const nb_routes_t *);
