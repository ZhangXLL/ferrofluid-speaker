#include "ir_codes.h"
typedef struct { uint8_t id; const int16_t *pulses; size_t count; } ir_code_record_t;
#include "ir_codes_generated.h"
bool ir_codes_load(uint8_t id,ir_frame_t *frame)
{
    if (!frame) return false;
    for (size_t i=0;i<sizeof(ir_codes)/sizeof(ir_codes[0]);++i) {
        const ir_code_record_t *record=&ir_codes[i];
        if (record->id!=id) continue;
        ir_frame_reset(frame);
        for (size_t j=0;j<record->count;++j) {
            int v=record->pulses[j];
            if (!ir_frame_append(frame,v<0,(unsigned)(v<0?-v:v))) return false;
        }
        return ir_frame_finish(frame);
    }
    return false;
}
