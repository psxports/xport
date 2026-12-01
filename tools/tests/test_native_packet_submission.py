"""Check bounded native GPU packets, observers and the unchanged guest entrypoints"""
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tools'))
from tests import test_pad_ports as pad_tests
function=pad_tests.function


class NativePacketSubmission(unittest.TestCase):
    compile_run=pad_tests.PadPortsTests.compile_run

    def test_native_bounds_port_observation_environment_cache_and_guest_routes(self):
        gpu=(ROOT/'src/psx_gpu.c').read_text(encoding='utf-8-sig')
        code=r'''
#include "psx_gpu.h"
#include <assert.h>
#include <setjmp.h>
#include <stdlib.h>
#include <string.h>
#define VRAM_W 1024
#define VRAM_H 512
static uint32 ram[PSX_DRAM_SIZE/4],events[128][3],used,syncs,draws,env_draws,unobserved;
static uint32 psyq_bound,native_draw_cached;
static DRAWENV native_draw_cache;
static GpuPsyqStateBinding psyq_binding;
static GpuLinkedSubmit linked_submit;
static void *linked_submit_context;
static sint32 linked_submit_failed;
static GpuTransferObserver transfer_observer;
static void *transfer_observer_context;
static jmp_buf trap;
static void observe(void *context,uint32 op,uint32 address,const uint32 *words,uint32 count) {
    uint32 i;assert(context==&used && used+count<=128);
    for(i=0;i<count;++i){events[used][0]=op;events[used][1]=address;events[used++][2]=words[i];}
}
static sint32 gpu_guest_address(const void *p,uint32 *a) {
    uintptr base=(uintptr)ram,value=(uintptr)p;
    if(value<base || value-base>=sizeof(ram))return 0;
    *a=(uint32)(value-base);return 1;
}
void *psx_addr(uint32 a,size_t n) { assert(a<=sizeof(ram) && n<=sizeof(ram)-a);return (uint8 *)ram+a; }
sint32 xport_store_u8(void *p,uint32 v) { *(uint8 *)p=(uint8)v;return 1; }
sint32 DrawSync(sint32 mode) { assert(!mode);++syncs;return 0; }
static void draw_prim(void *p) { assert(((uint32 *)p)[0]>>24);++draws; }
static void gpu_unobserved_transfer(void) { ++unobserved; }
static void gpu_observe_dma_direction(void) { uint32 v=0x04000002;observe(&used,1,4,&v,1); }
static void gpu_observe_ot(uint32 a,const uint32 *p,sint32 native) { assert(native);++unobserved; }
static void gpu_draw_env_native(const DRAWENV *e,sint32 x,sint32 y) { assert(e && !x && !y);++env_draws; }
static sint32 guest_backend(void *c,uint32 address,uint32 bytes) { assert(0);return 0; }
__declspec(noreturn) static void fail(void) { longjmp(trap,1); }
#define abort fail
'''
        for name in ['read_s16_le_at','gpu_env_clamp','gpu_env_clip','gpu_observe_prim_port',
                     'gpu_put_draw_env_native','DrawPrim','DrawPrimNative','PutDrawEnv','PutDrawEnvNative','GetDrawEnv']:
            code+=function(gpu,name)
        code+=r'''
int main(void) {
    uint32 p[5]={0x03123456,0x62112233,0x00200010,0x00080004,0xdeadbeef};
    uint32 empty[1]={0x00123456},before[5],i,old_syncs,old_draws;
    DRAWENV e,out,copy;
    transfer_observer=observe;transfer_observer_context=&used;
    memcpy(before,p,sizeof(p));DrawPrimNative(p,16);
    assert(syncs==1 && draws==1 && used==4 && !unobserved);
    assert(events[0][0]==1 && events[0][1]==4 && events[0][2]==0x04000000);
    for(i=1;i<4;++i)assert(events[i][0]==0 && events[i][1]==0 && events[i][2]==p[i]);
    assert(!memcmp(p,before,sizeof(p)));
    used=0;DrawPrimNative(empty,4);assert(used==1 && syncs==2 && draws==1);
    old_syncs=syncs;old_draws=draws;
    for(i=0;i<5;++i) {
        used=0;
        if(!setjmp(trap)) {
            if(i==0)DrawPrimNative(NULL,16);
            if(i==1)DrawPrimNative((uint8 *)p+1,16);
            if(i==2)DrawPrimNative(p,3);
            if(i==3)DrawPrimNative(p,15);
            if(i==4){p[0]=0xff000000;DrawPrimNative(p,sizeof(p));}
            assert(0);
        }
        assert(!used && syncs==old_syncs && draws==old_draws);
    }
    p[0]=before[0];used=0;DrawPrim(p);assert(unobserved==1 && !used && draws==old_draws);
    memcpy(ram+16,p,16);DrawPrim(ram+16);assert(used==4 && draws==old_draws+1 && unobserved==1);
    transfer_observer=NULL;old_draws=draws;DrawPrimNative(p,16);assert(draws==old_draws+1);
    memset(&e,0xa5,sizeof(e));e.clip.x=1;e.clip.y=2;e.clip.w=320;e.clip.h=240;
    e.ofs[0]=3;e.ofs[1]=4;e.tw.x=e.tw.y=e.tw.w=e.tw.h=0;e.tpage=0x40;e.dtd=e.dfe=1;e.isbg=0;
    copy=e;transfer_observer=observe;used=0;
    assert(PutDrawEnvNative(&e)==&e && env_draws==1 && used==7);
    assert(events[0][2]==0x04000000 && events[0][0]==1);
    for(i=0;i<6;++i)assert(events[i+1][0]==0 && events[i+1][2]==e.dr_env.code[i]);
    assert(e.dr_env.tag==0x06ffffff && unobserved==1);
    assert(GetDrawEnv(&out)==&out && !memcmp(&out,&e,sizeof(e)));
    used=0;assert(PutDrawEnv(&copy)==&copy && env_draws==2 && used==1 && unobserved==2);
    assert(!memcmp(&copy,&e,sizeof(e)));
    e.isbg=1;e.r0=7;e.g0=8;e.b0=9;used=0;
    assert(PutDrawEnvNative(&e)==&e && used==10 && e.dr_env.tag==0x09ffffff && env_draws==3);
    copy=e;linked_submit=guest_backend;used=0;
    if(!setjmp(trap)){PutDrawEnvNative(&e);assert(0);}
    assert(!used && !memcmp(&copy,&e,sizeof(e)) && env_draws==3);
    assert(PutDrawEnvNative(NULL)==NULL);linked_submit=NULL;
    psyq_bound=1;psyq_binding.draw_cache=256;used=0;
    assert(PutDrawEnvNative(&e)==&e && !memcmp(psx_addr(256,92),&e,92));
    return 0;
}
'''
        self.compile_run(code)


if __name__=='__main__':
    if '--worker' in sys.argv:
        sys.argv.remove('--worker');unittest.main()
    else:
        sys.path.insert(0,str(ROOT/'tools'))
        from windows_desktop import run_hidden_desktop
        result=run_hidden_desktop([sys.executable,'-B',str(Path(__file__).resolve()),'--worker','-v',*sys.argv[1:]],
            cwd=ROOT/'tools',capture_output=True,text=True,timeout=180)
        print(result.stdout+result.stderr);raise SystemExit(result.returncode)
