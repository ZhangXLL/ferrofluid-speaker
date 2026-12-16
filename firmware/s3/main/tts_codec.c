#include "tts_codec.h"
#include <stdio.h>
#include <string.h>
#include <math.h>
bool tts_utf8_text(const char *s, size_t *bytes)
{
    if(!s || !bytes) return false;
    size_t n=0;
    while(n<=TTS_TEXT_MAX && s[n]) ++n;
    if(!n || n>TTS_TEXT_MAX) return false;
    const uint8_t *p=(const uint8_t *)s;
    for(size_t i=0;i<n;) {
        uint32_t c=p[i++]; unsigned extra=0; uint32_t minimum=0;
        if(c<0x80) { if(c<32 && c!='\t') return false; continue; }
        if(c>=0xc2&&c<=0xdf) { extra=1; c&=31; minimum=0x80; }
        else if(c>=0xe0&&c<=0xef) { extra=2; c&=15; minimum=0x800; }
        else if(c>=0xf0&&c<=0xf4) { extra=3; c&=7; minimum=0x10000; }
        else return false;
        if(i+extra>n) return false;
        while(extra--) { if((p[i]&0xc0)!=0x80) return false; c=(c<<6)|(p[i++]&63); }
        if(c<minimum || c>0x10ffff || (c>=0xd800&&c<=0xdfff)) return false;
    }
    *bytes=n; return true;
}
static const char b64[]="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
bool tts_base64_encode(const uint8_t *in, size_t n, char *out, size_t cap)
{
    if(!out || (n && !in) || n>(SIZE_MAX-1)/4*3 || cap<((n+2)/3)*4+1) return false;
    size_t j=0;
    for(size_t i=0;i<n;i+=3) {
        uint32_t v=(uint32_t)in[i]<<16;
        if(i+1<n) v|=(uint32_t)in[i+1]<<8;
        if(i+2<n) v|=in[i+2];
        out[j++]=b64[(v>>18)&63];out[j++]=b64[(v>>12)&63];
        out[j++]=i+1<n?b64[(v>>6)&63]:'=';out[j++]=i+2<n?b64[v&63]:'=';
    }
    out[j]=0; return true;
}
static int b64_value(char c) { const char *p=c?strchr(b64,c):NULL; return p?(int)(p-b64):-1; }
bool tts_base64_decode(const char *in, uint8_t *out, size_t cap, size_t *written)
{
    if(!in||!out||!written) return false;
    size_t n=strlen(in), j=0;
    if(n%4) return false;
    for(size_t i=0;i<n;i+=4) {
        int a=b64_value(in[i]),b=b64_value(in[i+1]),c=b64_value(in[i+2]),d=b64_value(in[i+3]);
        bool pad2=in[i+2]=='=',pad1=in[i+3]=='=';
        if(a<0||b<0||(!pad2&&c<0)||(!pad1&&d<0)|| (pad2&&!pad1)||
           ((pad1||pad2)&&i+4!=n)||(pad2&&(b&15))||(!pad2&&pad1&&(c&3))) return false;
        size_t add=pad2?1:pad1?2:3;
        if(add>cap-j) return false;
        uint32_t v=((uint32_t)a<<18)|((uint32_t)b<<12)|((uint32_t)(c<0?0:c)<<6)|(uint32_t)(d<0?0:d);
        out[j++]=(uint8_t)(v>>16); if(add>1) out[j++]=(uint8_t)(v>>8); if(add>2) out[j++]=(uint8_t)v;
    }
    *written=j;return true;
}
static bool url_encode(const char *s, char *out, size_t cap)
{
    static const char hex[]="0123456789ABCDEF"; size_t j=0;
    for(const unsigned char *p=(const unsigned char *)s;*p;++p) {
        unsigned c=*p; bool plain=(c>='A'&&c<='Z')||(c>='a'&&c<='z')||(c>='0'&&c<='9')||strchr("-_.~",c);
        size_t add=plain?1:3;if(j+add>=cap) return false;
        if(plain) out[j++]=(char)c; else {out[j++]='%';out[j++]=hex[c>>4];out[j++]=hex[c&15];}
    }
    out[j]=0;return true;
}
bool tts_auth_url(const char *key, const char *date, const char *sig, char *out, size_t cap)
{
    char auth[512],encoded[688],query[2064],time_query[128];
    if(!key||!date||!sig||strchr(key,'"')||strchr(key,'\n')||strlen(key)>128||strlen(date)>64||strlen(sig)!=44) return false;
    int n=snprintf(auth,sizeof(auth),"api_key=\"%s\", algorithm=\"hmac-sha256\", headers=\"host date request-line\", signature=\"%s\"",key,sig);
    if(n<0||(size_t)n>=sizeof(auth)||!tts_base64_encode((const uint8_t *)auth,n,encoded,sizeof(encoded))||
       !url_encode(encoded,query,sizeof(query))||!url_encode(date,time_query,sizeof(time_query))) return false;
    n=snprintf(out,cap,"wss://tts-api.xfyun.cn/v2/tts?authorization=%s&date=%s&host=tts-api.xfyun.cn",query,time_query);
    return n>0 && (size_t)n<cap;
}
char *tts_request_json(const char *app, const char *voice, const char *text)
{
    size_t bytes; char encoded[(TTS_TEXT_MAX+2)/3*4+1];
    if(!app||!*app||!voice||!*voice||!tts_utf8_text(text,&bytes)||
       !tts_base64_encode((const uint8_t *)text,bytes,encoded,sizeof(encoded))) return NULL;
    cJSON *root=cJSON_CreateObject();if(!root)return NULL;
    cJSON *common=cJSON_AddObjectToObject(root,"common"), *business=cJSON_AddObjectToObject(root,"business"), *data=cJSON_AddObjectToObject(root,"data");
    bool ok=common&&business&&data&&cJSON_AddStringToObject(common,"app_id",app)&&
        cJSON_AddStringToObject(business,"aue","raw")&&cJSON_AddStringToObject(business,"auf","audio/L16;rate=16000")&&
        cJSON_AddStringToObject(business,"vcn",voice)&&cJSON_AddStringToObject(business,"tte","UTF8")&&
        cJSON_AddNumberToObject(business,"speed",50)&&cJSON_AddNumberToObject(business,"volume",50)&&
        cJSON_AddNumberToObject(business,"pitch",50)&&cJSON_AddNumberToObject(data,"status",2)&&cJSON_AddStringToObject(data,"text",encoded);
    char *result=ok?cJSON_PrintUnformatted(root):NULL;cJSON_Delete(root);return result;
}
static bool bounded_json(const char *json,size_t n)
{
    unsigned depth=0;bool quoted=false,escape=false;
    for(size_t i=0;i<n;++i) {
        unsigned char c=(unsigned char)json[i];if(!c)return false;
        if(quoted) {if(c<32)return false;if(escape)escape=false;else if(c=='\\')escape=true;else if(c=='"')quoted=false;}
        else if(c=='"')quoted=true;
        else if(c=='{'||c=='[') {if(++depth>16)return false;}
        else if(c=='}'||c==']') {if(!depth)return false;--depth;}
    }
    return !quoted&&!depth;
}
bool tts_response_json(const char *json, size_t n, char sid[128], uint8_t *pcm, size_t cap,
                       size_t *used, bool *done, int *code)
{
    if(!json||!sid||!pcm||!used||!done||!code||n>TTS_JSON_MAX||*used>cap||*done||!bounded_json(json,n)) return false;
    const char *end=NULL; cJSON *root=cJSON_ParseWithLengthOpts(json,n+1,&end,true);
    if(!root||!cJSON_IsObject(root)||end!=json+n) {cJSON_Delete(root);return false;}
    bool ok=false; const cJSON *v=cJSON_GetObjectItemCaseSensitive(root,"code");
    if(!cJSON_IsNumber(v)||!isfinite(v->valuedouble)||v->valuedouble!=v->valueint) goto cleanup;
    *code=v->valueint;if(*code) goto cleanup;
    v=cJSON_GetObjectItemCaseSensitive(root,"sid");
    if(v) {
        if(!cJSON_IsString(v)||!*v->valuestring||strlen(v->valuestring)>=128) goto cleanup;
        if(*sid&&strcmp(sid,v->valuestring)) goto cleanup;
        strcpy(sid,v->valuestring);
    }
    v=cJSON_GetObjectItemCaseSensitive(root,"data");
    if(cJSON_IsNull(v)) {ok=true;goto cleanup;}
    if(!cJSON_IsObject(v))goto cleanup;
    const cJSON *status=cJSON_GetObjectItemCaseSensitive(v,"status"), *audio=cJSON_GetObjectItemCaseSensitive(v,"audio");
    if(!cJSON_IsNumber(status)||(status->valuedouble!=1 && status->valuedouble!=2 && status->valuedouble!=0))goto cleanup;
    if(!cJSON_IsString(audio))goto cleanup;
    size_t bytes=0;
    if(!tts_base64_decode(audio->valuestring,pcm+*used,cap-*used,&bytes))goto cleanup;
    *used+=bytes;
    if(status->valueint==2) { if(!*used||*used%2)goto cleanup; *done=true; }
    ok=true;
cleanup:cJSON_Delete(root);return ok;
}
