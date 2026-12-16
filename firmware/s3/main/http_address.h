#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "lwip/sockets.h"
#else
#include <winsock2.h>
#include <ws2tcpip.h>
#endif

static inline bool http_address_matches_ipv4(const struct sockaddr *address,
                                              size_t length, uint32_t expected)
{
    if (!address || length < sizeof(struct sockaddr)) return false;
    if (address->sa_family == AF_INET && length >= sizeof(struct sockaddr_in)) {
        return ((const struct sockaddr_in *)address)->sin_addr.s_addr == expected;
    }
#if CONFIG_LWIP_IPV6
    if (address->sa_family == AF_INET6 && length >= sizeof(struct sockaddr_in6)) {
        /* Dual-stack listeners report IPv4 clients as ::ffff:a.b.c.d. */
        static const uint8_t mapped_prefix[12] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0xff, 0xff};
        const uint8_t *bytes = (const uint8_t *)&((const struct sockaddr_in6 *)address)->sin6_addr;
        return memcmp(bytes, mapped_prefix, sizeof(mapped_prefix)) == 0 &&
               memcmp(bytes + sizeof(mapped_prefix), &expected, sizeof(expected)) == 0;
    }
#endif
    return false;
}
