#pragma once
#include <stdbool.h>
#include "esp_err.h"
esp_err_t network_legacy_mqtt_readdress(const char *ip);
bool network_legacy_mqtt_address_current(const char *ip);
