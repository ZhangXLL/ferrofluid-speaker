#include "device_catalog.h"

#include <string.h>
#include "sdkconfig.h"
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
#include "ir_library_manager.h"
#endif

/* 编译期审查目录；IR发送确认不能证明物理状态。 */
#include "device_catalog_generated.h"

void device_catalog_init(void) {}

size_t device_catalog_count(void) { return sizeof(s_catalog) / sizeof(s_catalog[0]); }

const device_catalog_entry_t *device_catalog_get(size_t index)
{
    return index < device_catalog_count() ? &s_catalog[index] : NULL;
}

const device_catalog_entry_t *device_catalog_find(const char *id)
{
    if (!id) return NULL;
    for (size_t i = 0; i < device_catalog_count(); ++i)
        if (!strcmp(s_catalog[i].id, id)) return &s_catalog[i];
    return NULL;
}

bool device_catalog_allows(const char *id, const char *action)
{
#if CONFIG_FERROFLUID_IR_LIBRARY_ENABLED
    uint8_t code;uint32_t rev,crc;
    if(action&&!strcmp(action,"toggle")&&ir_library_manager_resolve(id,&code,&rev,&crc))return true;
#endif
    const device_catalog_entry_t *entry = device_catalog_find(id);
    if (!entry || !action) return false;
    if (entry->backend == DEVICE_BACKEND_IR) {
#if CONFIG_FERROFLUID_IR_BACKEND_ENABLED
        return !strcmp(action,"toggle") && (entry->capabilities & DEVICE_CAP_TOGGLE);
#else
        return false;
#endif
    }
#if CONFIG_FERROFLUID_DEVICE_BRIDGE_ENABLED
    if (!strcmp(action, "turn_on")) return (entry->capabilities & DEVICE_CAP_TURN_ON) != 0;
    if (!strcmp(action, "turn_off")) return (entry->capabilities & DEVICE_CAP_TURN_OFF) != 0;
#endif
    return false;
}

const char *device_catalog_hash(void)
{
    /* Stable identifier for the compiled authorization list, not a secret. */
    return DEVICE_CATALOG_REVISION;
}
