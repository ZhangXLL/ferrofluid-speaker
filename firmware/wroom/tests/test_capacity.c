#include "ir_library.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>
typedef struct {uint8_t b[2][IR_LIB_BYTES];size_t n[2];int fail;unsigned writes;} disk_t;
static disk_t disk;
static int rd(void *c,unsigned i,uint8_t *b,size_t *n){disk_t *d=c;if(!d->n[i])return 1;if(*n<d->n[i])return -1;memcpy(b,d->b[i],d->n[i]);*n=d->n[i];return 0;}
static int wr(void *c,unsigned i,const uint8_t *b,size_t n){disk_t *d=c;d->writes++;if(d->fail==1)return -1;memcpy(d->b[i],b,n);d->n[i]=n;if(d->fail==2)return -1;if(d->fail==3)d->b[i][100]^=1;return 0;}
static void load_fixture(void){memset(&disk,0,sizeof(disk));for(unsigned i=0;i<2;i++){char name[32];snprintf(name,sizeof(name),"legacy-bank%u.bin",i);FILE *f=fopen(name,"rb");assert(f);disk.n[i]=fread(disk.b[i],1,IR_LIB_BYTES,f);fclose(f);assert(disk.n[i]==IR_LIB_LEGACY_BYTES);}}
static void boot(ir_library_t *l){assert(il_init(l,rd,wr,&disk)==IL_OK);}
int main(void){
 ir_library_t l,cold;il_record_t row,old[4];ir_frame_t wave,out;
 load_fixture();boot(&l);assert(l.next_id==20&&l.high_tx==4&&disk.writes==0);memcpy(old,l.records,sizeof(old));
 assert(il_load(&l,16,2,old[0].crc,&wave));disk_t baseline=disk;
 for(int fail=1;fail<=3;fail++){
  disk=baseline;boot(&l);disk.fail=fail;assert(il_begin(&l,5)==IL_IO&&!l.ready);disk.fail=0;
  if(fail==3){assert(il_init(&cold,rd,wr,&disk)==IL_CORRUPT&&!cold.ready);continue;}
  boot(&cold);assert(memcmp(old,cold.records,sizeof(old))==0);assert(cold.high_tx==(fail==1?4:5));
  if(fail==2){assert(il_status(&cold,5,&row)==IL_OK&&row.state==IL_LOST);assert(il_begin(&cold,5)==IL_ABORTED);}
 }
 disk=baseline;boot(&l);assert(il_begin(&l,5)==IL_OK);assert(disk.n[0]!=disk.n[1]);boot(&cold);assert(memcmp(old,cold.records,sizeof(old))==0);
 assert(il_capture(&l,5,&wave)==IL_OK);assert(il_save(&l,5,"fifth",&row)==IL_OK&&row.id==20);assert(il_bind(&l,5,20,1,&row)==IL_OK);
 assert(memcmp(old,l.records,sizeof(old))==0);assert(l.next_id==21&&l.high_tx==5);
 for(unsigned tx=6;tx<=16;tx++){char name[20];snprintf(name,sizeof(name),"new%u",tx);assert(il_begin(&l,tx)==IL_OK);assert(il_capture(&l,tx,&wave)==IL_OK);assert(il_save(&l,tx,name,&row)==IL_OK);assert(il_bind(&l,tx,row.id,1,&row)==IL_OK);}
 boot(&cold);assert(cold.next_id==32&&cold.high_tx==16);assert(il_begin(&cold,17)==IL_FULL);assert(memcmp(old,cold.records,sizeof(old))==0);
 for(unsigned i=0;i<16;i++)assert(il_load(&cold,cold.records[i].id,2,cold.records[i].crc,&out));
 assert(il_delete(&cold,17,31,2)==IL_OK);assert(il_begin(&cold,18)==IL_OK);assert(il_capture(&cold,18,&wave)==IL_OK);assert(il_save(&cold,18,"replacement",&row)==IL_OK&&row.id==32);boot(&l);assert(l.next_id==33&&!il_load(&l,31,2,row.crc,&out));
 for(unsigned i=0;i<2;i++){char name[40];snprintf(name,sizeof(name),"expanded-bank%u.bin",i);FILE *f=fopen(name,"wb");assert(f);assert(fwrite(disk.b[i],1,disk.n[i],f)==disk.n[i]);fclose(f);}
 puts("PASS real v1 four-record fixtures, read-only load, mixed-bank migration, fifth/sixteenth record, old pins/waves/watermarks preserved, restart, IO-before/after-commit, corruption, full and nonreused IDs");return 0;
}
