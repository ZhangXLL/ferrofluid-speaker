#include "network_device_identity.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "psa/crypto.h"
#include "mbedtls/asn1.h"
#include "mbedtls/oid.h"
#include "mbedtls/pem.h"
#include "mbedtls/x509_crt.h"
#include "mbedtls/x509_csr.h"
typedef struct {
    uint32_t magic,version,key_length,certificate_length,authority_length;
    char device_id[13],tls_name[254];
    unsigned char key[256],certificate[NVI_CERT_LIMIT],authority[NVI_CERT_LIMIT];
} nvi_record_t;
_Static_assert(sizeof(nvi_record_t)<=NVI_BLOB_LIMIT,"identity record exceeds NVS budget");

typedef struct {mbedtls_x509_crt certificate,authority;} nvi_certificates_t;

static void clear_secret(void *p,size_t n) {volatile unsigned char *v=p;while(n--)*v++=0;}
static int valid_identity(const char *device,const char *name) {
    if(!device||strlen(device)!=12||strspn(device,"0123456789abcdef")!=12||!name)return 0;
    size_t n=strlen(name),label=0;int dot=0;
    if(n<3||n>253)return 0;
    for(size_t i=0;i<n;i++){char c=name[i];if(c=='.'){if(!label||label>63||name[i-1]=='-')return 0;label=0;dot=1;}
        else{if(!((c>='a'&&c<='z')||(c>='0'&&c<='9')||c=='-')||(!label&&c=='-'))return 0;label++;}}
    return dot&&label&&label<=63&&name[n-1]!='-';
}
static int fingerprint(const unsigned char *raw,size_t n,char out[65]) {
    unsigned char digest[32];size_t written=0;
    if(psa_hash_compute(PSA_ALG_SHA_256,raw,n,digest,sizeof(digest),&written)!=PSA_SUCCESS)return -1;
    for(size_t i=0;i<written;i++)sprintf(out+2*i,"%02x",digest[i]);
    return 0;
}
static int key_fingerprint(nvi_context_t *ctx) {
    unsigned char der[128];int n=mbedtls_pk_write_pubkey_der(&ctx->key,der,sizeof(der));
    return n>0?fingerprint(der+sizeof(der)-(size_t)n,(size_t)n,ctx->spki_sha256):-1;
}
static int generate_key(nvi_context_t *ctx) {
    psa_key_attributes_t attr=PSA_KEY_ATTRIBUTES_INIT;mbedtls_svc_key_id_t id=0;
    psa_set_key_type(&attr,PSA_KEY_TYPE_ECC_KEY_PAIR(PSA_ECC_FAMILY_SECP_R1));psa_set_key_bits(&attr,256);
    psa_set_key_usage_flags(&attr,PSA_KEY_USAGE_SIGN_HASH|PSA_KEY_USAGE_VERIFY_HASH|PSA_KEY_USAGE_EXPORT);
    psa_set_key_algorithm(&attr,PSA_ALG_ECDSA(PSA_ALG_SHA_256));
    if(psa_generate_key(&attr,&id)!=PSA_SUCCESS)return -1;
    int result=mbedtls_pk_wrap_psa(&ctx->key,id);
    if(!result){int n=mbedtls_pk_write_key_der(&ctx->key,ctx->key_der,sizeof(ctx->key_der));
        if(n<=0)result=-1;else{ctx->key_length=(size_t)n;memmove(ctx->key_der,ctx->key_der+sizeof(ctx->key_der)-(size_t)n,(size_t)n);}}
    mbedtls_pk_free(&ctx->key);psa_destroy_key(id);mbedtls_pk_init(&ctx->key);
    return result?result:mbedtls_pk_parse_key(&ctx->key,ctx->key_der,ctx->key_length,NULL,0);
}
static nvi_result_t persist(nvi_context_t *ctx,const unsigned char *crt,size_t cn,const unsigned char *ca,size_t an) {
    nvi_record_t *record=calloc(1,sizeof(*record));if(!record)return NVI_UNKNOWN;
    record->magic=0x4e564931;record->version=1;record->key_length=(uint32_t)ctx->key_length;
    record->certificate_length=(uint32_t)cn;record->authority_length=(uint32_t)an;
    strcpy(record->device_id,ctx->device_id);strcpy(record->tls_name,ctx->tls_name);
    memcpy(record->key,ctx->key_der,ctx->key_length);if(cn)memcpy(record->certificate,crt,cn);if(an)memcpy(record->authority,ca,an);
    nvi_result_t result=ctx->io.save(ctx->io.context,record,sizeof(*record));
    clear_secret(record,sizeof(*record));free(record);
    if(result!=NVI_OK){ctx->blocked=true;ctx->active=false;return NVI_UNKNOWN;}return NVI_OK;
}
static int time_value(const mbedtls_x509_time *t,int64_t epoch) {
    time_t raw=(time_t)epoch;struct tm *now=gmtime(&raw);if(!now)return 0;
    int a[6]={t->year,t->mon,t->day,t->hour,t->min,t->sec};
    int b[6]={now->tm_year+1900,now->tm_mon+1,now->tm_mday,now->tm_hour,now->tm_min,now->tm_sec};
    for(int i=0;i<6;i++)if(a[i]!=b[i])return a[i]<b[i]?-1:1;
    return 0;
}
static int names_match(mbedtls_x509_crt *crt,const char *expected,const char *name) {
    const mbedtls_x509_sequence *entry=&crt->subject_alt_names;int dns=0,uri=0;
    for(;entry&&entry->buf.p;entry=entry->next){
        if(entry->buf.tag==(MBEDTLS_ASN1_CONTEXT_SPECIFIC|MBEDTLS_X509_SAN_DNS_NAME)){
            if(entry->buf.len!=strlen(name)||memcmp(entry->buf.p,name,entry->buf.len))return 0;
            dns++;}
        else if(entry->buf.tag==(MBEDTLS_ASN1_CONTEXT_SPECIFIC|MBEDTLS_X509_SAN_UNIFORM_RESOURCE_IDENTIFIER)){
            if(entry->buf.len!=strlen(expected)||memcmp(entry->buf.p,expected,entry->buf.len))return 0;
            uri++;}
        else return 0;
    }return dns==1&&uri==1;
}
static int ignore_system_time(void *data,mbedtls_x509_crt *crt,int depth,uint32_t *flags) {
    (void)data;(void)crt;(void)depth;
    *flags&=~(MBEDTLS_X509_BADCERT_EXPIRED|MBEDTLS_X509_BADCERT_FUTURE);return 0;
}
static int validate(nvi_context_t *ctx,const unsigned char *cert,size_t cn,const unsigned char *authority,size_t an,int64_t utc) {
    nvi_certificates_t *certificates=calloc(1,sizeof(*certificates));
    if(!certificates)return -1;
    mbedtls_x509_crt *crt=&certificates->certificate,*ca=&certificates->authority;uint32_t flags=0;char uri[48];int result=-1;
    mbedtls_x509_crt_init(crt);mbedtls_x509_crt_init(ca);
    if(mbedtls_x509_crt_parse_der(crt,cert,cn)||mbedtls_x509_crt_parse_der(ca,authority,an))goto done;
    if(crt->next||ca->next||crt->MBEDTLS_PRIVATE(ca_istrue)||!ca->MBEDTLS_PRIVATE(ca_istrue)||
            !(crt->MBEDTLS_PRIVATE(ext_types)&MBEDTLS_X509_EXT_EXTENDED_KEY_USAGE)||
            !(crt->MBEDTLS_PRIVATE(ext_types)&MBEDTLS_X509_EXT_KEY_USAGE)||
            time_value(&crt->valid_from,utc)>0||time_value(&crt->valid_to,utc)<=0||
            time_value(&ca->valid_from,utc)>0||time_value(&ca->valid_to,utc)<=0)goto done;
    if(mbedtls_pk_get_bitlen(&crt->pk)!=256||mbedtls_pk_check_pair(&crt->pk,&ctx->key))goto done;
    snprintf(uri,sizeof(uri),"urn:ferrofluid:device:%s",ctx->device_id);
    if(!names_match(crt,uri,ctx->tls_name)||crt->ext_key_usage.next||
            mbedtls_x509_crt_check_key_usage(crt,MBEDTLS_X509_KU_DIGITAL_SIGNATURE)||
            mbedtls_x509_crt_check_extended_key_usage(crt,MBEDTLS_OID_SERVER_AUTH,MBEDTLS_OID_SIZE(MBEDTLS_OID_SERVER_AUTH)))goto done;
    /* Verification uses caller-authenticated UTC above; no unauthenticated SNTP is trusted. */
    result=mbedtls_x509_crt_verify(crt,ca,NULL,ctx->tls_name,&flags,ignore_system_time,NULL);
done:mbedtls_x509_crt_free(crt);mbedtls_x509_crt_free(ca);free(certificates);return result;
}
nvi_result_t nvi_open(nvi_context_t *ctx,nvi_io_t io,const char *device,const char *name,bool create) {
    memset(ctx,0,sizeof(*ctx));ctx->blocked=true;mbedtls_pk_init(&ctx->key);
    if(!valid_identity(device,name)||!io.load||!io.save)return NVI_INVALID;
    if(psa_crypto_init()!=PSA_SUCCESS)return NVI_UNKNOWN;
    ctx->io=io;strcpy(ctx->device_id,device);strcpy(ctx->tls_name,name);
    nvi_record_t *record=calloc(1,sizeof(*record));if(!record)return NVI_UNKNOWN;size_t size=0;
    nvi_result_t result=io.load(io.context,record,sizeof(*record),&size);
    if(result==NVI_NOT_FOUND){if(!create){free(record);return result;}free(record);
        if(generate_key(ctx))return NVI_UNKNOWN;
        ctx->blocked=false;result=persist(ctx,NULL,0,NULL,0);
    }else if(result==NVI_OK){
        if(size!=sizeof(*record)||record->magic!=0x4e564931||record->version!=1||
                record->key_length>256||!record->key_length||record->certificate_length>NVI_CERT_LIMIT||record->authority_length>NVI_CERT_LIMIT||
                memcmp(record->device_id,ctx->device_id,sizeof(record->device_id))||memcmp(record->tls_name,ctx->tls_name,sizeof(record->tls_name))||
                (!!record->certificate_length!=!!record->authority_length)){clear_secret(record,sizeof(*record));free(record);return NVI_INVALID;}
        ctx->key_length=record->key_length;ctx->certificate_length=record->certificate_length;ctx->authority_length=record->authority_length;
        memcpy(ctx->key_der,record->key,ctx->key_length);memcpy(ctx->certificate_der,record->certificate,ctx->certificate_length);
        memcpy(ctx->authority_der,record->authority,ctx->authority_length);clear_secret(record,sizeof(*record));free(record);
        if(mbedtls_pk_parse_key(&ctx->key,ctx->key_der,ctx->key_length,NULL,0))return NVI_INVALID;
        ctx->enrolled=ctx->certificate_length!=0;ctx->blocked=false;
    }else{free(record);return NVI_UNKNOWN;}
    if(result!=NVI_OK||key_fingerprint(ctx)){ctx->blocked=true;return NVI_UNKNOWN;}return NVI_OK;
}
nvi_result_t nvi_csr(nvi_context_t *ctx,unsigned char *out,size_t capacity,size_t *written) {
    if(ctx->blocked)return NVI_UNKNOWN;
    mbedtls_x509write_csr csr;mbedtls_x509_san_list dns={0},uri={0};char subject[258],urn[48];
    mbedtls_x509write_csr_init(&csr);mbedtls_x509write_csr_set_key(&csr,&ctx->key);mbedtls_x509write_csr_set_md_alg(&csr,MBEDTLS_MD_SHA256);
    snprintf(subject,sizeof(subject),"CN=%s",ctx->tls_name);snprintf(urn,sizeof(urn),"urn:ferrofluid:device:%s",ctx->device_id);
    dns.node.type=MBEDTLS_X509_SAN_DNS_NAME;dns.node.san.unstructured_name.p=(unsigned char *)ctx->tls_name;
    dns.node.san.unstructured_name.len=strlen(ctx->tls_name);dns.next=&uri;
    uri.node.type=MBEDTLS_X509_SAN_UNIFORM_RESOURCE_IDENTIFIER;uri.node.san.unstructured_name.p=(unsigned char *)urn;uri.node.san.unstructured_name.len=strlen(urn);
    int n=mbedtls_x509write_csr_set_subject_name(&csr,subject);
    if(!n)n=mbedtls_x509write_csr_set_subject_alternative_name(&csr,&dns);
    if(!n)n=mbedtls_x509write_csr_der(&csr,out,capacity);
    mbedtls_x509write_csr_free(&csr);
    if(n<=0)return NVI_UNKNOWN;
    *written=(size_t)n;memmove(out,out+capacity-(size_t)n,(size_t)n);return NVI_OK;
}
nvi_result_t nvi_activate(nvi_context_t *ctx,int64_t utc) {
    ctx->active=false;if(ctx->blocked)return NVI_UNKNOWN;if(!ctx->enrolled)return NVI_NOT_ENROLLED;
    if(utc<1735689600)return NVI_TIME_REQUIRED;
    if(validate(ctx,ctx->certificate_der,ctx->certificate_length,ctx->authority_der,ctx->authority_length,utc))return NVI_INVALID;
    size_t length=0;
    if(mbedtls_pem_write_buffer("-----BEGIN CERTIFICATE-----\n","-----END CERTIFICATE-----\n",ctx->certificate_der,ctx->certificate_length,(unsigned char *)ctx->certificate_pem,sizeof(ctx->certificate_pem),&length)||
            mbedtls_pem_write_buffer("-----BEGIN CERTIFICATE-----\n","-----END CERTIFICATE-----\n",ctx->authority_der,ctx->authority_length,(unsigned char *)ctx->authority_pem,sizeof(ctx->authority_pem),&length)||
            mbedtls_pk_write_key_pem(&ctx->key,(unsigned char *)ctx->key_pem,sizeof(ctx->key_pem)))return NVI_UNKNOWN;
    ctx->active=true;return NVI_OK;
}
nvi_result_t nvi_install(nvi_context_t *ctx,const unsigned char *cert,size_t cn,const unsigned char *ca,size_t an,const char *pin,int64_t utc) {
    char actual[65];if(ctx->blocked)return NVI_UNKNOWN;
    if(!cert||!ca||!cn||cn>NVI_CERT_LIMIT||!an||an>NVI_CERT_LIMIT||!pin||strlen(pin)!=64||fingerprint(ca,an,actual)||strcmp(pin,actual))return NVI_INVALID;
    if(utc<1735689600)return NVI_TIME_REQUIRED;
    if(validate(ctx,cert,cn,ca,an,utc))return NVI_INVALID;
    nvi_result_t result=persist(ctx,cert,cn,ca,an);if(result!=NVI_OK)return result;
    memcpy(ctx->certificate_der,cert,cn);ctx->certificate_length=cn;memcpy(ctx->authority_der,ca,an);ctx->authority_length=an;ctx->enrolled=true;
    return nvi_activate(ctx,utc);
}
nvi_result_t nvi_tls_material(nvi_context_t *ctx,const char **cert,const char **key,const char **ca) {
    if(ctx->blocked)return NVI_UNKNOWN;
    if(!ctx->active)return NVI_TIME_REQUIRED;
    *cert=ctx->certificate_pem;*key=ctx->key_pem;*ca=ctx->authority_pem;return NVI_OK;
}
nvi_result_t nvi_sign_bootstrap(nvi_context_t *ctx,const unsigned char *message,size_t length,
        unsigned char *signature,size_t capacity,size_t *written){
    unsigned char hash[32];size_t n=0;
    if(ctx->blocked||!ctx->enrolled)return NVI_NOT_ENROLLED;
    if(psa_hash_compute(PSA_ALG_SHA_256,message,length,hash,sizeof(hash),&n)!=PSA_SUCCESS||n!=32||
       mbedtls_pk_sign(&ctx->key,MBEDTLS_MD_SHA256,hash,n,signature,capacity,written))return NVI_UNKNOWN;
    return NVI_OK;
}
nvi_result_t nvi_verify_bound_host(nvi_context_t *ctx,const char *host,const char *pin,
        const unsigned char *certificate,size_t length,const unsigned char *message,size_t message_length,
        const unsigned char *signature,size_t signature_length,int64_t utc){
    if(ctx->blocked||!ctx->enrolled)return NVI_NOT_ENROLLED;
    nvi_certificates_t *certificates=calloc(1,sizeof(*certificates));
    if(!certificates)return NVI_UNKNOWN;
    mbedtls_x509_crt *crt=&certificates->certificate,*ca=&certificates->authority;uint32_t flags=0;char actual[65],uri[64];
    unsigned char der[128],hash[32];size_t n=0;nvi_result_t result=NVI_INVALID;
    mbedtls_x509_crt_init(crt);mbedtls_x509_crt_init(ca);
    if(mbedtls_x509_crt_parse_der(crt,certificate,length)||
       mbedtls_x509_crt_parse_der(ca,ctx->authority_der,ctx->authority_length))goto done;
    int size=mbedtls_pk_write_pubkey_der(&crt->pk,der,sizeof(der));
    if(size<1||fingerprint(der+sizeof(der)-(size_t)size,(size_t)size,actual)||strcmp(actual,pin)||
       crt->next||ca->next||crt->MBEDTLS_PRIVATE(ca_istrue)||!ca->MBEDTLS_PRIVATE(ca_istrue)||
       mbedtls_pk_get_bitlen(&crt->pk)!=256||
       !mbedtls_pk_can_do_psa(&crt->pk,PSA_ALG_ECDSA(PSA_ALG_SHA_256),PSA_KEY_USAGE_VERIFY_HASH)||
       !(crt->MBEDTLS_PRIVATE(ext_types)&MBEDTLS_X509_EXT_EXTENDED_KEY_USAGE)||
       !(crt->MBEDTLS_PRIVATE(ext_types)&MBEDTLS_X509_EXT_KEY_USAGE)||crt->ext_key_usage.next||
       mbedtls_x509_crt_check_key_usage(crt,MBEDTLS_X509_KU_DIGITAL_SIGNATURE)||
       mbedtls_x509_crt_check_extended_key_usage(crt,MBEDTLS_OID_CLIENT_AUTH,MBEDTLS_OID_SIZE(MBEDTLS_OID_CLIENT_AUTH)))goto done;
    snprintf(uri,sizeof(uri),"urn:ferrofluid:host:%s",host);int found=0;
    for(const mbedtls_x509_sequence *s=&crt->subject_alt_names;s&&s->buf.p;s=s->next)
        if((s->buf.tag&31)==MBEDTLS_X509_SAN_UNIFORM_RESOURCE_IDENTIFIER&&s->buf.len==strlen(uri)&&
           !memcmp(s->buf.p,uri,s->buf.len))found++;
    if(found!=1||mbedtls_x509_crt_verify(crt,ca,NULL,NULL,&flags,ignore_system_time,NULL))goto done;
    if(utc&&(time_value(&crt->valid_from,utc)>0||time_value(&crt->valid_to,utc)<=0||
             time_value(&ca->valid_from,utc)>0||time_value(&ca->valid_to,utc)<=0))goto done;
    if(message&&(psa_hash_compute(PSA_ALG_SHA_256,message,message_length,hash,sizeof(hash),&n)!=PSA_SUCCESS||n!=32||
                 mbedtls_pk_verify(&crt->pk,MBEDTLS_MD_SHA256,hash,n,signature,signature_length)))goto done;
    result=NVI_OK;
done:mbedtls_x509_crt_free(crt);mbedtls_x509_crt_free(ca);free(certificates);return result;
}
void nvi_close(nvi_context_t *ctx){mbedtls_pk_free(&ctx->key);clear_secret(ctx,sizeof(*ctx));ctx->blocked=true;}
