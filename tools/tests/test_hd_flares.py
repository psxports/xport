"""Compile and execute the actual shared flare owner on native GL and WASM/WebGL2."""
import argparse
import hashlib
import http.server
import json
from pathlib import Path
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
from tests.test_pad_ports import VCVARS
from windows_desktop import run_hidden_desktop


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--web', action='store_true')
    parser.add_argument('--architecture', choices=('x86', 'x64'), default='x86')
    args = parser.parse_args()
    out = ROOT / '_build' / ('hd-flares-web' if args.web else 'hd-flares-' + args.architecture)
    out.mkdir(parents=True, exist_ok=True)
    fixture = ROOT / 'tools/tests/native/hd_flares.c'
    if args.web:
        sdk = ROOT / 'tools/emsdk'
        command = (f'"{(sdk / "python/3.13.3_64bit/python.exe").as_posix()}" '
                   f'"{(sdk / "upstream/emscripten/emcc.py").as_posix()}" --em-config "{(sdk / ".emscripten").as_posix()}" '
                   f'"{fixture.as_posix()}" -I"{(ROOT / "src").as_posix()}" -DAP_WEB=1 -O1 -sASSERTIONS=1 '
                   '-sMIN_WEBGL_VERSION=2 -sMAX_WEBGL_VERSION=2 -sALLOW_MEMORY_GROWTH=1 -o fixture.js')
    else:
        setup = Path(VCVARS).with_name('vcvarsall.bat')
        command = (f'call "{setup}" {args.architecture} >nul && cl /nologo /TC /std:c11 /Od /W3 /WX /wd4100 /wd4244 '
                   f'/D_CRT_SECURE_NO_WARNINGS /I"{ROOT / "src"}" "{fixture}" /Fe:fixture.exe '
                   '/link opengl32.lib user32.lib gdi32.lib')
    (out / 'build.cmd').write_text('@echo off\n' + command + '\nexit /b %errorlevel%\n')
    build = subprocess.run(['cmd', '/d', '/c', 'build.cmd'], cwd=out, capture_output=True, text=True, errors='replace', creationflags=subprocess.CREATE_NO_WINDOW)
    (out / 'build.log').write_text(build.stdout + build.stderr)
    if build.returncode:
        raise RuntimeError(build.stdout + build.stderr)
    if args.web:
        (out / 'index.html').write_text('''<canvas id="canvas" style="width:32px;height:32px"></canvas><script>
var Module={onAbort:function(e){window.result={result:'FAIL',failure:String(e)}}};</script><script src="fixture.js"></script>''')
        handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(out), **k)
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        node = r"""const {chromium}=require(process.argv[1]);(async()=>{const b=await chromium.launch({executablePath:'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});try{const p=await b.newPage();p.on('console',m=>console.error(m.text()));p.on('pageerror',e=>console.error(e));await p.goto(process.argv[2]);await p.waitForFunction(()=>window.result);const r=await p.evaluate(()=>window.result);console.log(JSON.stringify(r));if(r.result!=='PASS')process.exitCode=1;}finally{await b.close();}})().catch(e=>{console.error(e);process.exitCode=1;});"""
        argv = [str(ROOT / 'tools/emsdk/node/24.19.0_64bit/node.exe'), '-e', node,
                'C:/Users/xprog/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright', f'http://127.0.0.1:{server.server_port}/?mute=1']
        try:
            run = run_hidden_desktop(argv, cwd=out, capture_output=True, text=True, timeout=60)
        finally:
            server.shutdown()
    else:
        run = run_hidden_desktop([str(out / 'fixture.exe')], cwd=out, capture_output=True, text=True, timeout=60)
    (out / 'run.log').write_text(run.stdout + run.stderr)
    receipt = {'result': 'PASS' if run.returncode == 0 else 'FAIL', 'target': 'WebGL2' if args.web else args.architecture,
               'desktop': run.desktop, 'source_sha256': {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in
                    (fixture, Path(__file__), ROOT / 'src/hd_flares.h', ROOT / 'src/vid_ogl.c', ROOT / 'src/vid.h')}}
    (out / 'verification.json').write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps({'result': receipt['result'], 'receipt': str(out / 'verification.json')}))
    if run.returncode:
        raise RuntimeError(run.stdout + run.stderr)


if __name__ == '__main__':
    main()
