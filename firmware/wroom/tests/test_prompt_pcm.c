#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <math.h>
#include "prompt_pcm.h"

int main(void)
{
    FILE *file = fopen("components/a2dp_sink_int_codec_utils/assets/wozai.pcm", "rb");
    assert(file);
    assert(fseek(file, 0, SEEK_END) == 0);
    long bytes = ftell(file);
    assert(bytes > 16000 && bytes < 64000 && bytes % 2 == 0);
    rewind(file);
    uint8_t *pcm = malloc(bytes);
    assert(pcm && fread(pcm, 1, bytes, file) == (size_t)bytes);
    fclose(file);
    uint32_t rates[] = {16000, 32000, 44100, 48000};
    int source_peak = 0;
    for (long i = 0; i < bytes; i += 2) {
        int sample = (int16_t)((uint16_t)pcm[i] | (uint16_t)pcm[i + 1] << 8);
        if (abs(sample) > source_peak) source_peak = abs(sample);
    }
    for (unsigned r = 0; r < 4; ++r) {
        uint32_t frames = (uint64_t)(bytes / 2) * rates[r] / 16000;
        double sum = 0;
        int peak = 0;
        for (uint32_t i = 0; i < frames; ++i) {
            int sample = prompt_pcm_sample(pcm, bytes / 2, rates[r], i);
            int magnitude = abs(sample);
            if (magnitude > peak) peak = magnitude;
            sum += (double)sample * sample;
        }
        assert(peak > 1000 && peak < 32767);
        assert(peak <= source_peak);
        assert(sqrt(sum / frames) > 100);
        assert(prompt_pcm_sample(pcm, bytes / 2, rates[r], 0) == 0);
        assert(prompt_pcm_sample(pcm, bytes / 2, rates[r], frames) == 0);
        assert(prompt_pcm_sample(pcm, bytes / 2, rates[r], UINT32_MAX) == 0);
        printf("PCM %luHz: duration=%.3fs peak=%d rms=%.1f\n",
            (unsigned long)rates[r], (double)frames / rates[r], peak, sqrt(sum / frames));
    }
    assert(prompt_pcm_sample(pcm, 0, 44100, 0) == 0);
    assert(prompt_pcm_sample(pcm, bytes / 2, 0, 0) == 0);
    free(pcm);
    return 0;
}
