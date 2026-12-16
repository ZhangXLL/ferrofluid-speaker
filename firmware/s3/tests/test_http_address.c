#include <assert.h>
#include <stdio.h>
#define CONFIG_LWIP_IPV6 1
#include "http_address.h"

int main(void)
{
    const uint8_t ap_bytes[4] = {192, 168, 4, 1};
    uint32_t ap;
    memcpy(&ap, ap_bytes, sizeof(ap));
    struct sockaddr_in ipv4 = {0};
    ipv4.sin_family = AF_INET;
    ipv4.sin_addr.s_addr = ap;
    assert(http_address_matches_ipv4((struct sockaddr *)&ipv4, sizeof(ipv4), ap));
    ipv4.sin_addr.s_addr ^= 1;
    assert(!http_address_matches_ipv4((struct sockaddr *)&ipv4, sizeof(ipv4), ap));

    struct sockaddr_storage storage = {0};
    struct sockaddr_in6 *ipv6 = (struct sockaddr_in6 *)&storage;
    ipv6->sin6_family = AF_INET6;
    uint8_t *bytes = (uint8_t *)&ipv6->sin6_addr;
    bytes[10] = bytes[11] = 0xff;
    memcpy(bytes + 12, ap_bytes, sizeof(ap_bytes));
    assert(http_address_matches_ipv4((struct sockaddr *)&storage, sizeof(*ipv6), ap));
    /* The old implementation allocated only sockaddr_in and rejected this case. */
    assert(!http_address_matches_ipv4((struct sockaddr *)&storage, sizeof(struct sockaddr_in), ap));
    bytes[15] = 2;
    assert(!http_address_matches_ipv4((struct sockaddr *)&storage, sizeof(*ipv6), ap));
    bytes[15] = 1; bytes[0] = 0x20;
    assert(!http_address_matches_ipv4((struct sockaddr *)&storage, sizeof(*ipv6), ap));
    assert(!http_address_matches_ipv4(NULL, 0, ap));
    puts("HTTP 地址测试通过：IPv4、IPv6 映射、错误地址及截断地址。");
    return 0;
}
