"""Compile the production Web PCM clock with a controlled host timer."""
import os
import re
import unittest
from tests import test_pad_ports as fixture


@unittest.skipUnless(os.name == 'nt' and fixture.VCVARS.exists(), 'Requires native MSVC')
class WebAudioClockTests(unittest.TestCase):
    compile_run = fixture.PadPortsTests.compile_run

    def test_catchup_age_and_clock_lifecycle(self):
        source = (fixture.ROOT / 'src/platform/web/main.c').read_text()
        clock_globals = '\n'.join(re.findall(r'^static (?:uint32|double) audio_clock_\w+;', source, re.M))
        prefix = r'''
#include <stdint.h>
#include <assert.h>
#include <math.h>
#undef FIELD_RATE
#define FIELD_RATE 60
#define FIELD_RATE_NUMERATOR 53693175
#define FIELD_RATE_DENOMINATOR (3413 * 263)
#define SPU_SAMPLE_RATE 44100
#define XPORT_AUDIO_INPUT_FRAMES 1024
#define XPORT_AUDIO_OUTPUT_FRAMES 1024
typedef uint64_t uint64;typedef uint32_t uint32;typedef int32_t sint32;typedef int64_t sint64;typedef int16_t sint16;
static uint64 now;
static sint32 audio_active;
static uint32 g_xport_audio_backend_active,g_xport_audio_nonzero_buffers,g_xport_audio_peak,g_xport_audio_output_muted,g_xport_audio_submitted_buffers;
static sint16 audio_input[2048];static float audio_output[2048];static double observed_age;
static uint64 xport_timer_get(void){return now;}
static uint32 xport_field_sample_count(uint32 before,uint32 rate){return 1;}
static void spu_dispatch_pending_irq(void){}
static void spu_render(sint16 *out,uint32 count){out[0]=out[1]=0;}
static uint32 xport_audio_rate(void){return 48000;}
static void xport_audio_push(const float *out,uint32 frames,double age){observed_age=age;}
'''
        checks = r'''
static double age(uint32 before,uint32 rate){observed_age=999999;xport_audio_vblank(before,rate);return observed_age;}
int main(void){
    double period=1000000.0*FIELD_RATE_DENOMINATOR/FIELD_RATE_NUMERATOR,value=0;uint32 i;
    xport_audio_init();now=1000000;assert(age(100,60)==0);
    now=1000000+(uint64)period;assert(fabs(age(101,60))<0.000002);
    now=11000000;assert(age(102,60)>9.9);
    for(i=103;i<=698;++i)value=age(i,60);
    assert(fabs(value)<0.01);
    now=1000000+(uint64)(period*700);assert(fabs(age(800,60))<0.000002);
    assert(age(0,60)==0);assert(age(1,50)==0);
    xport_audio_shutdown();now+=100000000;xport_audio_init();assert(age(0xfffffffeu,60)==0);
    now+=(uint64)period;assert(fabs(age(0xffffffffu,60))<0.000002);
    now+=(uint64)period;assert(fabs(age(0,60))<0.000003);
    xport_audio_shutdown();xport_audio_init();now=1000000;assert(age(10,60)==0);
    now=11000000;assert(age(11,60)>9.9);
    for(i=12;i<16;++i)assert(age(i,60)>9.8);
    now+=(uint64)period;assert(fabs(age(16,60))<0.000002);
    now+=(uint64)period;assert(fabs(age(17,60))<0.000003);
    now+=1000000;assert(age(18,60)>0.9);
    now+=100000;assert(age(19,60)==0);
    now+=1000000;assert(age(20,60)>0.9);
    assert(age(21,60)>0.9);
    now+=100000;assert(age(22,60)==0);
    now+=(uint64)period;assert(fabs(age(600,60))<0.000002);
    for(i=601;i<610;++i)assert(age(i,60)>=-period/1000000.0-0.000002);
    now+=(uint64)period;assert(fabs(age(610,60))<period/1000000.0+0.000002);
    return 0;
}
'''
        functions = ''.join(fixture.function(source, name) for name in
                            ('xport_audio_init', 'xport_audio_shutdown', 'xport_audio_vblank'))
        self.compile_run(prefix + clock_globals + functions + checks)


if __name__ == '__main__':
    unittest.main()
