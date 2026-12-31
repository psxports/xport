"""Configure and deploy the xport room directory using the existing Wrangler setup."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / 'src/platform/cloudflare'


def configure(service, add_games, stun):
    config = service / 'wrangler.jsonc'
    worker = service / 'directory.mjs'
    source = config.read_text(encoding='utf-8')
    code = worker.read_text(encoding='utf-8')
    games = json.loads(source)['vars']['GAMES'].split(',')
    if not all(re.fullmatch('[a-z0-9_-]{1,32}', name) for name in games + add_games):
        raise ValueError('Invalid game ID')
    updated = list(dict.fromkeys(games + add_games))
    match = re.search(r"^const STUN = \[\{urls: \['([^']+)'\]\}\];$", code, re.M)
    if not match:
        raise ValueError('Expected one STUN URL in directory.mjs')
    url = stun if stun is not None else match[1]
    host = re.fullmatch(r'stun:([a-zA-Z0-9.-]+):([0-9]{1,5})', url)
    if not host or len(host[1]) > 253 or not 1 <= int(host[2]) <= 65535 or not all(
            re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label)
            for label in host[1].split('.')):
        raise ValueError('Expected stun:hostname:port without credentials')
    if updated != games:
        result = source.replace(json.dumps(','.join(games)), json.dumps(','.join(updated)))
        expected = json.loads(source)
        expected['vars']['GAMES'] = ','.join(updated)
        if json.loads(result) != expected:
            raise ValueError('Unexpected GAMES configuration')
        config.write_bytes(result.encode('utf-8').replace(b'\n', b'\r\n' if b'\r\n' in config.read_bytes() else b'\n'))
    if url != match[1]:
        result = code[:match.start(1)] + url + code[match.end(1):]
        worker.write_bytes(result.encode('utf-8').replace(b'\n', b'\r\n' if b'\r\n' in worker.read_bytes() else b'\n'))
    return {'worker': json.loads(source)['name'], 'games': updated, 'stun': url,
            'turn_secret_name': 'TURNIX_API_TOKEN', 'deployed': False}


def settings(script):
    source = script.read_text(encoding='utf-8-sig')
    version = re.search(r'wrangler@(\d+\.\d+\.\d+)', source)
    proxy = re.search(r'^set "https_proxy=([^"\r\n]+)"', source, re.I | re.M)
    if not version:
        raise ValueError('deploy script does not pin Wrangler')
    environment = dict(os.environ)
    if proxy:
        environment['https_proxy'] = proxy[1]
        environment['HTTPS_PROXY'] = proxy[1]
    runtime = Path(os.environ['USERPROFILE']) / '.cache/codex-runtimes/codex-primary-runtime/dependencies'
    npx = shutil.which('npx.cmd')
    if npx:
        runner = [npx, '--yes', 'wrangler@' + version[1]]
    else:
        pnpm = runtime / 'bin/fallback/pnpm.cmd'
        node = runtime / 'node/bin'
        if not pnpm.is_file() or not (node / 'node.exe').is_file():
            raise FileNotFoundError('existing deploy runtime is unavailable')
        environment['PATH'] = str(node) + os.pathsep + environment.get('PATH', '')
        runner = [str(pnpm), 'dlx', '--allow-build=esbuild', '--allow-build=workerd', 'wrangler@' + version[1]]
    return runner, environment


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deploy-script', type=Path, help='Path to the existing Pages deploy.bat')
    parser.add_argument('--account', help='existing Cloudflare account ID; never an API token')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--configure', action='store_true', help='Show or edit local configuration without deployment')
    mode.add_argument('--turnix-secret', action='store_true', help='Set the live Worker secret via Wrangler interactive prompt')
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--local', action='store_true', help='Run the service locally instead of deploying')
    parser.add_argument('--add-game', action='append', default=[], help='Allow a game ID with --configure')
    parser.add_argument('--stun', help='Set stun:hostname:port with --configure')
    parser.add_argument('--port', type=int)
    arguments = parser.parse_args()
    if arguments.port is not None and (not arguments.local or not 1 <= arguments.port <= 65535):
        parser.error('--port requires --local and a port in 1..65535')
    if arguments.configure:
        try:
            print(json.dumps(configure(SERVICE, arguments.add_game, arguments.stun)))
        except (ValueError, KeyError) as error:
            parser.error(str(error))
        return 0
    if arguments.add_game or arguments.stun is not None:
        parser.error('--add-game and --stun require --configure')
    if not arguments.deploy_script:
        parser.error('--deploy-script is required for Wrangler operations')
    runner, environment = settings(arguments.deploy_script.resolve(strict=True))
    if arguments.account:
        if not re.fullmatch('[a-f0-9]{32}', arguments.account):
            parser.error('invalid account ID')
        environment['CLOUDFLARE_ACCOUNT_ID'] = arguments.account
    if arguments.turnix_secret:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            parser.error('Run --turnix-secret directly in an interactive terminal')
        return subprocess.run(['cmd.exe', '/d', '/c', *runner, 'secret', 'put', 'TURNIX_API_TOKEN'],
                              cwd=SERVICE, env=environment).returncode
    output = ROOT / '_build/net-service'
    output.mkdir(parents=True, exist_ok=True)
    if arguments.local:
        command = ['dev', '--local', '--ip', '127.0.0.1', '--port', str(arguments.port or 8791), '--persist-to', str(output / 'local')]
    else:
        command = ['deploy']
        if arguments.dry_run:
            command += ['--dry-run']
    # use the user's existing deploy runner and OAuth; never copy credentials
    result = subprocess.run(['cmd.exe', '/d', '/c', *runner, *command], cwd=ROOT / 'src/platform/cloudflare',
                            env=environment, capture_output=True, encoding='utf-8', errors='replace',
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    log = result.stdout + result.stderr
    (output / ('local.log' if arguments.local else 'deploy.log')).write_text(log, encoding='utf-8')
    print(log, end='')
    if result.returncode == 0 and not arguments.local:
        (output / ('dry-run.json' if arguments.dry_run else 'deploy.json')).write_text(json.dumps({
            'success': True, 'source': 'src/platform/cloudflare/wrangler.jsonc', 'turn_enabled': None,
            'deploy_script': str(arguments.deploy_script.resolve()), 'dry_run': arguments.dry_run
        }, indent=2) + '\n', encoding='utf-8')
    return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
