#pragma once
/* WROOM-32D: separate from I2S 25/26/27, UART16/17, SPI13/14/21/22/23. */
#define BOARD_IR_RX_GPIO 33
#define BOARD_IR_TX_GPIO 32
/* WROOM GPIO18, not S3 GPIO18 (which drives the magnet). */
#define BOARD_IR_TX_SECONDARY_GPIO 18
/* Classic ESP32 has 64 symbols/block and no RX ping-pong or DMA. RX is
 * allocated first: five blocks hold the entire 257-symbol user buffer.
 * One further block is TX. Full/truncated user buffers are rejected. */
#define BOARD_IR_RX_MEM_SYMBOLS 320
#define BOARD_IR_TX_MEM_SYMBOLS 64
