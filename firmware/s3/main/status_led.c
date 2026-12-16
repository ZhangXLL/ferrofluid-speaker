#include "status_led.h"

#include "sdkconfig.h"
#include "driver/gpio.h"
#include "esp_log.h"

static const char *TAG = "status_led";
static bool s_enabled;
static bool s_level;
static status_led_state_t s_state;
static uint32_t s_tick_count;

static void write_level(bool on)
{
    if (!s_enabled) {
        return;
    }

#if CONFIG_FERROFLUID_STATUS_LED_ACTIVE_LOW
    gpio_set_level(CONFIG_FERROFLUID_STATUS_LED_GPIO, on ? 0 : 1);
#else
    gpio_set_level(CONFIG_FERROFLUID_STATUS_LED_GPIO, on ? 1 : 0);
#endif
    s_level = on;
}

esp_err_t status_led_init(void)
{
    s_state = STATUS_LED_BOOTING;
#if CONFIG_FERROFLUID_STATUS_LED_GPIO < 0
    ESP_LOGW(TAG, "status LED disabled; set CONFIG_FERROFLUID_STATUS_LED_GPIO after confirming board wiring");
    s_enabled = false;
    return ESP_OK;
#else
    gpio_config_t config = {
        .pin_bit_mask = 1ULL << CONFIG_FERROFLUID_STATUS_LED_GPIO,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    esp_err_t ret = gpio_config(&config);
    if (ret == ESP_OK) {
        s_enabled = true;
        write_level(false);
        ESP_LOGI(TAG, "status LED initialized on GPIO %d", CONFIG_FERROFLUID_STATUS_LED_GPIO);
    }
    return ret;
#endif
}

void status_led_set(status_led_state_t state)
{
    s_state = state;
    s_tick_count = 0;
    ESP_LOGI(TAG, "state -> %d", state);
}

void status_led_tick(void)
{
    if (!s_enabled) {
        return;
    }

    s_tick_count++;
    bool should_toggle = false;
    switch (s_state) {
    case STATUS_LED_BOOTING: should_toggle = (s_tick_count % 5U) == 0U; break;
    case STATUS_LED_WIFI_CONNECTING: should_toggle = (s_tick_count % 2U) == 0U; break;
    case STATUS_LED_ERROR: should_toggle = true; break;
    case STATUS_LED_READY:
    case STATUS_LED_WIFI_CONNECTED:
        if (s_level) write_level(false);
        return;
    }
    if (should_toggle) write_level(!s_level);
}
