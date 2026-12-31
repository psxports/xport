"""Validate packed triple projection through the existing shared GTE owner."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
from tests.test_pad_ports import function


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--architecture', choices=('x86', 'x64'), default='x86')
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    source = (ROOT / 'src/psx.c').read_text(encoding='utf-8-sig')
    names = ('mac_shift12', 'clamp_ir', 'clamp_sxy', 'clamp_sz', 'finish_flag', 'transform', 'gte_unr_divide', 'gte_project_depth_step', 'gte_project3_full_depth', 'RotTransPers3N')
    closure = '\n'.join(function(source, n) for n in names)
    fixture = r'''
#include "psx.h"
#include <assert.h>
#include <setjmp.h>
#include <stdlib.h>
#include <string.h>
static PsxGteSnapshot gte;
static jmp_buf division_trap;
__declspec(noreturn) static void fixture_abort(void) { longjmp(division_trap, 1); }
#define abort fixture_abort
''' + closure
    fixture += r'''
static uint32 seed = 112233;
static uint32 next(void) { seed = seed * 1664525 + 1013904223; return seed; }
static void setup(void) {
    memset(&gte, 0, sizeof(gte));
    gte.rotation.m[0][0] = gte.rotation.m[1][1] = gte.rotation.m[2][2] = 4096;
    gte.h = 1000;
}
static void reference(uint8 *memory, uint32 input_offset, uint32 xy_offset, uint32 depth_offset, uint32 flag_offset, sint32 count) {
    sint32 group, vertex, xy[3], depth[3], flags;
    SVECTOR vertices[3];
    uint16 packed;
    for (group = 0; group < (count > 0 ? count : 1); ++group) {
        memcpy(vertices, memory + input_offset + group * 24, 24);
        gte_project3_full_depth(vertices, xy, depth, &flags);
        memcpy(memory + xy_offset + group * 12, xy, 12);
        for (vertex = 0; vertex < 3; ++vertex) {
            packed = (uint16)depth[vertex];
            memcpy(memory + depth_offset + group * 6 + vertex * 2, &packed, 2);
        }
        packed = (uint16)((uint32)flags >> 12);
        memcpy(memory + flag_offset + group * 2, &packed, 2);
    }
}
int main(void) {
    __declspec(align(16)) uint8 memory[1024], expected[1024], original[1024];
    SVECTOR *vertices = (SVECTOR *)(memory + 32);
    sint32 xy[3], depth[3], flags, groups;
    uint32 test, i, xy_offset, depth_offset, flag_offset;
    PsxGteSnapshot initial, result;
    assert(sizeof(SVECTOR) == 8 && sizeof(sint32) == 4 && sizeof(uint16) == 2);
    setup();
    vertices[0].vx = 100; vertices[0].vy = 200; vertices[0].vz = 1000;
    vertices[1].vx = -100; vertices[1].vy = -200; vertices[1].vz = 1000;
    vertices[2].vx = 0; vertices[2].vy = 0; vertices[2].vz = 2000;
    RotTransPers3N(vertices, xy, (uint16 *)(memory + 400), (uint16 *)(memory + 500), 1);
    assert((uint16)xy[0] == 100 && (uint16)((uint32)xy[0] >> 16) == 200);
    assert((sint16)xy[1] == -100 && (sint16)((uint32)xy[1] >> 16) == -200 && xy[2] == 0);
    assert(*(uint16 *)(memory + 400) == 1000 && *(uint16 *)(memory + 402) == 1000 && *(uint16 *)(memory + 404) == 2000);
    assert(*(uint16 *)(memory + 500) == 0);
    for (test = 0; test < 520; ++test) {
        setup();
        gte.h = (uint16)next();
        gte.ofx = (sint32)(next() % 4096) - 2048;
        gte.ofy = (sint32)(next() % 4096) - 2048;
        for (i = 0; i < 3; ++i) gte.translation[i] = (sint32)(next() % 100001) - 50000;
        for (i = 0; i < sizeof(memory); ++i) memory[i] = (uint8)next();
        groups = test < 512 ? (sint32)(test % 5) + 1 : -(sint32)(test - 512);
        xy_offset = test % 4 == 0 ? 40 : 256;
        depth_offset = test % 4 == 1 ? 48 : 512;
        flag_offset = test % 4 == 2 ? 60 : (test % 4 == 3 ? 260 : 768);
        memcpy(expected,memory,sizeof(memory)); initial = gte;
        reference(expected,32,xy_offset,depth_offset,flag_offset,groups); result = gte;
        gte = initial;
        RotTransPers3N(vertices,(sint32 *)(memory + xy_offset),(uint16 *)(memory + depth_offset),(uint16 *)(memory + flag_offset),groups);
        assert(memcmp(memory,expected,sizeof(memory)) == 0 && memcmp(&gte,&result,sizeof(gte)) == 0);
    }
    setup(); memset(memory,0x5A,sizeof(memory)); memcpy(original,memory,sizeof(memory));
    initial = gte;
    gte_project3_full_depth(vertices,xy,depth,&flags); result = gte;
    gte = initial;
    if (setjmp(division_trap) == 0) {
        RotTransPers3N(vertices,(sint32 *)(memory + 256),(uint16 *)(memory + 512),(uint16 *)(memory + 768),INT32_MIN);
        assert(0);
    }
    assert(memcmp(memory,original,sizeof(memory)) == 0 && memcmp(&gte,&result,sizeof(gte)) == 0);
    return 0;
}
'''
    path = out / 'gte-batch-test.c'
    path.write_text(fixture,encoding='utf-8')
    (out / 'config.h').write_text('#define WND_TITLE "GTE batch test"\n#define WND_WIDTH 320\n#define WND_HEIGHT 240\n#define FIELD_RATE 60\n',encoding='utf-8')
    setup = Path('C:/Program Files/Microsoft Visual Studio/2022/Community/VC/Auxiliary/Build') / ('vcvars64.bat' if args.architecture == 'x64' else 'vcvars32.bat')
    script = out / 'build-run.bat'
    script.write_text('@echo off\ncall "' + str(setup) + '" >nul\ncl /nologo /Od /MDd /W3 /WX /I. /FIconfig.h /I"' + str(ROOT / 'src') + '" gte-batch-test.c /Fe:gte-batch-test.exe\nif errorlevel 1 exit /b %errorlevel%\ngte-batch-test.exe\nexit /b %errorlevel%\n',encoding='utf-8')
    with (out / 'build-run.log').open('w',encoding='utf-8') as log:
        result = subprocess.run(['cmd','/d','/c',str(script)],cwd=out,stdout=log,stderr=subprocess.STDOUT,timeout=60)
    report = dict(result='PASS' if result.returncode == 0 else 'FAIL',exit_code=result.returncode,architecture=args.architecture,cases=520,identity_numeric_case=True,int_min_trap_before_output=True,scope='Exact current RotTransPers3N and existing GTE project3/dependency closure; native packed outputs, flags/depth widths, canaries, overlapping input/output, multi-group and nonpositive counts, complete same-owner GTE state; no hardware timing or game/Web pixels proof',fixture_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),sdk_source_sha256=hashlib.sha256((ROOT / 'src/psx.c').read_bytes()).hexdigest())
    (out / 'result.json').write_text(json.dumps(report,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report))
    raise SystemExit(result.returncode)


if __name__ == '__main__':
    main()
