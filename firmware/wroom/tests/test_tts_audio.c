#define CONFIG_FERROFLUID_TTS_ENABLED 1
#define TTS_HOST_TEST
static void tts_host_step(void);
#define main local_prompt_regression_main
#include "test_prompt_audio.c"
#undef main
static int64_t fake_ms;
static unsigned scenario;
static uint8_t voice[24000];
int64_t esp_timer_get_time(void) {return fake_ms*1000;}
static void tts_host_step(void)
{
    ++fake_ms;
    if(scenario==5 && writes==8) {
        tts_packet_t p={.type=TTS_CANCEL,.session=s_tts.session,.total=s_tts.total};
        assert(audio_sink_srv_tts_request(&p)==TTS_E_CANCEL);return;
    }
    if(scenario==6) {fake_ms+=1000;return;}
    if(s_tts.aborting||s_tts.ended)return;
    tts_packet_t p={.session=s_tts.session,.total=s_tts.total,.offset=s_tts.received};
    if(p.offset==p.total) {p.type=TTS_END;assert(!audio_sink_srv_tts_request(&p));return;}
    p.type=TTS_DATA;p.length=(uint16_t)(p.total-p.offset<512?p.total-p.offset:512);
    memcpy(p.payload,voice+p.offset,p.length);
    uint8_t err=audio_sink_srv_tts_request(&p);assert(!err||err==TTS_E_CAPACITY);
}
static void prepare(unsigned test)
{
    reset();memset(&s_tts,0,sizeof(s_tts));fake_ms=0;scenario=test;mode=test<4?test:0;
    tts_packet_t p={.type=TTS_BEGIN,.session=1000+test,.total=sizeof(voice),.length=4};
    tts_put32(p.payload,tts_crc(voice,sizeof(voice)));
    assert(!audio_sink_srv_tts_request(&p));assert(s_busy&&!s_accept);
    assert(audio_sink_srv_prompt_request(99,1)==ESP_FAIL&&last_status==2);
    last_event=last_status=0;
}
int main(void)
{
    for(unsigned i=0;i<sizeof(voice);i+=2)tts_put16(voice+i,(uint16_t)((i%1000)*20));
    for(unsigned test=0;test<4;++test) {
        prepare(test);int16_t last[2]={123,-123};
        assert(play_tts(44100,last)==ESP_OK);
        assert(s_tts.state==TTS_DONE&&s_tts.consumed==sizeof(voice)&&!s_busy&&!s_accept);
        assert(zero_frames>=960&&waits>=35);
        if(test==1||test==2)assert(!s_stream);
        if(test==3)assert(s_rate==48000&&s_channels==1);
        unsigned old_writes=writes;
        tts_packet_t p={.type=TTS_BEGIN,.session=1000+test,.total=sizeof(voice),.length=4};
        tts_put32(p.payload,tts_crc(voice,sizeof(voice)));
        assert(!audio_sink_srv_tts_request(&p)&&s_tts.state==TTS_DONE&&writes==old_writes&&!s_busy);
    }
    prepare(5);int16_t last[2]={0};assert(play_tts(44100,last)==ESP_OK);
    assert(s_tts.state==TTS_FAILED&&s_tts.error==TTS_E_CANCEL&&!s_busy&&zero_frames>=960);
    prepare(6);assert(play_tts(44100,last)==ESP_OK);
    assert(s_tts.state==TTS_FAILED&&s_tts.error==TTS_E_TIMEOUT&&!s_busy);
    prepare(7);fail_write=1;assert(play_tts(44100,last)==ESP_FAIL);
    reset();memset(&s_tts,0,sizeof(s_tts));assert(audio_sink_srv_prompt_request(55,1)==ESP_OK);
    tts_packet_t p={.type=TTS_BEGIN,.session=999,.total=sizeof(voice),.length=4};tts_put32(p.payload,tts_crc(voice,sizeof(voice)));
    assert(audio_sink_srv_tts_request(&p)==TTS_E_BUSY&&s_tts.state==TTS_IDLE&&s_session==55);
    s_mutex=NULL;audio_sink_srv_tts_reply(&p,0);assert(p.type==TTS_REPLY&&p.error==TTS_E_AUDIO);
    puts("WROOM 实际播放代码：流式播放、提示音互斥、DMA尾音、暂停/断开/格式更新、终态不重播、取消、断流和I2S错误检测通过");
    return 0;
}
