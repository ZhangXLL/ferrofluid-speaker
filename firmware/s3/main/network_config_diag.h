#pragma once
#include <stdbool.h>
/* Read-only aggregate diagnostics, never exports NVS values or connection data. */
bool network_config_diag_console(const char *line);
