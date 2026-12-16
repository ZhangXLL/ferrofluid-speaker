#include "ferrofluid_envelope.h"
#include <math.h>

/* 无效输入立即复位；正常静音按 release 衰减，在噪声门以下准确归零。 */
uint16_t ferrofluid_envelope_step(ferrofluid_envelope_t *s, float rms,
    bool valid, float dt_ms, float gate, float full_scale,
    float attack_ms, float release_ms, float gamma, uint16_t ceiling)
{
    if (!s) return 0;
    if (!valid || !isfinite(rms) || rms < 0 || !isfinite(dt_ms) || dt_ms <= 0 ||
        !isfinite(gate) || gate < 0 || !isfinite(full_scale) || full_scale <= gate ||
        !isfinite(attack_ms) || attack_ms <= 0 || !isfinite(release_ms) || release_ms <= 0 ||
        !isfinite(gamma) || gamma <= 0) {
        s->envelope = 0;
        return 0;
    }
    if (!isfinite(s->envelope)) s->envelope = 0;
    float input = rms > gate ? rms : 0;
    float tau = input > s->envelope ? attack_ms : release_ms;
    s->envelope += (1 - expf(-dt_ms / tau)) * (input - s->envelope);
    if (s->envelope <= gate) {
        if (input == 0) s->envelope = 0;
        return 0;
    }
    float normalized = fminf(1, (s->envelope - gate) / (full_scale - gate));
    if (ceiling > 200) ceiling = 200;
    return (uint16_t)lroundf(powf(normalized, gamma) * ceiling);
}
