"""Check borrowed RGB composition in the actual fullscreen frame branch"""
import unittest
from tests import test_pad_ports as fixture
ROOT = fixture.ROOT

class FmvCompositionTests(unittest.TestCase):
    compile_run = fixture.PadPortsTests.compile_run

    def test_composed_and_legacy_frames_keep_one_player_owner(self):
        source=(ROOT/'src/xport_fmv.c').read_text()
        entry=fixture.function(source,'xport_fmv_play_decoded')
        start=entry.index('            if (!skipped && !failed && progress == 1)')
        end=entry.index('            else if (!skipped && progress == 2)',start)
        branch=entry[start:end]
        code=r'''
#include "psx_gpu.h"
#include "psx_stream.h"
#include <assert.h>
#include <string.h>
#define FMV_MAX_WIDTH 640
#define FMV_MAX_HEIGHT 256
static struct { uint8 rgb[32*16*3];uint32 vlc[1],slice[1]; } storage;
static struct { void *buffers;sint32 decoded; } fmv;
static sint32 (*decode)(const uint32 *,uint32,uint32 *,uint32);
static sint32 from_source,compose_result,decode_ok,composes,uploads,clears,dispwrites,masks,frees;
static sint32 fmv_uses_source(void) {return from_source;}
uint64 xport_timer_get(void) {return 12345;}
static void fmv_clear_pages(uint32 w,uint32 h,uint32 stride) {++clears;}
static sint32 fmv_upload_rgb(const XportFmvFrame *f,sint32 page,const XportFmvPresentation *p,uint32 stride) {++uploads;return 1;}
static sint32 xport_fmv_decode(uint32 *src,uint32 *vlc,uint32 *slice,const StHEADER *h,sint32 page,const XportFmvPresentation *p,uint32 stride,uint8 *rgb,sint32 (*decode)(const uint32 *,uint32,uint32 *,uint32)) {
 if(rgb){assert(!p && !stride);memset(rgb,0x55,32*16*3);}else ++uploads;return decode_ok;
}
uint32 StFreeRing(uint32 *p) {++frees;return 0;}
DISPENV *SetDefDispEnv(DISPENV *p,sint32 x,sint32 y,sint32 w,sint32 h) {memset(p,0,sizeof(*p));return p;}
DISPENV *PutDispEnv(DISPENV *p) {++dispwrites;return p;}
void SetDispMask(sint32 value) {assert(value==1);++masks;}
static sint32 compose(void *context,const uint8 *rgb,uint32 w,uint32 h,uint32 number) {
 assert(context==&storage && rgb==storage.rgb && rgb[0]==0x55 && w==32 && h==16 && number==1);++composes;return compose_result;
}
'''
        code=code.replace('void *buffers;','struct TestBuffers *buffers;').replace('static struct { uint8 rgb','static struct TestBuffers { uint8 rgb')
        code+=fixture.function(source,'fmv_rectangle')
        code+='static void run(sint32 composed) {\n'+r'''
 XportFmvPresentation policy={0},*presentation=&policy;
 XportFmvFrame decoded_frame={32,16,1};StHEADER header_value={0};const StHEADER *header=&header_value;
 struct TestBuffers *buffers=&storage;uint32 *src=storage.vlc;
 DISPENV display;uint32 page_stride=0,width=0,height=0,final_frame=0;sint32 page=0,failed=0,skipped=0,ended=0,presented=0,progress=1;
 uint64 last_frame=0;policy.context=&storage;policy.compose=composed?compose:NULL;
 header_value.width=32;header_value.height=16;header_value.frameCount=1;
 composes=uploads=clears=dispwrites=masks=frees=0;fmv.decoded=0;fmv.buffers=&storage;memset(storage.rgb,0x55,sizeof(storage.rgb));
'''+branch+r'''
 if(composed){assert(!uploads && !clears && !dispwrites && !masks && page==0);assert(composes==(from_source || decode_ok));}
 else {assert(clears==1 && !composes);}
 assert(frees==!from_source);
 if((from_source || decode_ok) && (!composed || compose_result>0)) {
  assert(!failed && presented && fmv.decoded && width==32 && height==16 && last_frame==12345);
  if(!composed)assert(uploads==1 && dispwrites==1 && masks==1 && page==1);
 }else assert(failed && !presented && !fmv.decoded);
}
int main(void) {
 for(from_source=0;from_source<2;++from_source)for(decode_ok=0;decode_ok<2;++decode_ok)for(compose_result=-1;compose_result<=1;++compose_result){run(0);run(1);}
 return 0;
}
'''
        self.compile_run(code)
