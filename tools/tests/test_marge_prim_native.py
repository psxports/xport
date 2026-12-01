"""Check the shared guest/native packet-header merge contract"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
from tests import test_pad_ports as pad_tests


class MargePrimNativeTests(unittest.TestCase):
    compile_run = pad_tests.PadPortsTests.compile_run

    def test_all_lengths_aliases_and_invalid_native_headers(self):
        gpu = (ROOT / 'src/psx_gpu.c').read_text(encoding='utf-8-sig')
        code = r'''
#include "psx.h"
#include <assert.h>
#include <setjmp.h>
#include <stdlib.h>
#include <string.h>
static uint32 ram[16], events[8][3], used, native_stores;
static jmp_buf trap;
static void event(uint32 kind, uint32 address, uint32 value) {
    assert(used < 8); events[used][0]=kind; events[used][1]=address;
    events[used++][2]=value;
}
uint8 r_u8(uint32 address) {
    uint8 value; assert(address < sizeof(ram)); value=((uint8 *)ram)[address];
    event(0,address,value); return value;
}
sint32 w_u8(uint32 address, uint32 value) {
    assert(address < sizeof(ram)); event(1,address,value); ((uint8 *)ram)[address]=(uint8)value;
    return 1;
}
sint32 w_u32(uint32 address, uint32 value) {
    assert(!(address & 3) && address+4 <= sizeof(ram)); event(2,address,value);
    memcpy((uint8 *)ram+address,&value,4);
    return 1;
}
sint32 xport_store_u8(void *address, uint32 value) {
    ++native_stores; *(uint8 *)address=(uint8)value; return 1;
}
__declspec(noreturn) static void fail(void) { longjmp(trap,1); }
#define abort fail
'''
        for name in ['gpu_marge_length', 'MargePrim', 'MargePrimNative']:
            code += pad_tests.function(gpu, name)
        code += r'''
int main(void) {
    uint32 first, second, a, b, i, headers[16], expected[16], snapshot[16];
    sint32 result, wanted;
    for(first=0;first<4;++first) for(second=0;second<4;++second)
    for(a=0;a<256;++a) for(b=0;b<256;++b) {
        for(i=0;i<16;++i) headers[i]=0x5a123456u+i;
        ((uint8 *)headers)[first*4+3]=(uint8)a;
        ((uint8 *)headers)[second*4+3]=(uint8)b;
        memcpy(expected,headers,sizeof(expected));
        wanted=(sint32)((expected[first]>>24)+(expected[second]>>24)+1);
        if(wanted>=17) wanted=-1;
        else { ((uint8 *)expected)[first*4+3]=(uint8)wanted; expected[second]=0; }
        used=native_stores=0;
        result=MargePrimNative(headers+first,headers+second);
        assert(result==(wanted<0?-1:0) && !memcmp(headers,expected,sizeof(headers)));
        assert(!used && native_stores==(wanted<0?0u:1u));
        for(i=0;i<16;++i) ram[i]=0x5a123456u+i;
        ((uint8 *)ram)[first*4+3]=(uint8)a;
        ((uint8 *)ram)[second*4+3]=(uint8)b;
        used=0; result=MargePrim(first*4,second*4);
        assert(result==(wanted<0?-1:0) && !memcmp(ram,expected,sizeof(ram)));
        assert(used==(wanted<0?2u:4u));
        assert(events[0][0]==0 && events[0][1]==first*4+3);
        assert(events[1][0]==0 && events[1][1]==second*4+3);
        if(wanted>=0) {
            assert(events[2][0]==1 && events[2][1]==first*4+3 && events[2][2]==(uint32)wanted);
            assert(events[3][0]==2 && events[3][1]==second*4 && !events[3][2]);
        }
    }
    for(i=0;i<4;++i) {
        memset(headers,0x4a,sizeof(headers)); memcpy(snapshot,headers,sizeof(headers));
        used=native_stores=0;
        if(!setjmp(trap)) {
            if(i==0) MargePrimNative(NULL,headers);
            if(i==1) MargePrimNative(headers,NULL);
            if(i==2) MargePrimNative((uint32 *)((uint8 *)headers+1),headers);
            if(i==3) MargePrimNative(headers,(uint32 *)((uint8 *)headers+1));
            assert(0);
        }
        assert(!used && !native_stores && !memcmp(headers,snapshot,sizeof(headers)));
    }
    return 0;
}
'''
        self.compile_run(code)


if __name__ == '__main__':
    if '--worker' in sys.argv:
        sys.argv.remove('--worker')
        unittest.main()
    else:
        from windows_desktop import run_hidden_desktop
        result = run_hidden_desktop(
            [sys.executable, '-B', str(Path(__file__).resolve()), '--worker', '-v', *sys.argv[1:]],
            cwd=ROOT / 'tools', capture_output=True, text=True, timeout=180)
        print(result.stdout + result.stderr)
        raise SystemExit(result.returncode)
