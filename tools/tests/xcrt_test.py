"""Compile and run full XCRT in an isolated, unoptimized no-CRT fixture."""
import argparse
import json
import re
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--architecture', choices=['x86', 'x64'], default='x64')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    vcvars = Path('C:/Program Files/Microsoft Visual Studio/2022/Community/VC/Auxiliary/Build') / ('vcvars64.bat' if args.architecture == 'x64' else 'vcvars32.bat')
    runtime = root / 'src/platform/win'
    lines = ['@echo off', f'call "{vcvars}" >nul']
    assembler = 'ml64' if args.architecture == 'x64' else 'ml'
    asm = 'xcrt_'+args.architecture
    lines += [f'{assembler} /nologo /c /Zi /Fo{asm}.obj "{runtime / (asm+".asm")}"', 'if errorlevel 1 exit /b %errorlevel%']
    if args.architecture == 'x64':
        lines += [f'ml64 /nologo /c /Zi /Foxcrt_x64_test.obj "{root / "tools/tests/native/xcrt_x64_test.asm"}"', 'if errorlevel 1 exit /b %errorlevel%']
    lines += [f'cl {"/Gs2147483647" if args.architecture == "x86" else ""} /nologo /Od /Zi /GS- /Zl /W3 /WX /DNDEBUG /D_NO_CRT_STDIO_INLINE /D_CRT_SECURE_NO_WARNINGS /c "{runtime / "xcrt.c"}" "{root / "tools/tests/native/xcrt_test.c"}"', 'if errorlevel 1 exit /b %errorlevel%',
              f'cl /nologo /Od /Zi /GS- /Zl /W3 /WX /DNDEBUG /D_NO_CRT_STDIO_INLINE /D_CRT_SECURE_NO_WARNINGS /c "{root / "tools/tests/native/xcrt_cpp_test.cpp"}"', 'if errorlevel 1 exit /b %errorlevel%',
              'link /nologo /nodefaultlib /debug /subsystem:windows /entry:WinMainCRTStartup /out:xcrt_test.exe xcrt.obj xcrt_test.obj xcrt_cpp_test.obj ' + (asm+'.obj ') + ('xcrt_x64_test.obj ' if args.architecture == 'x64' else '') + 'kernel32.lib user32.lib shlwapi.lib',
              'if errorlevel 1 exit /b %errorlevel%', 'dumpbin /imports xcrt_test.exe > imports.txt', 'dumpbin /symbols xcrt.obj > symbols.txt', 'xcrt_test.exe', 'exit /b %errorlevel%']
    (out / 'test.bat').write_text('\n'.join(lines)+'\n')
    result = subprocess.run(['cmd', '/d', '/c', 'test.bat'], cwd=out, capture_output=True, text=True, timeout=90)
    (out/'test.log').write_text(result.stdout+result.stderr)
    imports = (out/'imports.txt').read_text() if (out/'imports.txt').exists() else ''
    no_crt = bool(imports) and all(name not in imports.lower() for name in ['ucrtbase.dll', 'vcruntime', 'msvcrt.dll', 'api-ms-win-crt'])
    symbols = (out/'symbols.txt').read_text() if (out/'symbols.txt').exists() else ''
    forbidden = ['printf', 'fprintf', 'vfprintf', 'fputs', 'fflush', '__acrt_iob_func']
    no_diagnostics = bool(symbols) and not any(re.search(r'\| _?'+name+r'$', symbols, re.M) for name in forbidden)
    lifecycle = (out/'xcrt-exit-order.txt').read_bytes() if (out/'xcrt-exit-order.txt').exists() else None
    report = dict(result='PASS' if result.returncode == 0 and no_crt and no_diagnostics and lifecycle == b'BCAD' else 'FAIL', cpp_exit_order=lifecycle.decode('ascii',errors='replace') if lifecycle else None, architecture=args.architecture, exit_code=result.returncode, no_crt_imports=no_crt, no_diagnostic_symbols=no_diagnostics, scope='Full XCRT startup, actual C++ global constructor/destructor, LIFO and callback registration during exit, heap, strings, files, integer division, non-unwinding jumps and architecture-specific math against dynamically loaded UCRT; /Od /Zi fixture, no game Release build')
    (out/'report.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(report))
    if report['result'] != 'PASS':
        print(result.stdout+result.stderr)
        raise SystemExit(1)

if __name__ == '__main__':
    main()
