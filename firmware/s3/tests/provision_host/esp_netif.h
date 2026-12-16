#pragma once
#include "esp_err.h"
#include <stdint.h>
typedef int esp_netif_t;
typedef struct { uint32_t addr; } mock_ip_t;
typedef struct { mock_ip_t ip; } esp_netif_ip_info_t;
#define IPSTR "%u.%u.%u.%u"
#define IP2STR(x) 192U, 168U, 1U, 123U
esp_err_t esp_netif_init(void);
esp_netif_t *esp_netif_create_default_wifi_sta(void);
esp_netif_t *esp_netif_create_default_wifi_ap(void);
esp_err_t esp_netif_get_ip_info(esp_netif_t *, esp_netif_ip_info_t *);
