#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../main/avrcp_control.c"

static esp_avrc_ct_cb_t ct_callback;
static esp_avrc_tg_cb_t tg_callback;
static unsigned init_step, fail_step, ct_cleanup, tg_cleanup, replies, passthrough;
static uint8_t reported_volume;
static esp_err_t init_result(void) { return ++init_step==fail_step ? ESP_FAIL : ESP_OK; }
esp_err_t esp_avrc_ct_register_callback(esp_avrc_ct_cb_t callback)
{ ct_callback=callback;return init_result(); }
esp_err_t esp_avrc_ct_init(void) { return init_result(); }
esp_err_t esp_avrc_ct_deinit(void) { ++ct_cleanup;return ESP_OK; }
esp_err_t esp_avrc_tg_register_callback(esp_avrc_tg_cb_t callback)
{ tg_callback=callback;return init_result(); }
esp_err_t esp_avrc_tg_init(void) { return init_result(); }
esp_err_t esp_avrc_tg_deinit(void) { ++tg_cleanup;return ESP_OK; }
bool esp_avrc_rn_evt_bit_mask_operation(esp_avrc_bit_mask_op_t op, esp_avrc_rn_evt_cap_mask_t *events, esp_avrc_rn_event_ids_t id)
{ assert(op==ESP_AVRC_BIT_MASK_OP_SET);events->bits|=1u<<id;return true; }
esp_err_t esp_avrc_tg_set_rn_evt_cap(const esp_avrc_rn_evt_cap_mask_t *events)
{ assert(events->bits==(1u<<ESP_AVRC_RN_VOLUME_CHANGE));return init_result(); }
esp_err_t esp_avrc_tg_send_rn_rsp(esp_avrc_rn_event_ids_t id, esp_avrc_rn_rsp_t response, esp_avrc_rn_param_t *param)
{ assert(id==ESP_AVRC_RN_VOLUME_CHANGE && response==ESP_AVRC_RN_RSP_INTERIM);reported_volume=param->volume;++replies;return ESP_OK; }
esp_err_t esp_avrc_ct_send_passthrough_cmd(uint8_t label, uint8_t key, uint8_t state)
{ assert(label<16 && key==ESP_AVRC_PT_CMD_FORWARD);assert(state==(passthrough%2));++passthrough;return ESP_OK; }

static void phone_set(uint8_t value)
{
    esp_avrc_tg_cb_param_t param={0};param.set_abs_vol.volume=value;
    tg_callback(ESP_AVRC_TG_SET_ABSOLUTE_VOLUME_CMD_EVT,&param);
}
static void fill(int16_t *pcm, size_t frames)
{ for (size_t i=0;i<frames;++i) { pcm[2*i]=32767;pcm[2*i+1]=-32767; } }
static void drain(uint8_t volume, unsigned rate)
{
    int16_t pcm[480*2];phone_set(volume);
    for (unsigned i=0;i<4;++i) { fill(pcm,480);audio_volume_apply(pcm,480,2,rate); }
}
int main(void)
{
    assert(audio_volume_get()==64);
    assert(ferrofluid_avrcp_send_passthrough(ESP_AVRC_PT_CMD_FORWARD)==ESP_ERR_INVALID_STATE);
    for (fail_step=1;fail_step<=5;++fail_step) {
        init_step=ct_cleanup=tg_cleanup=0;
        assert(ferrofluid_avrcp_init()==ESP_FAIL && !s_initialized);
        assert(ct_cleanup==(fail_step>=3));assert(tg_cleanup==(fail_step==5));
    }
    fail_step=init_step=0;assert(ferrofluid_avrcp_init()==ESP_OK && init_step==5);
    assert(ferrofluid_avrcp_init()==ESP_OK && init_step==5);
    esp_avrc_tg_cb_param_t target={0};target.reg_ntf.event_id=ESP_AVRC_RN_VOLUME_CHANGE;
    tg_callback(ESP_AVRC_TG_REGISTER_NOTIFICATION_EVT,&target);
    assert(replies==1 && reported_volume==64);
    phone_set(32);assert(audio_volume_get()==32 && replies==1); /* No remote echo. */
    target.conn_stat.connected=false;tg_callback(ESP_AVRC_TG_CONNECTION_STATE_EVT,&target);
    target.conn_stat.connected=true;tg_callback(ESP_AVRC_TG_CONNECTION_STATE_EVT,&target);
    assert(audio_volume_get()==32);
    esp_avrc_ct_cb_param_t controller={0};controller.conn_stat.connected=true;
    ct_callback(ESP_AVRC_CT_CONNECTION_STATE_EVT,&controller);assert(ferrofluid_avrcp_is_connected());
    assert(ferrofluid_avrcp_send_passthrough(0xff)==ESP_ERR_INVALID_ARG);
    assert(ferrofluid_avrcp_send_passthrough(ESP_AVRC_PT_CMD_FORWARD)==ESP_OK && passthrough==2);

    const unsigned rates[]={16000,32000,44100,48000};
    int16_t pcm[480*2];
    for (unsigned r=0;r<4;++r) {
        unsigned rate=rates[r], frames=rate/100;
        drain(127,rate);phone_set(0);fill(pcm,frames);
        audio_volume_apply(pcm,frames,2,rate);
        for (unsigned i=0;i<frames;++i) {
            assert(pcm[2*i]>=0 && pcm[2*i]<=32767 && pcm[2*i+1]==-pcm[2*i]);
            if(i)assert(pcm[2*i]<=pcm[2*(i-1)]);
        }
        assert(pcm[2*(frames-1)]==0);
        fill(pcm,480);audio_volume_apply(pcm,480,2,rate);
        for(unsigned i=0;i<960;++i)assert(pcm[i]==0);
        phone_set(127);fill(pcm,frames);audio_volume_apply(pcm,frames,2,rate);
        for(unsigned i=1;i<frames;++i)assert(pcm[2*i]>=pcm[2*(i-1)]);
        assert(pcm[2*(frames-1)]==32767);
        pcm[0]=-32768;pcm[1]=32767;audio_volume_apply(pcm,1,2,rate);
        assert(pcm[0]==-32768 && pcm[1]==32767); /* Bit-exact at unity. */
        drain(64,rate);fill(pcm,1);audio_volume_apply(pcm,1,2,rate);
        assert(pcm[0]>=16512 && pcm[0]<=16514 && pcm[1]==-pcm[0]);
    }
    /* A new command in the middle of a ramp starts from the current gain. */
    drain(0,44100);phone_set(127);fill(pcm,100);audio_volume_apply(pcm,100,2,44100);
    int16_t last=pcm[198];phone_set(0);fill(pcm,441);audio_volume_apply(pcm,441,2,44100);
    assert(pcm[0]<=last && pcm[0]>=last-100 && pcm[880]==0);
    phone_set(255);assert(audio_volume_get()==127);
    drain(127,44100); /* Mono uses the same gain API without dropping samples. */
    pcm[0]=-32768;pcm[1]=32767;audio_volume_apply(pcm,2,1,44100);
    assert(pcm[0]==-32768 && pcm[1]==32767);
    puts("手机音量：AVRCP初始化/失败清理/查询/断开重连/切歌、16/32/44.1/48kHz渐变/静音/满幅/双声道一致性通过");
    return 0;
}
