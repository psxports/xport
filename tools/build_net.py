"""Build the pinned, static DataChannel-only Windows dependency with MSVC."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DEPS = ROOT / 'tools/deps/net'
SOURCES = DEPS / 'sources'
PACKAGES = {
    'libdatachannel': {
        'version': '0.25.0',
        'url': 'https://github.com/paullouisageneau/libdatachannel/releases/download/v0.25.0/libdatachannel-v0.25.0.zip',
        'sha256': '237bef682765b9cdc455b705618e2bae9468bb68673ce5c4b1c510dad978beff',
        'archive': 'libdatachannel-0.25.0.zip',
    },
    'mbedtls': {
        'version': '3.6.8',
        'url': 'https://github.com/Mbed-TLS/mbedtls/releases/download/mbedtls-3.6.8/mbedtls-3.6.8.tar.bz2',
        'sha256': 'bc54b818e87f49c0b3281dd85d24adaede0e63b4e822e3fbd49c005a38b9595b',
        'archive': 'mbedtls-3.6.8.tar.bz2',
    },
}
LIBRARIES = ('datachannel.lib', 'juice.lib', 'usrsctp.lib', 'mbedtls.lib', 'mbedx509.lib', 'mbedcrypto.lib')


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def extracted_path(destination, member, strip_root):
    parts = PurePosixPath(member).parts
    if not parts or PurePosixPath(member).is_absolute() or any(part in ('..', ':') or ':' in part for part in parts):
        raise ValueError(f'Invalid archive member: {member}')
    relative = parts[1:] if strip_root else parts
    if not relative or relative[-1].lower() == 'readme.md':
        return None
    target = destination.joinpath(*relative)
    if not target.resolve().is_relative_to(destination.resolve()):
        raise ValueError(f'Archive member outside dependency: {member}')
    return target


def prepare(name, package):
    archive = DEPS / 'archives' / package['archive']
    archive.parent.mkdir(parents=True, exist_ok=True)
    if not archive.is_file():
        pending = archive.with_suffix(archive.suffix + '.download')
        if not pending.is_file() or sha256(pending) != package['sha256']:
            with urllib.request.urlopen(package['url'], timeout=60) as response, pending.open('wb') as output:
                shutil.copyfileobj(response, output)
        if sha256(pending) != package['sha256']:
            raise ValueError(f'Unexpected downloaded identity: {name}')
        pending.replace(archive)
    if sha256(archive) != package['sha256']:
        raise ValueError(f'Unexpected dependency archive: {name}')
    destination = SOURCES / name
    receipt = destination / '.xport-source.json'
    if receipt.is_file():
        if json.loads(receipt.read_text()) != package:
            raise ValueError(f'Existing dependency source does not match pinned package: {name}')
        return
    destination.mkdir(parents=True, exist_ok=True)

    def write(member, content, strip_root):
        target = extracted_path(destination, member, strip_root)
        if target is None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.read_bytes() != content:
            raise ValueError(f'Existing source differs from the verified archive: {target}')
        target.write_bytes(content)

    if archive.suffix == '.zip':
        with zipfile.ZipFile(archive) as source:
            for member in source.infolist():
                if not member.is_dir():
                    write(member.filename, source.read(member), False)
    else:
        with tarfile.open(archive, 'r:bz2') as source:
            for member in source:
                if member.isfile():
                    with source.extractfile(member) as content:
                        write(member.name, content.read(), True)
                elif not member.isdir():
                    raise ValueError(f'Non-file dependency member: {member.name}')
    receipt.write_text(json.dumps(package, indent=2) + '\n')


def cmake_path(explicit):
    if explicit:
        return str(explicit)
    candidates = [Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'CMake/bin/cmake.exe']
    vswhere = Path(os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)')) / 'Microsoft Visual Studio/Installer/vswhere.exe'
    if vswhere.is_file():
        output = subprocess.check_output([str(vswhere), '-latest', '-products', '*', '-find', '**/cmake.exe'], text=True)
        candidates.extend(Path(line) for line in output.splitlines())
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError('Native Windows CMake not found; MSYS CMake is not an MSVC generator')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--architecture', choices=('x86', 'x64'), default='x86')
    parser.add_argument('--configuration', choices=('Debug', 'Release'), default='Debug')
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--cmake', type=Path)
    args = parser.parse_args()
    for name, package in PACKAGES.items():
        prepare(name, package)
    if args.prepare_only:
        print(json.dumps({'sources': str(SOURCES), 'packages': PACKAGES}))
        return
    build = ROOT / '_build/net' / args.architecture
    build.mkdir(parents=True, exist_ok=True)
    cmake = cmake_path(args.cmake)
    commands = [
        [cmake, '-S', str(ROOT / 'src/libs/net'), '-B', str(build), '-G', 'Visual Studio 17 2022',
         '-A', 'Win32' if args.architecture == 'x86' else 'x64', '-DXPORT_NET_SOURCES=' + SOURCES.as_posix()],
        [cmake, '--build', str(build), '--config', args.configuration, '--target', 'xport_net_build', '--parallel', '4'],
    ]
    log = build / f'{args.configuration}.log'
    with log.open('wb') as stream:
        for command in commands:
            completed = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if completed.returncode:
                raise RuntimeError(f'Networking dependency build failed; see {log}')
    destination = DEPS / args.architecture / args.configuration
    destination.mkdir(parents=True, exist_ok=True)
    installed = []
    for library in LIBRARIES:
        matches = [path for path in build.rglob(library) if path.parent.name == args.configuration]
        if len(matches) != 1:
            raise ValueError(f'Expected exactly one {args.configuration} {library}: {matches}')
        target = destination / library
        shutil.copyfile(matches[0], target)
        installed.append({'file': library, 'sha256': sha256(target), 'bytes': target.stat().st_size})
    include = DEPS / 'include/rtc'
    include.mkdir(parents=True, exist_ok=True)
    for name in ('rtc.h', 'version.h'):
        shutil.copyfile(SOURCES / 'libdatachannel/include/rtc' / name, include / name)
    receipt = {'architecture': args.architecture, 'configuration': args.configuration, 'packages': PACKAGES,
               'features': {'static': True, 'media': False, 'websocket': False, 'ice': 'libjuice', 'tls': 'mbedtls'},
               'libraries': installed, 'log': str(log)}
    (destination / 'build.json').write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps(receipt))


if __name__ == '__main__':
    main()
