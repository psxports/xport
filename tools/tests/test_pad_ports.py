"""Compile actual input closures and exercise independent native pad ports."""

import os
import json
from pathlib import Path
import re
import subprocess
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
TEST_ARCH = os.environ.get('XPORT_TEST_ARCH', 'x86')
if TEST_ARCH not in ('x86', 'x64'):
    raise ValueError('XPORT_TEST_ARCH must be x86 or x64')
VCVARS = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / ('Microsoft Visual Studio/2022/Community/VC/Auxiliary/Build/vcvars64.bat' if TEST_ARCH == 'x64' else 'Microsoft Visual Studio/2022/Community/VC/Auxiliary/Build/vcvars32.bat')


def function(src, name):
    match = re.search(r'^.*\b' + re.escape(name) + r'\([^;\n]*\)\s*\n\{', src, re.M)
    if not match:
        raise AssertionError(f'Missing function {name}')
    begin = src.index('{', match.start())
    level = 1
    end = begin + 1
    while level:
        level += (src[end] == '{') - (src[end] == '}')
        end += 1
    return src[match.start():end] + '\n'


@unittest.skipUnless(os.name == 'nt' and VCVARS.exists(), 'Requires native MSVC')
class PadPortsTests(unittest.TestCase):
    def compile_run(self, source, pad_hack=None, *, c_standard=None):
        if c_standard not in (None, 'c11', 'c17'):
            raise ValueError('Unsupported fixture C standard')
        with tempfile.TemporaryDirectory(prefix='xport-pad-') as directory:
            folder = Path(directory)
            options = '' if pad_hack is None else f'#define XPORT_PAD_HACK {pad_hack}\n'
            (folder / 'test.c').write_text(options + '#define WND_TITLE "Pad test"\n#define WND_WIDTH 512\n#define WND_HEIGHT 256\n#define FIELD_RATE 50\n' + source)
            standard = '' if c_standard is None else ' /std:' + c_standard
            command = f'call "{VCVARS}" >nul && cl /nologo /Od /Zi /W3 /WX /wd4100 /wd4244{standard} /I"{ROOT / "src"}" test.c /Fe:test.exe user32.lib && test.exe'
            (folder / 'build.bat').write_text('@echo off\n' + command + '\n')
            result = subprocess.run(['cmd', '/d', '/c', 'build.bat'], cwd=folder, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_explicit_c17_fixture_contract(self):
        self.compile_run('#include "xport.h"\n_Static_assert(sizeof(uint32)==4,"Word width");\nint main(void){return 0;}', c_standard='c17')
        with self.assertRaises(ValueError):
            self.compile_run('', c_standard='c17 /invalid')

    def test_missing_xinput_slots_back_off_without_caching_live_state(self):
        src = (ROOT / 'src/platform/win/main.c').read_text()
        code = r'''
#include <windows.h>
#include <xinput.h>
#include <assert.h>
#include "xport.h"
#define XPORT_XINPUT_RETRY_MS 250
#define XINPUT_STICK_DPAD_THRESHOLD 13107
static uint64 platform_xinput_retry[4], now;
static uint32 calls[4], active;
uint64 xport_timer_get(void){return now;}
static DWORD _XInputGetState(DWORD index,XINPUT_STATE *state){
    ++calls[index];
    if(!(active & (1u<<index)))return ERROR_DEVICE_NOT_CONNECTED;
    state->Gamepad.sThumbLX=16384;
    return ERROR_SUCCESS;
}
'''
        code += ''.join(function(src, name) for name in ('xinput_to_pad', 'xinput_axis', 'xinput_query', 'xinput_read'))
        code += r'''
int main(void){
    uint8 axes[6];
    for(int i=0;i<120;++i){
        assert(!xinput_read(i%2,axes) && !axes[4] && axes[2]==128);
    }
    for(int i=0;i<4;++i){assert(calls[i]==1);}
    active=8;now=249999;xinput_read(0,axes);assert(!axes[4] && calls[3]==1);
    now=250000;xinput_read(0,axes);assert(axes[4] && axes[2]==192 && calls[3]==2);
    xinput_read(0,axes);assert(calls[3]==3 && calls[0]==2);
    active=0;xinput_read(0,axes);assert(!axes[4] && axes[2]==128 && calls[3]==4);
    xinput_read(0,axes);assert(calls[3]==4);
    return 0;
}
'''
        self.compile_run(code)

    def test_windows_pad_hack_is_explicit_and_preserves_axes(self):
        src = (ROOT / 'src/platform/win/main.c').read_text()
        prefix = r'''
#include <windows.h>
#include <xinput.h>
#include <assert.h>
#include <string.h>
#include <stdlib.h>
#include "xport.h"
static XportFunctionKeyHandler function_key_handler;
static uint32 function_keys, hotkey_count;
static sint32 test_hotkey(uint32 key) {if(key!=4)return 0;++hotkey_count;return 1;}
#define XINPUT_STICK_DPAD_THRESHOLD 13107
static XportDesktopInput desktop;
static uint32 platform_pad_buttons[2], platform_override_buttons, platform_gamepad_buttons[2];
static uint8 platform_input_type[2], platform_pad_analog[2][6], platform_hd_pressed[2];
static sint32 platform_pad_override, connected=1;
int xport_hd;
static XINPUT_GAMEPAD samples[2];
static DWORD WINAPI sample_state(DWORD index, XINPUT_STATE *state)
{
    if (index>1 || !connected) return ERROR_DEVICE_NOT_CONNECTED;
    state->Gamepad=samples[index]; return ERROR_SUCCESS;
}
static DWORD (WINAPI *_XInputGetState)(DWORD, XINPUT_STATE *)=sample_state;
'''
        body = ''.join(function(src, name) for name in ('xinput_to_pad', 'xinput_axis', 'xinput_query', 'xinput_read', 'xport_input_read', 'xport_input_analog'))
        checks = r'''
int main(void)
{
    uint8 axes[4]; uint32 buttons;
    samples[0].sThumbRX=-16384; samples[0].sThumbRY=-16384;
    samples[0].sThumbLX=16384; samples[0].sThumbLY=16384;
    samples[1].sThumbLX=-16384; samples[1].sThumbLY=-16384;
    buttons=xport_input_read(0);
    assert(buttons==(XPORT_PAD_HACK ? PADLright|PADLup : 0));
    assert(xport_input_analog(0,axes) && axes[0]==64 && axes[1]==192 && axes[2]==192 && axes[3]==64);
    samples[0].wButtons=XINPUT_GAMEPAD_DPAD_LEFT|XINPUT_GAMEPAD_DPAD_DOWN;
    buttons=xport_input_read(0);
    assert((buttons&(PADLleft|PADLdown))==(PADLleft|PADLdown));
    assert(xport_input_analog(0,axes));
    assert(axes[2]==(XPORT_PAD_HACK ? 0 : 192) && axes[3]==(XPORT_PAD_HACK ? 255 : 64));
    platform_pad_buttons[0]=PADLright|PADLup;
    buttons=xport_input_read(0);
    assert((buttons&(PADLleft|PADLdown|PADLright|PADLup))==(PADLleft|PADLdown|PADLright|PADLup));
    assert(xport_input_analog(0,axes));
    assert(axes[0]==64 && axes[1]==192);
    assert(axes[2]==(XPORT_PAD_HACK ? 128 : 192) && axes[3]==(XPORT_PAD_HACK ? 128 : 64));
    assert(xport_input_read(1)==(XPORT_PAD_HACK ? PADLleft|PADLdown : 0));
    assert(xport_input_analog(1,axes) && axes[2]==64 && axes[3]==192);
    platform_pad_buttons[0]=0; samples[0].wButtons=0;
    samples[0].sThumbLX=samples[0].sThumbLY=0;
    assert(xport_input_read(0)==0);
    assert(xport_input_analog(0,axes) && axes[0]==64 && axes[1]==192 && axes[2]==128 && axes[3]==128);
    connected=0; platform_pad_buttons[0]=PADLup;
    assert(xport_input_read(0)==PADLup && !xport_input_analog(0,axes));
    assert(axes[2]==128 && axes[3]==(XPORT_PAD_HACK ? 0 : 128));
    connected=1; platform_pad_override=1; platform_override_buttons=PADstart;
    assert(xport_input_read(0)==PADstart && !xport_input_analog(0,axes));
    assert(axes[0]==128 && axes[1]==128 && axes[2]==128 && axes[3]==128);
    return 0;
}
'''
        for option in [None, 0, 1]:
            with self.subTest(XPORT_PAD_HACK=option):
                self.compile_run(prefix + body + checks, option)

    def test_web_pad_hack_only_overrides_axes_when_enabled(self):
        src = (ROOT / 'src/platform/web/main.c').read_text()
        prefix = r'''
#include <assert.h>
#include <string.h>
#include <stdlib.h>
#include "xport.h"
static XportFunctionKeyHandler function_key_handler;
static uint32 function_keys, hotkey_count;
static sint32 test_hotkey(uint32 key) {if(key!=4)return 0;++hotkey_count;return 1;}
#define EMSCRIPTEN_KEEPALIVE
static uint32 platform_pad_buttons[2], platform_touch_buttons, platform_override_buttons, platform_gamepad_buttons[2];
static uint8 platform_input_type[2], platform_pad_analog[2][6], platform_hd_pressed[2];
static sint32 platform_pad_override;
int xport_hd;
static uint32 xport_gamepad_buttons(sint32 port, uint8 axes[6], sint32 pad_hack)
{
    assert(pad_hack==XPORT_PAD_HACK);
    axes[0]=64; axes[1]=192; axes[2]=192; axes[3]=64; axes[4]=1; axes[5]=6;
    return PADLleft|PADLdown;
}
int main(void);
'''
        body = ''.join(function(src, name) for name in ('xport_input_read', 'xport_input_analog'))
        checks = r'''
int main(void)
{
    uint8 axes[4];
    assert(xport_input_read(0)==(PADLleft|PADLdown));
    assert(xport_input_analog(0,axes));
    assert(axes[0]==64 && axes[1]==192);
    assert(axes[2]==(XPORT_PAD_HACK ? 0 : 192) && axes[3]==(XPORT_PAD_HACK ? 255 : 64));
    platform_pad_buttons[0]=PADLright; platform_touch_buttons=PADLup;
    assert(xport_input_read(0)==(PADLleft|PADLdown|PADLright|PADLup));
    assert(xport_input_analog(0,axes));
    assert(axes[2]==(XPORT_PAD_HACK ? 128 : 192) && axes[3]==(XPORT_PAD_HACK ? 128 : 64));
    assert(xport_input_read(1)==(PADLleft|PADLdown));
    assert(xport_input_analog(1,axes));
    assert(axes[2]==(XPORT_PAD_HACK ? 0 : 192) && axes[3]==(XPORT_PAD_HACK ? 255 : 64));
    return 0;
}
'''
        for option in [None, 0, 1]:
            with self.subTest(XPORT_PAD_HACK=option):
                self.compile_run(prefix + body + checks, option)

    def test_windows_keyboard_and_xinput_ports(self):
        src = (ROOT / 'src/platform/win/main.c').read_text()
        prefix = r'''
#include <windows.h>
#include <xinput.h>
#include <assert.h>
#include <string.h>
#include <stdlib.h>
#include "xport.h"
static XportFunctionKeyHandler function_key_handler;
static uint32 function_keys, hotkey_count;
static sint32 test_hotkey(uint32 key) {if(key!=4)return 0;++hotkey_count;return 1;}
static uint32 platform_pad_buttons[2], platform_override_buttons;
static uint32 platform_gamepad_buttons[2];
static uint8 platform_input_type[2];
static uint8 platform_pad_analog[2][6], platform_hd_pressed[2];
#define XINPUT_STICK_DPAD_THRESHOLD 13107
static sint32 platform_pad_override, platform_quit;
int xport_hd;
static void vid_free(void) {}
static HWND platform_window;
static uint32 platform_window_width, platform_window_height;
typedef DWORD (WINAPI *XInputGetStateProc)(DWORD, XINPUT_STATE *);
static XInputGetStateProc _XInputGetState;
typedef struct {WORD low, high;} HOST_VIBRATION;
#define XINPUT_VIBRATION HOST_VIBRATION
typedef DWORD (WINAPI *XInputSetStateProc)(DWORD, XINPUT_VIBRATION *);
static XInputSetStateProc _XInputSetState;
static XINPUT_VIBRATION platform_rumble[4], outputs[4];
static uint8 platform_rumble_valid[4];
static WORD gamepad_buttons[2] = {XINPUT_GAMEPAD_A, XINPUT_GAMEPAD_Y};
static uint32 window_switches;
static void switch_window_mode(void) { ++window_switches; }
static SHORT alt_state;
static SHORT test_key_state(int key) { assert(key==VK_MENU); return alt_state; }
#define GetKeyState test_key_state
static DWORD WINAPI fake_state(DWORD idx, XINPUT_STATE *state)
{
    if (idx != 1 && idx != 3) return ERROR_DEVICE_NOT_CONNECTED;
    memset(state, 0, sizeof(*state));
    state->Gamepad.wButtons = gamepad_buttons[idx == 3];
    return ERROR_SUCCESS;
}
static DWORD WINAPI fake_set_state(DWORD idx, XINPUT_VIBRATION *value)
{
    outputs[idx] = *value;
    return ERROR_SUCCESS;
}
'''
        body = function(src, 'platform_text_changed') + '#include "platform/text_input.h"\n'
        body += src[src.index("static XportDesktopInput desktop;"):src.index("static LRESULT CALLBACK window_proc")]
        body += ''.join(function(src, name) for name in ('key_to_pad', 'xinput_to_pad', 'xinput_axis', 'xinput_query', 'xinput_read', 'xinput_stop_rumble', 'xport_input_rumble', 'window_proc', 'xport_input_read', 'xport_input_override'))
        checks = r'''
int main(void)
{
    const WPARAM p1[] = {'W','S','A','D','I','J','K','L','1','Q','3','E',VK_RETURN,VK_BACK};
    const WPARAM p2[] = {VK_UP,VK_DOWN,VK_LEFT,VK_RIGHT,VK_NUMPAD5,VK_NUMPAD1,VK_NUMPAD2,VK_NUMPAD3,VK_NUMPAD7,VK_NUMPAD4,VK_NUMPAD9,VK_NUMPAD6,VK_RETURN,VK_ADD};
    const uint32 want[] = {PADLup,PADLdown,PADLleft,PADLright,PADRup,PADRleft,PADRdown,PADRright,PADL2,PADL1,PADR2,PADR1,PADstart,PADselect};
    unsigned i;
    for (i=0;i<14;i++)
    {
        LPARAM flags = i<4 || i==12 ? 1L<<24 : 0;
        assert(key_to_pad(0,p1[i],0)==want[i]);
        assert(key_to_pad(1,p1[i],0)==0);
        assert(key_to_pad(1,p2[i],flags)==want[i]);
        assert(key_to_pad(0,p2[i],flags)==0);
        window_proc(NULL,WM_KEYDOWN,p1[i],0);
        window_proc(NULL,WM_KEYDOWN,p2[i],flags);
        assert(xport_input_read(0)==want[i] && xport_input_read(1)==want[i]);
        window_proc(NULL,WM_KEYUP,p1[i],0);
        assert(xport_input_read(0)==0 && xport_input_read(1)==want[i]);
        window_proc(NULL,WM_KEYUP,p2[i],flags);
        assert(xport_input_read(1)==0);
    }
    assert(key_to_pad(1,VK_NUMPAD0,0)==0 && key_to_pad(1,VK_INSERT,0)==0);
    assert(key_to_pad(1,VK_END,0)==PADRleft);
    assert(key_to_pad(1,VK_DOWN,0)==PADRdown);
    assert(key_to_pad(1,VK_LEFT,0)==PADL1);
    assert(key_to_pad(1,VK_HOME,0)==PADL2);
    assert(key_to_pad(1,VK_PRIOR,0)==PADR2);
    assert(key_to_pad(1,VK_RIGHT,0)==PADR1);
    assert(key_to_pad(1,VK_NEXT,0)==PADRright);
    assert(key_to_pad(1,VK_CLEAR,0)==PADRup);
    window_proc(NULL,WM_KEYDOWN,'W',0);
    window_proc(NULL,WM_KEYDOWN,'K',0);
    window_proc(NULL,WM_KEYDOWN,VK_ADD,0);
    assert(xport_input_read(0)==(PADLup|PADRdown));
    assert(xport_input_read(1)==PADselect);
    window_proc(NULL,WM_KILLFOCUS,0,0);
    xport_pointer_mode(0);
    window_proc(NULL,WM_KEYDOWN,'G',0);
    window_proc(NULL,WM_KEYUP,'G',0);
    assert(!desktop.keys['G'] && desktop_pressed['G']);
    desktop.dx=9;
    window_proc(NULL,WM_KILLFOCUS,0,0);
    assert(!desktop.dx && !desktop_pressed['G'] && desktop.axes[0][1]==128);
    alt_state=(SHORT)0x8000;
    window_proc(NULL,WM_SYSKEYDOWN,VK_RETURN,(LPARAM)KF_ALTDOWN<<16);
    assert(window_switches==1);
    window_proc(NULL,WM_KEYDOWN,VK_RETURN,0);
    assert(window_switches==2);
    alt_state=0;
    window_proc(NULL,WM_KILLFOCUS,0,0);
    window_proc(NULL,WM_KEYDOWN,VK_RETURN,0);
    assert(window_switches==2);
    window_proc(NULL,WM_KEYUP,VK_RETURN,0);
    assert(xport_input_read(0)==0 && xport_input_read(1)==0);
    function_key_handler=test_hotkey;
    window_proc(NULL,WM_KEYDOWN,VK_F4,0);
    window_proc(NULL,WM_KEYDOWN,VK_F4,1L<<30);
    window_proc(NULL,WM_KEYUP,VK_F4,0);
    window_proc(NULL,WM_SYSKEYDOWN,VK_F4,(LPARAM)KF_ALTDOWN<<16);
    assert(hotkey_count==1 && platform_pad_buttons[0]==0 && platform_pad_buttons[1]==0);
    function_key_handler=NULL;
    window_proc(NULL,WM_KEYDOWN,VK_TAB,0);
    assert(xport_hd==1);
    window_proc(NULL,WM_KEYDOWN,VK_TAB,1L<<30);
    window_proc(NULL,WM_KEYUP,VK_TAB,0);
    assert(xport_hd==1);
    window_proc(NULL,WM_KEYDOWN,VK_TAB,0);
    assert(xport_hd==0 && platform_pad_buttons[0]==0 && platform_pad_buttons[1]==0);
    _XInputGetState=fake_state;
    _XInputSetState=fake_set_state;
    xport_input_rumble(0,100,200);
    assert(outputs[1].low==0 && outputs[1].high==0);
    assert(xport_input_read(0)==PADRdown && xport_input_read(1)==PADRup);
    xport_input_rumble(0,100,200); xport_input_rumble(1,300,400);
    assert(outputs[1].low==100 && outputs[3].low==300);
    window_proc(NULL,WM_KEYDOWN,'W',0);
    assert(outputs[1].low==0 && outputs[3].low==300);
    xport_input_read(0); xport_input_rumble(0,100,200);
    assert(platform_input_type[0]==0 && outputs[1].low==0);
    gamepad_buttons[0]|=XINPUT_GAMEPAD_B;
    xport_input_read(0); xport_input_rumble(0,100,200);
    assert(platform_input_type[0]==1 && outputs[1].low==100);
    window_proc(NULL,WM_KEYDOWN,'W',1L<<30);
    assert(platform_input_type[0]==1 && outputs[1].low==100);
    window_proc(NULL,WM_KEYUP,'W',0);
    window_proc(NULL,WM_KEYDOWN,VK_UP,1L<<24);
    assert(platform_input_type[0]==1 && platform_input_type[1]==0 && outputs[3].low==0);
    window_proc(NULL,WM_KEYUP,VK_UP,1L<<24);
    gamepad_buttons[1]=0; xport_input_read(1);
    gamepad_buttons[1]=XINPUT_GAMEPAD_Y; xport_input_read(1);
    xport_input_rumble(1,300,400);
    assert(platform_input_type[1]==1 && outputs[3].low==300);
    xport_input_override(1,PADL1);
    assert(xport_input_read(0)==PADL1 && xport_input_read(1)==PADRup);
    assert(xport_input_read(-1)==0 && xport_input_read(2)==0);
    return 0;
}
'''
        self.compile_run(prefix + body + checks)

    def test_sdk_packets_owner_buffers_and_serial(self):
        src = (ROOT / 'src/psx.c').read_text()
        prefix = r'''
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include <stdlib.h>
#include "xport.h"
static XportFunctionKeyHandler function_key_handler;
static uint32 function_keys, hotkey_count;
static sint32 test_hotkey(uint32 key) {if(key!=4)return 0;++hotkey_count;return 1;}
static uint8 *pad_packets[2], pad_current_id[2], memory[1024], pad_alignment[2][6];
static sint32 pad_active;
PAD_MAIN_MODE_DECL
static uint8 pad_main_mode_lock[2], pad_mode_chord[2];
static uint32 pad_main_mode_send_target, pad_main_mode_receive_target, bios_pad_initialized;
static uint32 native_pad_packet_owners[2], buttons[2], pad_buttons;
static sint32 capable[2]={1,1};
static uint32 native_pad_delay_cache, native_pad_actuator_budget;
static uint32 native_pad_cleanup_callback, native_pad_multitap_enable;
static sint32 bios_legacy_pad_enabled;
static uint32 bios_legacy_pad_destination;
static void pad_update_rumble(uint32 port) {}
void xport_input_rumble(sint32 port, uint16 low, uint16 high) {}
uint32 PAD_dr(void) {return 0;}
typedef struct {uint8 phase, received, acknowledged, ready, analog, axes[4]; uint16 buttons;} NativePadSerial;
static NativePadSerial native_pad_serial[2];
uint32 xport_input_read(sint32 port) {return buttons[port];}
sint32 xport_input_analog(sint32 port, uint8 axes[4]) {assert(port >= 0 && port < 2); if(!capable[port]){memset(axes,128,4);return 0;}axes[0]=17;axes[1]=33;axes[2]=201;axes[3]=241;return 1;}
static void xport_missing_pad_cleanup_callback(uint32 callback, uint32 owner) {assert(!"Unexpected replay cleanup callback");}
static uint32 xport_missing_pad_owner_callback(uint32 callback, uint32 owner) {assert(!"Unexpected replay owner callback"); return 0;}
static uint32 r_u32(uint32 addr) {uint32 val; memcpy(&val,memory+addr,4); return val;}
static uint16 r_u16(uint32 addr) {uint16 val; memcpy(&val,memory+addr,2); return val;}
static uint8 r_u8(uint32 addr) {return memory[addr];}
static sint32 w_u8(uint32 addr,uint32 val) {memory[addr]=val; return val;}
static sint32 w_u32(uint32 addr,uint32 val) {memcpy(memory+addr,&val,4); return val;}
'''
        prefix = prefix.replace('PAD_MAIN_MODE_DECL', re.findall(r'static sint32 pad_main_mode\[2\][^;]*;', src)[-1])
        body = ''.join(function(src, name) for name in ('pad_index', 'pad_native_input', 'PadRead', 'pad_publish', 'PadInitDirect', 'psx_pad_prepare_actuators', 'bios_native_pad_poll', 'PadStartCom', 'PadStopCom', 'PadGetState', 'PadInfoMode', 'PadSetMainMode', 'native_pad_serial_send', 'psx_pad_serial_read'))
        checks = r'''
int main(void)
{
    uint8 packets[2][8];
    uint32 port;
    memset(packets,0xff,sizeof(packets));
    pad_packets[0]=packets[0]; pad_packets[1]=packets[1];
    buttons[0]=PADLup|PADRdown; buttons[1]=PADLright|PADRup;
    native_pad_packet_owners[0]=32; native_pad_packet_owners[1]=320;
    {uint32 addr=700;memcpy(memory+80,&addr,4);addr=720;memcpy(memory+368,&addr,4);}
    bios_native_pad_poll(); assert(packets[0][0]==255 && packets[1][0]==255);
    PadStartCom(); bios_native_pad_poll();
    for(port=0;port<2;port++)
    {
        uint16 decoded=~((uint16)packets[port][2]<<8|packets[port][3]);
        assert(packets[port][0]==0 && packets[port][1]==(XPORT_PAD_DEFAULT_ANALOG?0x73:0x41));
        assert(decoded==buttons[port] && pad_current_id[port]==(XPORT_PAD_DEFAULT_ANALOG?7:4));
        assert(!memcmp(packets[port],memory+700+20*port,4));
        native_pad_serial_send(port,1); assert(psx_pad_serial_read(port)==255);
        native_pad_serial_send(port,0x42); assert(psx_pad_serial_read(port)==(XPORT_PAD_DEFAULT_ANALOG?0x73:0x41));
        native_pad_serial_send(port,0); assert(psx_pad_serial_read(port)==0x5a);
        native_pad_serial_send(port,0); assert(psx_pad_serial_read(port)==packets[port][2]);
        native_pad_serial_send(port,0); assert(psx_pad_serial_read(port)==packets[port][3]);
        if(XPORT_PAD_DEFAULT_ANALOG){for(uint32 axis=0;axis<4;++axis){native_pad_serial_send(port,0);assert(psx_pad_serial_read(port)==packets[port][4+axis]);}}
    }
    native_pad_packet_owners[0]=native_pad_packet_owners[1]=0;
    assert(PadGetState(0)==6 && PadGetState(0x10)==6);
    assert(PadInfoMode(0,1,0)==(XPORT_PAD_DEFAULT_ANALOG?7:4) && PadInfoMode(0,2,0)==7);
    assert(PadInfoMode(0,4,-1)==2 && PadInfoMode(0,4,1)==7);
    assert(PadSetMainMode(0,1,3)==1 && packets[0][1]==0x73 && packets[1][1]==(XPORT_PAD_DEFAULT_ANALOG?0x73:0x41));
    assert(packets[0][4]==17 && packets[0][5]==33 && packets[0][6]==201 && packets[0][7]==241);
    assert(PadSetMainMode(0,0,2)==1 && packets[0][1]==0x41);
    assert(PadSetMainMode(0x10,1,3)==1 && packets[1][1]==0x73);
    PadInitDirect(packets[0],packets[1]);bios_native_pad_poll();
    assert(packets[0][1]==(XPORT_PAD_DEFAULT_ANALOG?0x73:0x41) && packets[1][1]==(XPORT_PAD_DEFAULT_ANALOG?0x73:0x41));
    PadStopCom(); buttons[0]=buttons[1]=0; bios_native_pad_poll();
    assert(packets[0][2]!=(uint8)255 && packets[1][2]!=(uint8)255);
    assert(PadGetState(0)==0 && PadGetState(0x10)==0);
    PadStartCom(); bios_native_pad_poll();
    assert(packets[0][2]==255 && packets[1][2]==255);
    {
        uint32 chord=PADstart|PADselect;
        sint32 initial=pad_main_mode[0];
        buttons[0]=chord|PADRdown;bios_native_pad_poll();
        assert(pad_main_mode[0]==!initial && pad_main_mode[1]==XPORT_PAD_DEFAULT_ANALOG);
        assert(PadRead(0)==PADRdown && PadRead(1)==0);
        for(uint32 repeat=0;repeat<50;++repeat){bios_native_pad_poll();assert(pad_main_mode[0]==!initial && PadRead(0)==PADRdown);}
        buttons[0]=PADstart|PADRdown;assert(PadRead(0)==PADRdown);
        buttons[0]=chord|PADRdown;bios_native_pad_poll();assert(pad_main_mode[0]==!initial);
        buttons[0]=0;bios_native_pad_poll();buttons[0]=chord;bios_native_pad_poll();assert(pad_main_mode[0]==initial);
        buttons[0]=0;buttons[1]=chord;bios_native_pad_poll();assert(pad_main_mode[0]==initial && pad_main_mode[1]==!XPORT_PAD_DEFAULT_ANALOG);
        buttons[1]=0;bios_native_pad_poll();assert(PadSetMainMode(0,1,3));
        buttons[0]=chord;bios_native_pad_poll();assert(pad_main_mode[0]==1 && PadRead(0)==0);
        assert(PadSetMainMode(0,0,3));assert(pad_main_mode[0]==0);
        buttons[0]=0;bios_native_pad_poll();assert(PadSetMainMode(0,1,2));
        buttons[0]=chord;bios_native_pad_poll();assert(pad_main_mode[0]==0);
        PadInitDirect(packets[0],packets[1]);bios_native_pad_poll();
        assert(pad_main_mode[0]==XPORT_PAD_DEFAULT_ANALOG && PadRead(0)==0);
        native_pad_packet_owners[0]=32;assert(PadRead(0)==chord);
        native_pad_packet_owners[0]=0;assert(PadRead(0)==0);
        buttons[0]=0;bios_native_pad_poll();capable[0]=0;buttons[0]=chord;
        bios_native_pad_poll();assert(packets[0][1]==0x41 && PadRead(0)==chord);
        for(uint32 axis=0;axis<4;++axis){assert(packets[0][4+axis]==128);}
        buttons[0]=0;bios_native_pad_poll();capable[0]=1;bios_native_pad_poll();
        assert(packets[0][1]==(XPORT_PAD_DEFAULT_ANALOG?0x73:0x41));
        native_pad_packet_owners[0]=32;buttons[0]=chord;
        assert(PadRead(0)==chord && pad_main_mode[0]==XPORT_PAD_DEFAULT_ANALOG);
        native_pad_packet_owners[0]=0;buttons[0]=0;bios_native_pad_poll();
        assert(PadSetMainMode(0,1,2));buttons[0]=chord;
        native_pad_serial[0].phase=0;native_pad_serial_send(0,1);native_pad_serial_send(0,0x42);
        assert(psx_pad_serial_read(0)==0x41 && pad_main_mode[0]==0);
        native_pad_serial_send(0,0);native_pad_serial_send(0,0);assert(psx_pad_serial_read(0)==255);
        native_pad_serial_send(0,0);assert(psx_pad_serial_read(0)==255);
        assert(PadRead(-1)==0 && PadRead(2)==0);
    }
    return 0;
}
'''
        for default in [None, 0, 1]:
            with self.subTest(XPORT_PAD_DEFAULT_ANALOG=default):
                option='' if default is None else f'#define XPORT_PAD_DEFAULT_ANALOG {default}\n'
                self.compile_run(option + prefix + body + checks)

    def test_web_keyboard_touch_and_override_ports(self):
        src = (ROOT / 'src/platform/web/main.c').read_text()
        prefix = r'''
#include <assert.h>
#include <string.h>
#include <stdlib.h>
#include "xport.h"
static XportFunctionKeyHandler function_key_handler;
static uint32 function_keys, hotkey_count;
static sint32 test_hotkey(uint32 key) {if(key!=4)return 0;++hotkey_count;return 1;}
#define EM_TRUE 1
#define EM_FALSE 0
#define EMSCRIPTEN_EVENT_KEYDOWN 2
#define EMSCRIPTEN_EVENT_KEYUP 3
#define EMSCRIPTEN_KEEPALIVE
typedef int EM_BOOL;
typedef struct {char code[32], key[32]; int repeat, altKey, ctrlKey, metaKey; uint32 keyCode, location;} EmscriptenKeyboardEvent;
int xport_hd;
typedef struct {int unused;} EmscriptenFocusEvent;
static uint32 platform_pad_buttons[2],platform_touch_buttons,platform_override_buttons;
static uint32 platform_gamepad_buttons[2], gamepad_buttons[2] = {PADL1, PADR1};
static uint8 platform_input_type[2];
static uint8 platform_pad_analog[2][6], platform_hd_pressed[2];
static sint32 platform_pad_override;
static uint16 outputs[2][2];
typedef EM_BOOL (*KeyCallback)(sint32,const EmscriptenKeyboardEvent *,void *);
typedef EM_BOOL (*FocusCallback)(sint32,const EmscriptenFocusEvent *,void *);
static KeyCallback key_listeners[2][16];
static unsigned listener_counts[3];
#define EMSCRIPTEN_EVENT_TARGET_WINDOW ((const char *)2)
static int register_key(unsigned type,KeyCallback callback) {
 if(!callback)listener_counts[type]=0;
 else { assert(listener_counts[type]<16);key_listeners[type][listener_counts[type]++]=callback; }
 return 0;
}
static int emscripten_set_keydown_callback(const char *target,void *user,int capture,KeyCallback callback) {
 assert(target==EMSCRIPTEN_EVENT_TARGET_WINDOW && !user && capture);return register_key(0,callback);
}
static int emscripten_set_keyup_callback(const char *target,void *user,int capture,KeyCallback callback) {
 assert(target==EMSCRIPTEN_EVENT_TARGET_WINDOW && !user && capture);return register_key(1,callback);
}
static int emscripten_set_blur_callback(const char *target,void *user,int capture,FocusCallback callback) {
 assert(target==EMSCRIPTEN_EVENT_TARGET_WINDOW && !user && capture);
 if(!callback)listener_counts[2]=0;else ++listener_counts[2];return 0;
}
static sint32 xport_gamepad_rumble(sint32 port, uint16 low, uint16 high, sint32 query) {outputs[port][0]=low;outputs[port][1]=high;return 1;}
static uint32 xport_gamepad_buttons(sint32 port, uint8 axes[6], sint32 pad_hack) {memset(axes,128,4); axes[4]=axes[5]=0; return gamepad_buttons[port];}
'''
        body = function(src, 'platform_text_changed') + '#include "platform/text_input.h"\n'
        body += 'void ' + function(src, 'xport_touch_set').lstrip()
        body += ''.join(function(src, name) for name in ('xport_input_rumble', 'key_to_pad', 'key_event', 'blur_event', 'xport_input_read', 'xport_input_override', 'xport_input_init'))
        checks = r'''
int main(void)
{
    const char *p1[]={"KeyW","KeyS","KeyA","KeyD","KeyI","KeyJ","KeyK","KeyL","Digit1","KeyQ","Digit3","KeyE","Enter","Backspace"};
    const char *p2[]={"ArrowUp","ArrowDown","ArrowLeft","ArrowRight","Numpad5","Numpad1","Numpad2","Numpad3","Numpad7","Numpad4","Numpad9","Numpad6","NumpadEnter","NumpadAdd"};
    const uint32 want[]={PADLup,PADLdown,PADLleft,PADLright,PADRup,PADRleft,PADRdown,PADRright,PADL2,PADL1,PADR2,PADR1,PADstart,PADselect};
    EmscriptenKeyboardEvent event = {0};
    unsigned i;
    for(i=0;i<6;++i)xport_input_init();
    assert(listener_counts[0]==1 && listener_counts[1]==1 && listener_counts[2]==1);
    function_key_handler=test_hotkey;
    memcpy(event.code,"F4",3);
    assert(key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL)==EM_TRUE && hotkey_count==1);
    event.repeat=1;
    assert(key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL)==EM_TRUE && hotkey_count==1);
    assert(key_event(EMSCRIPTEN_EVENT_KEYUP,&event,NULL)==EM_TRUE);
    event.repeat=0;event.altKey=1;
    assert(key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL)==EM_FALSE && hotkey_count==1);
    event.altKey=0;event.ctrlKey=1;
    assert(key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL)==EM_FALSE && hotkey_count==1);
    event.ctrlKey=0;function_key_handler=NULL;
    memcpy(event.code,"Tab",4);
    for(i=0;i<listener_counts[0];++i)key_listeners[0][i](EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL);
    assert(xport_hd==1 && platform_pad_buttons[0]==0 && platform_pad_buttons[1]==0);
    event.repeat=1;key_listeners[0][0](EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL);assert(xport_hd==1);
    event.repeat=0;key_listeners[0][0](EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL);assert(xport_hd==0);
    for(i=0;i<14;i++)
    {
        assert(key_to_pad(0,p1[i])==want[i] && key_to_pad(1,p1[i])==0);
        assert(key_to_pad(1,p2[i])==want[i] && key_to_pad(0,p2[i])==0);
        memcpy(event.code,p2[i],strlen(p2[i])+1);
        assert(key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL)==EM_TRUE);
        assert(platform_pad_buttons[0]==0 && platform_pad_buttons[1]==want[i]);
        key_event(3,&event,NULL);
        assert(platform_pad_buttons[1]==0);
    }
    memcpy(event.code,"Tab",4);
    assert(key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL)==EM_TRUE && xport_hd==1);
    event.repeat=1;
    key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL);
    assert(xport_hd==1);
    event.repeat=0;
    key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL);
    assert(xport_hd==0 && platform_pad_buttons[0]==0 && platform_pad_buttons[1]==0);
    assert(key_to_pad(1,"Numpad0")==0);
    platform_touch_buttons=PADRdown;
    assert(xport_input_read(0)==(PADL1|PADRdown) && xport_input_read(1)==PADR1);
    xport_input_rumble(0,100,200); xport_input_rumble(1,300,400);
    assert(outputs[0][0]==100 && outputs[1][0]==300);
    memcpy(event.code,"KeyW",5);
    key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL);
    xport_input_read(0); xport_input_rumble(0,100,200);
    assert(platform_input_type[0]==0 && outputs[0][0]==0 && outputs[1][0]==300);
    gamepad_buttons[0]|=PADRdown;
    xport_input_read(0); xport_input_rumble(0,100,200);
    assert(platform_input_type[0]==1 && outputs[0][0]==100);
    event.repeat=1; key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL);
    assert(platform_input_type[0]==1 && outputs[0][0]==100);
    key_event(3,&event,NULL);
    memcpy(event.code,"ArrowUp",8); event.repeat=0;
    key_event(EMSCRIPTEN_EVENT_KEYDOWN,&event,NULL);
    assert(platform_input_type[0]==1 && platform_input_type[1]==0 && outputs[1][0]==0);
    key_event(3,&event,NULL);
    gamepad_buttons[1]=0; xport_input_read(1);
    gamepad_buttons[1]=PADR1; xport_input_read(1); xport_input_rumble(1,300,400);
    assert(outputs[1][0]==300);
    xport_touch_set(PADRup);
    assert(platform_input_type[0]==0 && outputs[0][0]==0 && outputs[1][0]==300);
    xport_input_read(0); xport_input_rumble(0,100,200);
    assert(outputs[0][0]==0);
    xport_input_override(1,PADselect);
    assert(xport_input_read(0)==PADselect && xport_input_read(1)==PADR1);
    platform_pad_buttons[0]=platform_pad_buttons[1]=PADstart;
    blur_event(0,NULL,NULL);
    assert(platform_pad_buttons[0]==0 && platform_pad_buttons[1]==0);
    assert(xport_input_read(-1)==0 && xport_input_read(2)==0);
    return 0;
}
'''
        self.compile_run(prefix + body + checks)


class WebGamepadTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Requires Node')
    def test_sparse_connected_gamepads_use_distinct_ports(self):
        src = (ROOT / 'src/platform/web/main.c').read_text()
        start = src.index('EM_JS(uint32, xport_gamepad_buttons,')
        body = src[src.index('{', start) + 1:src.index('\n});', start)]
        script = '''const assert=require('node:assert/strict');
const HEAPU8=new Uint8Array(32);
const invoke=new Function('navigator','player','axes','pad_hack','HEAPU8',BODY);
const read=(navigator,player,hack=1)=>invoke(navigator,player,8,hack,HEAPU8);
const pad=()=>({connected:true,axes:[0,0],buttons:Array.from({length:16},()=>({pressed:false,value:0}))});
const p0=pad(),p1=pad();p0.buttons[0].pressed=true;p1.buttons[3].pressed=true;
const nav={getGamepads:()=>[null,{connected:false},p0,null,p1]};
assert.equal(read(nav,0),0x40);assert.equal(read(nav,1),0x10);assert.equal(read(nav,2),0);
p0.axes=[-1,1];p1.axes=[1,-1];
assert.equal(read(nav,0),0xc040);assert.equal(read(nav,1),0x3010);
p0.connected=false;assert.equal(read(nav,0),0x3010);assert.equal(read(nav,1),0);
assert.equal(read({},0),0);
assert.deepEqual(Array.from(HEAPU8.slice(8,14)),[128,128,128,128,0,0]);
p1.axes=[-1,1,0.5,-0.5];p1.buttons[12].pressed=true;
assert.equal(read(nav,0),0xd010);
assert.deepEqual(Array.from(HEAPU8.slice(8,14)),[192,64,0,255,1,1]);
assert.equal(read(nav,0,0),0x1010);
assert.deepEqual(Array.from(HEAPU8.slice(8,14)),[192,64,0,255,1,1]);
p1.buttons[12].pressed=false;
assert.equal(read(nav,0,0),0x10);
assert.equal(read(nav,0,1),0xc010);
p1.axes=[0,0,1,-1];
assert.equal(read(nav,0,0),0x10);assert.equal(read(nav,0,1),0x10);
assert.deepEqual(Array.from(HEAPU8.slice(8,14)),[255,0,128,128,1,0]);
'''.replace('BODY', json.dumps(body))
        result = subprocess.run([shutil.which('node'), '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
