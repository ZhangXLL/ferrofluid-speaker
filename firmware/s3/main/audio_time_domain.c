#include "audio_time_domain.h"
#include <math.h>
#include <string.h>
#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#endif

/* B级候选【待调参】：二阶Butterworth高通20Hz、低通200Hz，10ms RMS。
 * 左右声道独立滤波再合并功率，避免反相低音抵消。不抽取、不使用FFT。 */
#define BASS_HP_HZ 20.0f
#define BASS_LP_HZ 200.0f
#define RMS_WINDOW_MS 10
typedef struct { float b0,b1,b2,a1,a2,z1[2],z2[2]; } biquad_t;
static biquad_t hp, lp;
static uint32_t rate_hz, count, window_frames;
static float power, raw_power, peak;

/* 双线性变换系数，状态使用转置直接II型。 */
static void configure(biquad_t *b, float hz, bool high, uint32_t rate)
{
    memset(b, 0, sizeof(*b));
    float w = 6.28318530718f * hz / rate;
    float c = cosf(w), alpha = sinf(w) / 1.41421356237f;
    float a0 = 1 + alpha;
    b->b0 = (high ? 1+c : 1-c) / (2*a0);
    b->b1 = (high ? -(1+c) : 1-c) / a0;
    b->b2 = b->b0;
    b->a1 = -2*c/a0; b->a2 = (1-alpha)/a0;
}

static float filter(biquad_t *b, float x, unsigned ch)
{
    float y = b->b0*x+b->z1[ch];
    b->z1[ch] = b->b1*x-b->a1*y+b->z2[ch];
    b->z2[ch] = b->b2*x-b->a2*y;
    return y;
}

void audio_time_reset(uint32_t rate)
{
    rate_hz = rate; count = 0; power = raw_power = peak = 0;
    if (rate < 16000 || rate > 48000) { rate_hz = 0; return; }
    window_frames = rate * RMS_WINDOW_MS / 1000;
    configure(&hp, BASS_HP_HZ, true, rate);
    configure(&lp, BASS_LP_HZ, false, rate);
}

/* 仅在任务中调用；每10ms更新幅度，后级控制任务执行Attack/Release。 */
bool audio_time_push(const int16_t *pcm, size_t frames, audio_frame_metrics_t *out)
{
    if (!rate_hz || !pcm || !out) return false;
    bool ready = false;
    for (size_t i=0; i<frames; ++i) {
        for (unsigned ch=0; ch<2; ++ch) {
            float x=pcm[2*i+ch]/32768.0f;
            float y=filter(&lp, filter(&hp,x,ch),ch);
            power+=y*y; raw_power+=x*x; peak=fmaxf(peak,fabsf(x));
        }
        if (++count == window_frames) {
            *out=(audio_frame_metrics_t){.rms=sqrtf(raw_power/(2*count)),
                .low_rms=sqrtf(power/(2*count)), .peak=peak,.sample_rate=rate_hz};
            ready=isfinite(out->low_rms);
            count=0; power=raw_power=peak=0;
        }
    }
    return ready;
}

/* 内存合成自测：多采样率、低音、高音抑制、直流、反相双声道。 */
esp_err_t audio_time_self_test(void)
{
    const uint32_t rates[]={16000,32000,44100,48000};
    int16_t pcm[512];
    for (unsigned r=0;r<4;++r) {
        float reference=0;
        for (unsigned test=0;test<4;++test) {
            audio_time_reset(rates[r]);
            audio_frame_metrics_t m={0}; bool ready=false;
            for (unsigned offset=0;offset<rates[r];offset+=256) {
                for(unsigned i=0;i<256;++i) {
                    int16_t x=test==2 ? 10000 : (int16_t)(12000*sinf(
                        6.28318530718f*(test==1?1000:100)*(offset+i)/rates[r]));
                    pcm[2*i]=x; pcm[2*i+1]=test==3?-x:x;
                }
                ready=audio_time_push(pcm,256,&m)||ready;
#ifdef ESP_PLATFORM
                /* 合成数据不等待I2S，必须主动阻塞，让低优先级IDLE运行。
                 * 每16块休眠1 tick；仅自测让出CPU，实时滤波不插入延时。
                 * taskYIELD不能保证IDLE运行，手动喂狗也不能解决饥饿。 */
                if ((offset / 256 + 1) % 16 == 0) vTaskDelay(1);
#endif
            }
            if (!ready) return ESP_FAIL;
            if(test==0) reference=m.low_rms;
            if ((test==0 && (reference<0.20f || reference>0.30f)) ||
                (test==1 && m.low_rms>0.015f) ||
                (test==2 && m.low_rms>0.001f) ||
                (test==3 && fabsf(m.low_rms-reference)>0.001f)) return ESP_FAIL;
        }
    }
    audio_time_reset(44100);
    return ESP_OK;
}
