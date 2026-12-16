#pragma once
#include "ir_wire.h"
/* Additive protocol. Max64 bytes; no raw waveform supplied over management.
 * Request 64: version,op,challenge32,epoch32,tx32,id8,rev32,crc32,name[25],sequence32,deadline_ms32,reserved[8].
 * Reply 64: version,op,challenge32,epoch32,tx32,error8,state8,id8,rev32,crc32,
 * generation32,high_tx32,count16,sequence32,name[25]. All integers LE. */
enum { IL_WIRE_REQUEST=11,IL_WIRE_REPLY=12,IL_WIRE_EXECUTE=13,IL_WIRE_VERSION=1,
       IL_WIRE_BYTES=64,IL_EXEC_BYTES=28,IL_OP_BEGIN=1,IL_OP_STATUS,IL_OP_SAVE,IL_OP_BIND,
       IL_OP_GET,IL_OP_CANCEL,IL_OP_RENAME,IL_OP_DELETE,IL_OP_INFO };
