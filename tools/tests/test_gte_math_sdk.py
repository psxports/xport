"""Exercise shared matrix and cross-product APIs through the actual GTE."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from tests.test_pad_ports import VCVARS, function

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.name == 'nt' and VCVARS.exists(), 'Requires MSVC')
class GteMathSdkTests(unittest.TestCase):
    def test_matrix_alias_padding_and_cross_product_state(self):
        source = (ROOT / 'src/psx.c').read_text()
        bodies = {}
        def collect(name):
            if name in bodies:
                return
            try:
                body = function(source, name)
            except AssertionError:
                return
            bodies[name] = body
            for call in set(re.findall(r'\b([A-Za-z_]\w*)\s*\(', body)):
                collect(call)
        for name in ('xport_gte_execute', 'xport_gte_write_data',
                     'xport_gte_read_data', 'xport_gte_read_flag',
                     'xport_gte_write_control', 'xport_gte_read_control',
                     'MulMatrix0', 'MulMatrix2', 'SetMulMatrix',
                     'ApplyMatrixSV', 'ApplyMatrixLV', 'ApplyTransposeMatrixLV', 'OuterProduct0', 'CompMatrix',
                     'VectorNormal', 'VectorNormalS', 'VectorNormalSS',
                     'xport_gte_bind_normalization_profile', 'InitGeom'):
            collect(name)
        declarations = ''.join(body.split('{', 1)[0].strip() + ';\n' for body in bodies.values())
        globals_start = source.index('static PsxGteSnapshot gte;')
        globals_end = source.index('/* Functions. */', globals_start)
        profile_start = source.index('static const sint16 *normalization_profile_table;')
        profile_end = source.index('void xport_gte_bind_normalization_profile', profile_start)
        reciprocal = re.search(r'static const sint16 psyq_rsqrt_table\[192\] = \{.*?\};', source, re.S).group()
        closure = (source[globals_start:globals_end] + source[profile_start:profile_end] +
                   reciprocal + '\n' + declarations + ''.join(bodies.values()))
        fixture = r'''
#include "psx.h"
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
/* Native fixture memory backend */


'''
        fixture += closure + r'''#include <string.h>


int main(void)
{
    uint32 wire_word_1;
    MATRIX identity = {{{4096,0,0},{0,4096,0},{0,0,4096}}, {17,18,19}};
    MATRIX right = {{{1024,2048,3072},{-4096,512,256},{4,8,-16}}, {21,22,23}};
    MATRIX product, inplace;
    SVECTOR vertex = {32767,-32768,20,12345};
    VECTOR left = {1,2,3,0x12345678}, other = {4,5,6,0x11223344};
    uint32 controls[5], index;
    memcpy(&product, &identity, sizeof(product));
    memcpy(&inplace, &right, sizeof(inplace));
    MulMatrix0(&identity, &right, &product);
    assert(memcmp(product.m, right.m, 18) == 0);
    assert(*(const uint16 *)((uint8 *)&product + 18) == 0xFFFF);
    assert(product.t[0] == 17 && product.t[2] == 19);
    MulMatrix2(&identity, &inplace);
    assert(memcmp(inplace.m, product.m, 20) == 0);
    assert(inplace.t[0] == 21 && inplace.t[2] == 23);
    assert(SetMulMatrix(&identity, &right) == &identity);
    for (index = 0; index < 5; ++index)
        assert(xport_gte_read_control(index) == (index == 4 ? (uint32)-16 : (memcpy(&wire_word_1, (uint8 *)&product + index * 4, sizeof(wire_word_1)), wire_word_1)));
    xport_gte_write_control(5, 123456);
    identity.m[0][0] = 8192;
    identity.m[1][1] = 8192;
    assert(ApplyMatrixSV(&identity, &vertex, &vertex) == &vertex);
    assert(vertex.vx == 32767 && vertex.vy == -32768 && vertex.vz == 20);
    assert(vertex.pad == 12345);
    assert((sint32)xport_gte_read_data(25) == 65534);
    assert((sint32)xport_gte_read_data(26) == -65536);
    assert((xport_gte_read_flag() & 0x01800000) == 0x01800000);
    assert(xport_gte_read_control(5) == 123456);
    for (index = 0; index < 5; ++index) {
        xport_gte_write_control(index, 0x12345678 + index);
        controls[index] = xport_gte_read_control(index);
    }
    OuterProduct0(&left, &other, &left);
    assert(left.vx == -3 && left.vy == 6 && left.vz == -3);
    assert(left.pad == 0x12345678);
    assert((sint32)xport_gte_read_data(25) == -3);
    assert((sint32)xport_gte_read_data(9) == -3);
    for (index = 0; index < 5; ++index)
        assert(xport_gte_read_control(index) == controls[index]);
    left.vx = 32767; left.vy = -32768; left.vz = 32767;
    other.vx = -32768; other.vy = 32767; other.vz = -32768;
    OuterProduct0(&left, &other, &other);
    assert(other.vx == 65535 && other.vy == 0 && other.vz == -65535);
    assert((sint32)xport_gte_read_data(9) == 32767);
    assert((sint32)xport_gte_read_data(11) == -32768);
    assert(other.pad == 0x11223344);

    MATRIX composition_left = {{{4096,0,0},{0,4096,0},{0,0,4096}}, {17,18,19}};
    MATRIX composition_right = {{{1024,2048,3072},{-4096,512,256},{4,8,-16}}, {65557,-65514,23}};
    MATRIX composition, left_alias = composition_left, right_alias = composition_right;
    xport_gte_write_control(5, 123456);
    assert(CompMatrix(&composition_left, &composition_right, &composition) == &composition);
    assert(memcmp(composition.m, composition_right.m, 18) == 0);
    assert(*(const uint16 *)((uint8 *)&composition + 18) == 0xFFFF);
    assert(composition.t[0] == 38 && composition.t[1] == 40 && composition.t[2] == 42);
    assert((sint32)xport_gte_read_data(25) == 21);
    assert((sint32)xport_gte_read_data(26) == 22);
    assert((sint32)xport_gte_read_data(27) == 23);
    assert(xport_gte_read_control(5) == 123456);
    assert(CompMatrix(&composition_left, &right_alias, &right_alias) == &right_alias);
    assert(memcmp(&composition, &right_alias, sizeof(composition)) == 0);
    assert(CompMatrix(&left_alias, &composition_right, &left_alias) == &left_alias);
    assert(memcmp(&composition, &left_alias, sizeof(composition)) == 0);

    MATRIX lv_identity = {{{4096,0,0},{0,4096,0},{0,0,4096}}, {0,0,0}};
    VECTOR lv_input = {12345,-23456,32768,123};
    struct { uint32 before; VECTOR value; uint32 after; } lv_output = {17,{0,0,0,99},19};
    xport_gte_write_control(0, 0);
    xport_gte_write_control(5, 123456);
    xport_gte_write_data(0, 0x12345678);
    xport_gte_write_data(25, 777);
    assert(ApplyMatrixLV(&lv_identity, &lv_input, &lv_output.value) == &lv_output.value);
    assert(lv_output.value.vx == 12345 && lv_output.value.vy == -23456 && lv_output.value.vz == 32768);
    assert(lv_output.value.pad == 0 && lv_output.before == 17 && lv_output.after == 19);
    assert(xport_gte_read_control(0) == 4096 && xport_gte_read_control(5) == 123456);
    assert(xport_gte_read_data(25) == 12345 && (sint32)xport_gte_read_data(26) == -23456);
    assert(xport_gte_read_data(27) == 0 && xport_gte_read_data(0) == 0x12345678);
    lv_input.vx = 1073741824;
    lv_input.vy = (sint32)0x80000000;
    lv_input.vz = -1073741824;
    ApplyMatrixLV(&lv_identity, &lv_input, &lv_output.value);
    assert(lv_output.value.vx == -1073741824 && lv_output.value.vy == 0 && lv_output.value.vz == -1073741824);
    VECTOR lv_alias = lv_input;
    assert(ApplyMatrixLV(&lv_identity, &lv_alias, &lv_alias) == &lv_alias);
    assert(memcmp(&lv_alias, &lv_output.value, sizeof(lv_alias)) == 0);
    MATRIX lv_matrix_alias = lv_identity;
    ApplyMatrixLV(&lv_matrix_alias, &lv_input, (VECTOR *)&lv_matrix_alias);
    assert(memcmp(&lv_matrix_alias, &lv_output.value, sizeof(VECTOR)) == 0);
    lv_identity.m[0][0] = 32767;
    lv_input.vx = 32767;
    lv_input.vy = lv_input.vz = 0;
    ApplyMatrixLV(&lv_identity, &lv_input, &lv_output.value);
    assert(lv_output.value.vx == 262128 && xport_gte_read_data(25) == 262128);
    assert(xport_gte_read_data(9) == 32767 && (xport_gte_read_flag() & 0x81000000) == 0x81000000);
    assert(ApplyMatrixLV(NULL, &lv_input, &lv_output.value) == &lv_output.value);
    assert(ApplyMatrixLV(&lv_identity, NULL, &lv_output.value) == &lv_output.value);
    assert(ApplyMatrixLV(&lv_identity, &lv_input, NULL) == NULL);

    MATRIX transpose_matrix = {{{4096,8192,-4096},{0,4096,2048},{-4096,0,4096}}, {7,8,9}};
    VECTOR transpose_input = {1,2,3,111}, transpose_output;
    xport_gte_write_control(5, 987654);
    xport_gte_write_data(0, 0x55555555);
    assert(ApplyTransposeMatrixLV(&transpose_matrix, &transpose_input, &transpose_output) == &transpose_output);
    assert(transpose_output.vx == -2 && transpose_output.vy == 4 && transpose_output.vz == 3);
    assert(transpose_output.pad == 0 && transpose_input.pad == 111);
    assert(xport_gte_read_control(0) == 0x00001000);
    assert(xport_gte_read_control(1) == 0x2000F000);
    assert(xport_gte_read_control(2) == 0x00001000);
    assert(xport_gte_read_control(3) == 0x0800F000);
    assert(xport_gte_read_control(4) == 4096 && xport_gte_read_control(5) == 987654);
    assert(xport_gte_read_data(0) == 0x00020001 && xport_gte_read_data(1) == 3);
    VECTOR transpose_alias = transpose_input;
    ApplyTransposeMatrixLV(&transpose_matrix, &transpose_alias, &transpose_alias);
    assert(memcmp(&transpose_alias, &transpose_output, sizeof(transpose_alias)) == 0);
    MATRIX transpose_matrix_alias = transpose_matrix;
    ApplyTransposeMatrixLV(&transpose_matrix_alias, &transpose_input, (VECTOR *)&transpose_matrix_alias);
    assert(memcmp(&transpose_matrix_alias, &transpose_output, sizeof(VECTOR)) == 0);
    MATRIX transpose_identity = {{{4096,0,0},{0,4096,0},{0,0,4096}}, {0,0,0}};
    transpose_input.vx = -32769;
    transpose_input.vy = 32768;
    transpose_input.vz = 65535;
    ApplyTransposeMatrixLV(&transpose_identity, &transpose_input, &transpose_output);
    assert(transpose_output.vx == -32769 && transpose_output.vy == 32768 && transpose_output.vz == 65535);
    assert(xport_gte_read_data(0) == 0x0000FFFF && xport_gte_read_data(1) == 32767);
    assert((sint32)xport_gte_read_data(9) == -1 && xport_gte_read_data(10) == 0);
    assert(xport_gte_read_data(11) == 32767);
    transpose_input.vx = 1073741824;
    transpose_input.vy = (sint32)0x80000000;
    transpose_input.vz = -1073741824;
    ApplyTransposeMatrixLV(&transpose_identity, &transpose_input, &transpose_output);
    assert(transpose_output.vx == -1073741824 && transpose_output.vy == 0 && transpose_output.vz == -1073741824);
    assert(xport_gte_read_data(0) == 0 && xport_gte_read_data(1) == 0);
    PsxGteSnapshot transpose_before_null = gte;
    assert(ApplyTransposeMatrixLV(NULL, &transpose_input, &transpose_output) == &transpose_output);
    assert(ApplyTransposeMatrixLV(&transpose_identity, NULL, &transpose_output) == &transpose_output);
    assert(ApplyTransposeMatrixLV(&transpose_identity, &transpose_input, NULL) == NULL);
    assert(memcmp(&gte, &transpose_before_null, sizeof(gte)) == 0);

    sint16 profile[512] = {0};
    profile[0] = 4046;
    profile[191] = 5992;
    profile[256] = 7276;
    profile[320] = 4096;
    VECTOR normalized = {32767,32767,32767,0x12345678};
    SVECTOR short_normalized = {0,0,0,12345};
    xport_gte_write_data(8, 123);
    xport_gte_bind_normalization_profile(profile, -320, 512, 1);
    assert(xport_gte_read_data(8) == 123);
    assert((uint32)VectorNormalS(&normalized, &short_normalized) == 0xBFFD0003);
    assert(short_normalized.vx == 5991 && short_normalized.vy == 5991 && short_normalized.vz == 5991);
    assert(short_normalized.pad == 12345);
    assert(xport_gte_read_data(8) == 5992);
    assert(xport_gte_read_data(25) == 32767 * 5992);
    assert(xport_gte_read_data(9) == 32767);
    assert(xport_gte_read_data(30) == 0xBFFD0003);
    assert(xport_gte_read_data(31) == 1);
    assert((uint32)VectorNormal(&normalized, &normalized) == 0xBFFD0003);
    assert(normalized.vx == 5991 && normalized.vy == 5991 && normalized.vz == 5991);
    assert(normalized.pad == 0x12345678);
    short_normalized.vx = short_normalized.vy = short_normalized.vz = -32768;
    assert(VectorNormalSS(&short_normalized, &short_normalized) == 0xC0000000);
    assert(short_normalized.vx == -8092 && short_normalized.vy == -8092 && short_normalized.vz == -8092);
    assert(short_normalized.pad == 12345);
    InitGeom();
    normalized.vx = normalized.vy = normalized.vz = 0;
    assert(VectorNormalS(&normalized, &short_normalized) == 0);
    assert(short_normalized.vx == 0 && short_normalized.vy == 0 && short_normalized.vz == 0);
    assert(xport_gte_read_data(8) == 7276);
    xport_gte_bind_normalization_profile(profile, -320, 512, 0);
    normalized.vx = 4096;
    assert(VectorNormalS(&normalized, &short_normalized) == 16777216);
    assert(short_normalized.vx == 4096 && short_normalized.vy == 0 && short_normalized.vz == 0);
    xport_gte_bind_normalization_profile(NULL, 0, 0, 0);
    normalized.vx = 0;
    assert(VectorNormalS(&normalized, &short_normalized) == 0);
    assert(xport_gte_read_data(8) == 0);
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix='xport-gte-scale-') as directory:
            folder = Path(directory)
            (folder / 'test.c').write_text(fixture)
            (folder / 'config.h').write_text(
                '#define WND_TITLE "GTE test"\n#define WND_WIDTH 320\n'
                '#define WND_HEIGHT 240\n#define FIELD_RATE 60\n')
            (folder / 'build.bat').write_text(
                f'@echo off\ncall "{VCVARS}" >nul\n'
                f'cl /nologo /Od /Gy /Gw /I. /FIconfig.h /D_CRT_SECURE_NO_WARNINGS '
                f'/I"{ROOT / "src"}" test.c '
                '/Fe:test.exe /link /OPT:REF /INCREMENTAL:NO\n'
                'if errorlevel 1 exit /b 1\ntest.exe\n')
            result = subprocess.run(['cmd', '/d', '/c', 'build.bat'], cwd=folder,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
