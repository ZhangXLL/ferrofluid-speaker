#pragma once

/*
 * ESP32-S3-WROOM-1 Core Board V1.4
 * Evidence: D:\esp\ESP32-S3-SCH-V1.4.pdf, sheet 1.
 *
 * GPIO48 is connected to the board's WS2812B RGB LED DIN. It is not a
 * conventional single-colour LED. Keep it out of audio and power-stage pin
 * assignments. GPIO19/20 are connected to the USB OTG D-/D+ nets; do not
 * assign them while native USB is required.
 *
 * 用户已确认4/5/7采样与18驱动，正式版启用音乐脉冲。
 * 2026-09-28确认I2S1语音候选引脚10/11/12可用；麦克风模块仍须实物验收。
 */

#define BOARD_RGB_LED_GPIO 48
#define BOARD_USB_OTG_DM_GPIO 19
#define BOARD_USB_OTG_DP_GPIO 20
#define BOARD_BOOT_STRAP_GPIO 0

/* WROOM: BCLK26 -> S3 GPIO4, WS25 -> GPIO5, DATA27 -> GPIO7.
 * GPIO27逻辑分配已由用户确认；实体接线仍【待确认】。GPIO6保持不接。
 * 2026-09-19用户确认S3 GPIO4/5/7及GPIO18，确认恒高可驱动电磁铁。
 * GPIO18经栅极电阻驱动IRLZ44N，不能直接驱动线圈；用户已确认音乐波动可用。
 */
#define BOARD_CANDIDATE_I2S_BCLK_GPIO 4
#define BOARD_CANDIDATE_I2S_WS_GPIO 5
#define BOARD_CANDIDATE_I2S_DATA_OUT_GPIO 6
#define BOARD_CANDIDATE_I2S_DATA_IN_GPIO 7
#define BOARD_CANDIDATE_FERROFLUID_PWM_GPIO 18

/* INMP441独立语音链：S3为I2S1主机，麦克风为从机发送器。 */
#define BOARD_VOICE_MIC_BCLK_GPIO 10
#define BOARD_VOICE_MIC_WS_GPIO 11
#define BOARD_VOICE_MIC_DATA_GPIO 12

/* 红外收发引脚（2026-10-19 锁定，2026-10-26 独立RMT测试入口）。
 * 接线表见 docs/hardware/tts-spi-ir-wiring.md。
 * RX 接 38kHz 解调接收头 OUT；TX 经三极管/MOSFET 驱动 IR LED，S3 不直驱。
 * 避开 4/5/7、18、10/11/12、1/2、0/19/20/48、26-37 及 TTS SPI 13-17。
 */
#define BOARD_IR_RX_GPIO 21
#define BOARD_IR_TX_GPIO 38
