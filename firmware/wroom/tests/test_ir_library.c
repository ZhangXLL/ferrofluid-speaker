#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../main/ir_library.h"
typedef struct {uint8_t banks[2][IR_LIB_BYTES];bool present[2];int fail;unsigned writes;} disk_t;
static disk_t disk;
static int read_bank(void *ctx,unsigned i,uint8_t *out,size_t *n)
{disk_t *d=ctx;if(!d->present[i])return 1;if(*n<IR_LIB_BYTES)return -1;memcpy(out,d->banks[i],IR_LIB_BYTES);*n=IR_LIB_BYTES;return 0;}
static int write_bank(void *ctx,unsigned i,const uint8_t *in,size_t n)
{disk_t *d=ctx;assert(n==IR_LIB_BYTES);++d->writes;if(d->fail==1)return -1;memcpy(d->banks[i],in,n);d->present[i]=true;if(d->fail==2)return -1;if(d->fail==3)d->banks[i][80]^=1;return 0;}
static void nec(ir_frame_t *f)
{ir_frame_reset(f);assert(ir_frame_append(f,0,9000));assert(ir_frame_append(f,1,4500));for(unsigned i=0;i<IR_LIB_MAX-12;++i){assert(ir_frame_append(f,0,560));assert(ir_frame_append(f,1,(0xff00ff00u&(1u<<i))?1690:560));}assert(ir_frame_append(f,0,560));assert(ir_frame_finish(f));}
static void init(ir_library_t *l){assert(il_init(l,read_bank,write_bank,&disk)==IL_OK);}
static void capture(ir_library_t *l,uint32_t tx,ir_frame_t *f){assert(il_begin(l,tx)==IL_OK);assert(il_capture(l,tx,f)==IL_OK);}
int main(void)
{
    ir_library_t l,cold;il_record_t r;ir_frame_t f,out;nec(&f);memset(&disk,0,sizeof(disk));init(&l);
    assert(il_name_valid("台灯开关")&&!il_name_valid("")&&!il_name_valid(" bad")&&!il_name_valid("bad "));
    assert(!il_name_valid("1234567890123456789012345")&&!il_name_valid("\xc0\x80")&&!il_name_valid("\xed\xa0\x80"));
    assert(!il_load(&l,1,1,1,&out));assert(il_begin(&l,10)==IL_OK);unsigned writes=disk.writes;assert(il_begin(&l,10)==IL_OK&&disk.writes==writes);
    init(&cold);assert(il_status(&cold,10,&r)==IL_OK&&r.state==IL_LOST);assert(il_begin(&cold,10)==IL_ABORTED);
    assert(il_cancel(&cold,10)==IL_OK);l=cold;capture(&l,11,&f);assert(il_save(&l,11,"台灯开关",&r)==IL_OK&&r.id==16&&r.state==IL_STAGED);
    uint32_t crc=r.crc;assert(!il_load(&l,16,1,crc,&out));writes=disk.writes;assert(il_save(&l,11,"台灯开关",&r)==IL_OK&&disk.writes==writes);
    init(&cold);assert(il_status(&cold,11,&r)==IL_OK&&r.state==IL_STAGED);assert(il_bind(&cold,11,16,1,&r)==IL_OK&&r.revision==2);
    writes=disk.writes;assert(il_bind(&cold,11,16,1,&r)==IL_OK&&disk.writes==writes);init(&l);assert(il_load(&l,16,2,crc,&out)&&out.count==67);
    assert(!il_load(&l,16,1,crc,&out)&&!il_load(&l,16,2,crc^1,&out));
    capture(&l,12,&f);assert(il_save(&l,12,"台灯开关",&r)==IL_CONFLICT);assert(il_cancel(&l,12)==IL_OK);assert(il_load(&l,16,2,crc,&out));
    assert(il_rename(&l,13,16,2,"书桌灯",&r)==IL_OK&&r.revision==3);writes=disk.writes;assert(il_rename(&l,13,16,2,"书桌灯",&r)==IL_OK&&disk.writes==writes);
    assert(il_rename(&l,13,16,2,"different",&r)==IL_CONFLICT);assert(!il_load(&l,16,2,crc,&out));assert(il_load(&l,16,3,crc,&out));
    assert(il_delete(&l,14,16,2)==IL_STALE);assert(il_delete(&l,14,16,3)==IL_OK);assert(il_status(&l,14,&r)==IL_OK&&r.state==IL_DELETED);writes=disk.writes;assert(il_delete(&l,14,16,3)==IL_OK&&disk.writes==writes);init(&l);assert(!il_load(&l,16,3,crc,&out));
    capture(&l,15,&f);assert(il_save(&l,15,"new",&r)==IL_OK&&r.id==17);assert(il_bind(&l,15,17,1,&r)==IL_OK);
    for(unsigned i=0;i<IR_LIB_MAX-1;++i){char name[16];snprintf(name,sizeof(name),"code%u",i);capture(&l,16+i,&f);assert(il_save(&l,16+i,name,&r)==IL_OK);}
    assert(il_begin(&l,100)==IL_FULL);assert(il_begin(&l,1)==IL_STALE);
    /* Old records survive capture validation/cancel; staging is never executable. */
    memset(&disk,0,sizeof(disk));init(&l);assert(il_begin(&l,1)==IL_OK);ir_frame_t bad=f;bad.count=129;assert(il_capture(&l,1,&bad)==IL_INVALID);assert(il_save(&l,1,"bad",&r)==IL_ABORTED);assert(il_cancel(&l,1)==IL_OK);
    capture(&l,2,&f);assert(il_save(&l,2,"good",&r)==IL_OK);assert(il_bind(&l,2,16,1,&r)==IL_OK);crc=r.crc;disk_t baseline=disk;
    /* Commit failed before storage: cold boot recovers prior valid record. */
    disk.fail=1;assert(il_rename(&l,3,16,2,"rename",&r)==IL_IO&&!l.ready);disk.fail=0;init(&cold);assert(il_load(&cold,16,2,crc,&out));
    /* Commit persisted but ACK failed: cold boot sees exactly one renamed revision. */
    disk=baseline;init(&l);disk.fail=2;assert(il_rename(&l,3,16,2,"rename",&r)==IL_IO);disk.fail=0;init(&cold);assert(il_load(&cold,16,3,crc,&out));assert(il_rename(&cold,3,16,2,"rename",&r)==IL_OK);
    /* Torn/corrupt bank cannot resurrect an older deleted/bound action. */
    disk=baseline;init(&l);disk.fail=3;assert(il_delete(&l,3,16,2)==IL_IO);disk.fail=0;assert(il_init(&cold,read_bank,write_bank,&disk)==IL_CORRUPT&&!cold.ready);
    /* Missing later bank cannot revive an old snapshot. */
    disk=baseline;disk.present[0]=false;assert(il_init(&cold,read_bank,write_bank,&disk)==IL_CORRUPT);
    disk=baseline;disk.present[1]=false;assert(il_init(&cold,read_bank,write_bank,&disk)==IL_CORRUPT);
    disk=baseline;init(&l);capture(&l,3,&f);assert(il_save(&l,3,"staged",&r)==IL_OK);assert(il_rename(&l,4,17,1,"renamed_staged",&r)==IL_OK&&r.revision==2);assert(il_bind(&l,3,17,2,&r)==IL_OK&&r.revision==3);assert(il_bind(&l,3,17,2,&r)==IL_OK);
    /* IDs and transaction high-water never wrap or recycle. */
    disk=baseline;init(&l);l.next_id=255;assert(il_begin(&l,100)==IL_FULL);l.next_id=17;l.high_tx=UINT32_MAX;assert(il_begin(&l,1)==IL_STALE);
    puts("IR library passed: UTF8, temporary/staged/active, cold boot, lost ACK, cancel, duplicate/conflict, name/capacity limits, revision/CRC, delete/nonreuse, storage failure and corruption fail closed");return 0;
}
