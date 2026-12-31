"""Build a Debug fixture from the exact shared float math function bodies."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--architecture', choices=('x86', 'x64'), default='x86')
    parser.add_argument('--vcvars', type=Path)
    args = parser.parse_args()
    if args.vcvars is None:
        setup = 'vcvars64.bat' if args.architecture == 'x64' else 'vcvars32.bat'
        args.vcvars = Path('C:/Program Files/Microsoft Visual Studio/2022/Community/VC/Auxiliary/Build') / setup
    root = Path(__file__).resolve().parents[2]
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    source = (root / 'src/psx.c').read_text(encoding='utf-8-sig')
    closure = source[source.index('MATRIXF *IdentityMatrixf('):source.index('static void matrix_identity(')]
    assert 'gte.' not in closure and 'xport_gte_' not in closure
    fixture = '#include "psx.h"\n#include <string.h>\n#include <math.h>\n' + closure
    (output / 'gte-float-runtime-test.c').write_text(fixture)
    options = f'/nologo /Od /MDd /D_DEBUG /DWND_TITLE=\\"FloatMath\\" /DWND_WIDTH=960 /DWND_HEIGHT=720 /DFIELD_RATE=50 /DGAPI_OGL /I "{root / "src"}"'
    batch = output / 'gte-float-test.bat'
    batch.write_text(f'@echo off\ncall "{args.vcvars}" >nul\n'
                     f'cl {options} /c /Fo:gte-float-runtime-test.obj gte-float-runtime-test.c\n'
                     'if errorlevel 1 exit /b %errorlevel%\n'
                     f'cl {options} /Fe:gte-float-test.exe /Fo:gte-float-test.obj "{root / "tools/tests/gte_float_test.c"}" gte-float-runtime-test.obj\n'
                     'if errorlevel 1 exit /b %errorlevel%\ngte-float-test.exe\nexit /b %errorlevel%\n')
    with (output / 'gte-float-test.log').open('w') as log:
        result = subprocess.run(['cmd', '/c', str(batch)], cwd=output, stdout=log, stderr=subprocess.STDOUT)
    report = {'result': 'PASS' if result.returncode == 0 else 'FAIL',
              'configuration': 'Debug: /Od /MDd /D_DEBUG; assertions enabled',
              'scope': 'Exact float function closure from current psx.c; no game runtime, render frame or full COP2 bank test',
              'checks': ['PsyQ axis order', 'matrix composition', 'in-place aliasing', 'fractional vectors', 'cross product', 'normalization', 'scaling', 'near/far clip planes', 'quaternion poses'],
              'integer_gte_isolation': 'Inspected closure uses passed matrices and vectors; source check rejects direct GTE bank access',
              'source_sha256': hashlib.sha256((root / 'src/psx.c').read_bytes()).hexdigest()}
    (output / 'gte-float-test.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report))
    raise SystemExit(result.returncode)


if __name__ == '__main__':
    main()
