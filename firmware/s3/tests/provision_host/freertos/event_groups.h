#pragma once
#include "FreeRTOS.h"
typedef uint32_t EventBits_t;
typedef void *EventGroupHandle_t;
EventBits_t xEventGroupClearBits(EventGroupHandle_t, EventBits_t);
EventBits_t xEventGroupSetBits(EventGroupHandle_t, EventBits_t);
