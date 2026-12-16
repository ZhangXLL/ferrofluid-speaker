#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define DEVICE_CATALOG_MAX 8
#define DEVICE_ID_BYTES 33
#define DEVICE_DOMAIN_BYTES 17
#define DEVICE_CATALOG_HASH_BYTES 17

typedef enum {
    DEVICE_CAP_TURN_ON = 1u << 0,
    DEVICE_CAP_TURN_OFF = 1u << 1,
    DEVICE_CAP_TOGGLE = 1u << 2,
} device_capability_t;

typedef enum { DEVICE_BACKEND_HA = 0, DEVICE_BACKEND_IR = 1 } device_backend_t;

typedef struct {
    char id[DEVICE_ID_BYTES];
    char name[193];
    char domain[DEVICE_DOMAIN_BYTES];
    char entity_id[65];
    uint32_t capabilities;
    bool simulated;
    device_backend_t backend;
    uint8_t ir_code;
} device_catalog_entry_t;

void device_catalog_init(void);
size_t device_catalog_count(void);
const device_catalog_entry_t *device_catalog_get(size_t index);
const device_catalog_entry_t *device_catalog_find(const char *id);
bool device_catalog_allows(const char *id, const char *action);
const char *device_catalog_hash(void);
