#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

/* Internal, pre-start API only. No HTTP handler or device command is attached.
 * Caller must assert no dialog/capture/pending business before each mutation.
 * First get_effective seals mutations until reboot, including failed startup.
 * Passwords are bounded NVS secrets, never diagnostic strings or JSON exports. */
#define NET_CONFIG_SCHEMA 1u
#define NET_CONFIG_BUSY ((esp_err_t)0x7a01)
#define NET_CONFIG_RESTART_REQUIRED ((esp_err_t)0x7a02)
#define NET_CONFIG_CONFLICT ((esp_err_t)0x7a03)
#define NET_CONFIG_CORRUPT ((esp_err_t)0x7a04)
#define NET_CONFIG_SCHEMA_UNSUPPORTED ((esp_err_t)0x7a05)
#define NET_CONFIG_UNCONFIGURED ((esp_err_t)0x7a06)
typedef enum { NET_ENABLED=0, NET_DISABLED=1, NET_REVOKED=2 } network_config_state_t;
typedef enum { NET_SOURCE_NONE=0, NET_SOURCE_RUNTIME=1, NET_SOURCE_DISABLED=2 } network_config_source_t;
typedef struct {
    uint32_t schema, revision;
    uint32_t subnet; /* IPv4 network in host order: 192.168.50.0 = 0xc0a83200 */
    uint8_t prefix, state, allow_plaintext, reserved;
    char device_id[13];
    char broker_uri[257];
    char username[65], password[129];
} network_config_t;
typedef struct { uint32_t revision, base_revision, slot, crc; } network_config_ticket_t;
esp_err_t network_config_validate(const network_config_t *config);
esp_err_t network_config_stage(const network_config_t *config, uint32_t expected_revision,
    bool business_busy, network_config_ticket_t *ticket);
esp_err_t network_config_activate(const network_config_ticket_t *ticket, bool business_busy);
/* Copies into caller-owned storage. Only UNCONFIGURED permits compile fallback.
 * Disabled/revoked succeeds with source DISABLED; errors never permit fallback. */
esp_err_t network_config_get_effective(network_config_t *config, network_config_source_t *source);
