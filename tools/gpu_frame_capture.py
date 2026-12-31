"""Capture the existing software GPU presentation boundary of an owned process with matching private symbols"""

from pathlib import Path
import os
import re

from windows_desktop import run_hidden_desktop


def capture_owned_gpu(pid, executable, directory, destination, extra_commands='', presentation_symbol='xport_present'):
    from PIL import Image

    executable = Path(executable).resolve()
    destination = Path(destination).resolve()
    module = executable.stem
    if not re.fullmatch(r'[A-Za-z0-9_]+', module) or '"' in str(destination):
        raise ValueError('Unsupported debugger module or output path')
    if presentation_symbol not in ('xport_present', 'vid_blit'):
        raise ValueError('Unsupported software presentation boundary')
    import struct
    data = executable.read_bytes()
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    if data[:2] != b'MZ' or data[pe:pe + 4] != b'PE\0\0':
        raise ValueError('Expected native PE executable')
    machine = struct.unpack_from('<H', data, pe + 4)[0]
    architecture = {0x14c: 'x86', 0x8664: 'x64'}.get(machine)
    if architecture is None:
        raise ValueError('Unsupported native PE architecture')
    debugger = Path(os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)')) / ('Windows Kits/10/Debuggers/' + architecture + '/cdb.exe')
    if not debugger.is_file():
        raise FileNotFoundError(debugger)
    pixels = destination.with_suffix('.bgrx')
    command = ('x ' + module + '!display_width;bu ' + module + '!' + presentation_symbol + ';g;'
               '.printf "GPU_CAPTURE %d %d %d\\n",poi(' + module + '!display_width),poi(' + module + '!display_height),poi(' + module + '!frame_raster);'
               '.writemem "' + pixels.as_posix() + '" ' + module + '!present_pixels L140000;k;' + extra_commands + ';bc *;qd')
    result = run_hidden_desktop([str(debugger), '-p', str(int(pid)), '-logo', str(destination.with_suffix('.cdb.log')), '-c', command],
                               cwd=Path(directory).resolve(), capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=55)
    log = result.stdout + '\n' + result.stderr + '\nDebugger exit: ' + str(result.returncode) + '\n'
    destination.with_suffix('.cdb.log').write_text(log, encoding='utf-8')
    match = re.search(r'^GPU_CAPTURE (\d+) (\d+) (\d+)\s*$', log, re.MULTILINE)
    if result.returncode or not match or not pixels.is_file():
        raise RuntimeError('GPU presentation capture failed; inspect ' + str(destination.with_suffix('.cdb.log')))
    width, height, raster = map(int, match.groups())
    if not 0 < width <= 640 or not 0 < height <= 512 or raster != 1:
        raise RuntimeError('No valid software GPU presentation')
    data = pixels.read_bytes()
    if len(data) != 640 * 512 * 4:
        raise RuntimeError('Incomplete GPU presentation buffer')
    Image.frombytes('RGB', (width, height), data[:width * height * 4], 'raw', 'BGRX').save(destination)
    pixels.unlink()
    return dict(width=width, height=height, method='Software GPU pixels at ' + presentation_symbol + '; CDB detached',
                display_window_capture=False)
