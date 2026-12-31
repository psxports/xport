"""Prepare a local-only RenderDoc launch view without bundled Android tools.

RenderDoc 1.31 constructs MainWindow and starts AndroidController before --python.
It has no startup switch for suppressing that probe. Build a private working
runtime from installed host files, excluding Android, and remove external adb
discovery paths only in the worker environment. Never alter the installation or
user settings. This is the executed runtime, not a backup of the installation.

API: prepare_local_renderdoc(installation, cache, directory, environment) returns
(executable, worker_environment, manifest). Keep the executed versioned cache
until its workers finish. Hash mismatches, explicit configured Android SDK paths,
or adb in mandatory executable-search directories fail before launch. There is
no fallback to ordinary qrenderdoc. Only the child environment is filtered.
Python bytecode caches are generated data, excluded from the copied payload and
payload hashes. Source timestamps are preserved; the child environment requests
no bytecode writes, although embedded Python may still generate its own caches.

Focused checks from tools: python -B -m unittest tests.test_renderdoc_host -v
A real owned-process trace and capture/replay are separate verification gates.

Reviewed upstream: v1.31 qrenderdoc/Windows/MainWindow.cpp remote probe constructor,
renderdoc/android/android_tools.cpp getToolPath/initAdb.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET


def local_environment(environment, directory):
    result = dict(environment)
    result['PYTHONDONTWRITEBYTECODE'] = '1'
    for key in list(result):
        if key.upper() in ('ANDROID_HOME', 'ANDROID_SDK_ROOT', 'ANDROID_SDK', 'ANDROID_SDK_HOME'):
            del result[key]
    for folder in (Path(directory), Path(result.get('SYSTEMROOT', 'C:/Windows')),
                   Path(result.get('SYSTEMROOT', 'C:/Windows')) / 'System32'):
        if (folder / 'adb.exe').is_file() or (folder / 'adb').is_file():
            raise RuntimeError('adb is reachable from a mandatory executable search directory: ' + str(folder))
    path_key = next((key for key in result if key.upper() == 'PATH'), 'PATH')
    paths = []
    for value in result.get(path_key, '').split(os.pathsep):
        if not value:
            continue
        folder = Path(value.strip('"'))
        if not (folder / 'adb.exe').is_file() and not (folder / 'adb').is_file():
            paths.append(value)
    result[path_key] = os.pathsep.join(paths)
    return result


def check_android_settings(roaming):
    """Reject explicit SDK discovery rather than modifying the user's configuration"""
    roaming = Path(roaming)
    ui = roaming / 'qrenderdoc/UI.config'
    if ui.is_file() and json.loads(ui.read_text(encoding='utf-8-sig')).get('Android_SDKPath'):
        raise RuntimeError('Local RenderDoc worker requires an unconfigured Android SDK path')
    core = roaming / 'renderdoc/renderdoc.conf'
    if core.is_file():
        sdk = ET.parse(core).getroot().find('.//Android/SDKDirPath')
        if sdk is not None and (sdk.text or '').strip():
            raise RuntimeError('Local RenderDoc worker requires an unconfigured Android SDK path')


def prepare_local_renderdoc(installation, cache, directory, environment):
    installation, cache = Path(installation).resolve(), Path(cache).resolve()
    if cache == installation or cache.is_relative_to(installation):
        raise ValueError('Launch cache must not modify the RenderDoc installation')
    check_android_settings(os.environ.get('APPDATA', str(Path.home() / 'AppData/Roaming')))
    files = sorted(path for path in installation.rglob('*') if path.is_file()
                   and 'android' not in [part.lower() for part in path.relative_to(installation).parts[:-1]]
                   and '__pycache__' not in path.relative_to(installation).parts[:-1]
                   and path.suffix.lower() not in ('.pyc', '.pyo')
                   and path.name.lower() not in ('adb', 'adb.exe'))
    if not all((installation / name).is_file() for name in ('qrenderdoc.exe', 'renderdoc.dll', 'python36.dll')):
        raise FileNotFoundError('Incomplete RenderDoc host installation: ' + str(installation))
    identity = [(p.relative_to(installation).as_posix(), p.stat().st_size, p.stat().st_mtime_ns,
                 p.stat().st_ino) for p in files]
    fingerprint = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    view = cache / fingerprint[:20]
    view.mkdir(parents=True, exist_ok=True)
    hashes = {}
    for source in files:
        target = view / source.relative_to(installation)
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if not target.exists():
            shutil.copy2(source, target)
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise RuntimeError('Stale or modified RenderDoc launch view: ' + str(target))
        hashes[source.relative_to(installation).as_posix()] = digest
    if any(p.name.lower() in ('adb', 'adb.exe') for p in view.rglob('*')):
        raise RuntimeError('Android tool found in local RenderDoc launch view')
    executable = view / 'qrenderdoc.exe'
    result = local_environment(environment, directory)
    manifest = {'installation': str(installation), 'executable': str(executable),
                'fingerprint': fingerprint, 'runtime_files': len(files), 'source_sha256': hashes,
                'android_tools_excluded': True, 'external_adb_paths_removed': True}
    (view / 'local-launch.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return executable, result, manifest
