/* 由 tools/generate-device-catalog.py 生成；请修改JSON清单。 */
#define DEVICE_CATALOG_REVISION "1c3840448afb0373"
static const device_catalog_entry_t s_catalog[] = {
    {"demo_switch", "模拟开关（不是实际电器）", "input_boolean", "input_boolean.ferrofluid_demo_switch", DEVICE_CAP_TURN_ON | DEVICE_CAP_TURN_OFF, true, DEVICE_BACKEND_HA, 0},
    {"desk_lamp", "台灯", "ir", "", DEVICE_CAP_TOGGLE, false, DEVICE_BACKEND_IR, 1},
};
