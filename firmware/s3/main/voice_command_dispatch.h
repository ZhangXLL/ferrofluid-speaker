#pragma once

#include "esp_err.h"

/* Stable local command IDs shared by MultiNet and the dispatcher. */
enum ferrofluid_voice_command_id {
    FERROFLUID_VOICE_COMMAND_PLAY = 1,
    FERROFLUID_VOICE_COMMAND_PAUSE = 2,
    FERROFLUID_VOICE_COMMAND_NEXT = 3,
    FERROFLUID_VOICE_COMMAND_PREVIOUS = 4,
};

/* Maps one recognized local command to the existing UART/AVRCP path. */
esp_err_t ferrofluid_voice_dispatch_local(int command_id);
