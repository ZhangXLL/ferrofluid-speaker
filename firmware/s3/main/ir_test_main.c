#include <stdio.h>
#include <stdbool.h>
#include <string.h>
#include "board_pins.h"
#include "infrared.h"
#include "driver/gpio.h"
#include "esp_app_desc.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

void app_main(void)
{
    /* This separate main never initializes NVS, music, voice, SPI, Wi-Fi or MQTT. */
    ESP_ERROR_CHECK(gpio_set_level(BOARD_CANDIDATE_FERROFLUID_PWM_GPIO,0));
    ESP_ERROR_CHECK(gpio_set_direction(BOARD_CANDIDATE_FERROFLUID_PWM_GPIO,GPIO_MODE_OUTPUT));
    ESP_ERROR_CHECK(gpio_set_level(BOARD_IR_TX_GPIO,0));
    ESP_ERROR_CHECK(gpio_set_direction(BOARD_IR_TX_GPIO,GPIO_MODE_OUTPUT));
    ESP_LOGI("ir_test","%s RX=%d TX=%d；线圈LOW；不会自动发射",
        esp_app_get_description()->version,BOARD_IR_RX_GPIO,BOARD_IR_TX_GPIO);
    esp_err_t err=infrared_init();
    if (err!=ESP_OK) {ESP_LOGE("ir_test","初始化失败=%s",esp_err_to_name(err));return;}
    puts("Commands: ir_learn / ir_send / ir_status / ir_dump / ir_cancel / ir_clear（RAM单帧，重启丢失）");
    char line[48];size_t used=0;bool overflow=false;
    while (true) {
        int c=getchar();
        if (c==EOF) {clearerr(stdin);vTaskDelay(pdMS_TO_TICKS(20));continue;}
        if (c=='\r' || c=='\n') {
            if (!used && !overflow) continue;
            line[used]=0;
            if (overflow || !infrared_console(line)) puts("未知或过长命令：使用ir_learn/ir_send/ir_status/ir_dump/ir_cancel/ir_clear");
            used=0;overflow=false;
        } else if (c==8 || c==127) {if(used)--used;}
        else if (used<sizeof(line)-1) line[used++]=(char)c;
        else overflow=true;
    }
}
