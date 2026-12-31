"""Export and independently verify supplemental Ghidra startup evidence"""
import argparse
import collections
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import startup


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(root, run, profile, inventory):
    load = profile['loads'][0]
    original = (root/load['path']).read_bytes()
    payload = original[load.get('offset', 0):]
    expected_hash = digest(original)
    seed = startup.read_json(run/'seed-report.json')
    receipt = seed['load_verification']
    if receipt != {'verified': True, 'base': load['base'], 'file_offset': load.get('offset', 0),
                   'bytes': len(payload), 'payload_sha256': digest(payload)}:
        raise ValueError('Supplemental imported payload verification failed')
    report = startup.read_json(run/'exports/export-report.json')
    if (report['image'] != profile['image'] or report['original_image_sha256'] != expected_hash or
            int(report['gp'], 16) != profile['gp']):
        raise ValueError('Supplemental image/GP mismatch')
    requested = {row['address']: row for row in inventory}
    rows = report['functions']
    if len(rows) != len(requested) or {row['address'] for row in rows} != set(requested):
        raise ValueError('Supplemental inventory mismatch')
    differences = []
    counts = collections.Counter()
    failures = []
    for row in rows:
        original_row = requested[row['address']]
        if int(row['actual_gp'], 16) != profile['gp']:
            raise ValueError('Supplemental function GP mismatch: '+row['address'])
        if (row['original_chunks'] != original_row['chunks'] or
                row['original_function_sha256'] != original_row['sha256']):
            raise ValueError('Supplemental original body identity mismatch')
        chunks = row.get('chunks', [])
        if chunks:
            body = bytearray()
            for start, end in chunks:
                if not load['base'] <= start < end <= load['base']+len(payload):
                    raise ValueError('Supplemental body escapes original load')
                body.extend(payload[start-load['base']:end-load['base']])
            if digest(body) != row['ghidra_body_sha256']:
                raise ValueError('Supplemental original byte hash mismatch')
            if profile.get('gp_evidence', {}).get('source') == 'inherited_archive_loader':
                from overlay_gp_static import _destination
                for start, end in chunks:
                    for address in range(start, end, 4):
                        word = int.from_bytes(payload[address-load['base']:address-load['base']+4], 'little')
                        if _destination(word) == 28:
                            raise ValueError('Supplemental archive-overlay body writes GP: '+row['address'])
            if chunks == original_row['chunks']:
                counts['identical'] += 1
            else:
                counts['different'] += 1
                before = sum(end-start for start, end in original_row['chunks'])
                after = len(body)
                relation = 'larger' if after > before else 'smaller' if after < before else 'same_size'
                counts[relation] += 1
                differences.append({'address': row['address'], 'ida_chunks': original_row['chunks'],
                                    'ghidra_chunks': chunks, 'relation': relation})
        elif not row.get('error'):
            raise ValueError('Missing body without explicit failure')
        for key in ('listing', 'pseudocode'):
            if key in row:
                path = (run/'exports'/row[key]).resolve()
                if not path.is_relative_to((run/'exports').resolve()) or digest(path.read_bytes()) != row[key+'_sha256']:
                    raise ValueError('Supplemental artifact hash mismatch')
        if not row['decompile_completed']:
            if not row.get('error'):
                raise ValueError('Missing decompiler error')
            failures.append({'address': row['address'], 'error': row['error']})
    return {'image': profile['image'], 'original_image_sha256': expected_hash,
            'gp': hex(profile['gp']), 'requested': len(rows), 'counts': dict(counts),
            'differences': differences, 'failures': failures,
            'seed_failures': seed['failures'], 'semantic_completeness': 'unreviewed'}


def accepted_input_paths(root, config, config_root=None, accepted_root=None):
    profiles = startup._ida_config_directory(root, config, config_root)
    if accepted_root is None:
        accepted = startup.project_path(root, config, 'ida_exports')
    else:
        accepted = (root/accepted_root).resolve()
        if (not accepted.is_dir() or
                not any(accepted.is_relative_to(root/base) for base in ('orig', 'status/ida/snapshots'))):
            raise ValueError('Supplemental IDA input must use an existing project orig or immutable snapshot directory')
    return profiles, accepted


def export(root, image, label, destination_root='orig/ghidra/images', standalone=False,
           *, config_root=None, accepted_root=None):
    root = Path(root).resolve()
    config = startup.project(root)
    state = startup.load_state(root)
    if not standalone and (state['status'] != 'attention' or state['attention']['kind'] != 'psyq_review'):
        raise ValueError('Supplemental export requires the paused PsyQ review')
    if (not standalone and image not in config['analysis']['images']) or not startup.IMAGE_PATTERN.fullmatch(image) or not startup.LABEL_PATTERN.fullmatch(label):
        raise ValueError('Invalid supplemental image or label')
    profiles, accepted_directory = accepted_input_paths(root, config, config_root, accepted_root)
    profile = startup.read_json(profiles/(image+'.json'))
    gp_check = startup.validate_gp_config(root, profile)
    accepted = accepted_directory/image
    manifest = startup.verify_ida_image(root, accepted.parent, profiles, image)
    receipts = [startup.read_json(path) for path in (root/'status/ida/accepted').glob('*.json')]
    bindings = [item for receipt in receipts
                if receipt.get('destination') == startup.relative(root, accepted.parent)
                for item in receipt['images'] if item['image'] == image]
    if len(bindings) != 1 or bindings[0]['files'] != manifest['files'] or bindings[0]['config_sha256'] != manifest['config_sha256']:
        raise ValueError('Supplemental requires unchanged accepted IDA evidence')
    functions = startup.read_json(accepted/'functions.json')
    functions = functions['functions'] if isinstance(functions, dict) else functions
    inventory = [{'address': format(row['address'], '08X'), 'sha256': row['sha256'], 'chunks': row['chunks']}
                 for row in functions]
    load = profile['loads'][0]
    original = (root/load['path']).resolve()
    destination = (root/destination_root/image).resolve()
    if not destination.is_relative_to(root/'orig'):
        raise ValueError('Supplemental destination must stay inside orig')
    if destination.exists():
        raise ValueError('Refusing accepted supplemental output')
    run = root/'status/ghidra/runs'/label
    run.mkdir(parents=True, exist_ok=False)
    input_data = {'image': image, 'original_image_sha256': digest(original.read_bytes()),
                  'gp': format(profile['gp'], 'X'), 'functions': inventory,
                  'load': {'path': str(original), 'base': format(load['base'], 'X'), 'offset': load.get('offset', 0)}}
    startup.atomic_json(run/'input.json', input_data)
    ghidra = state['decisions']['tools']['ghidra']
    scripts = startup.TOOLS/'ghidra'
    command = [str(Path(ghidra)/'support/analyzeHeadless.bat'), str(run), 'supplemental',
               '-import', str(original), '-loader', 'BinaryLoader', '-loader-baseAddr', hex(load['base']),
               '-loader-fileOffset', hex(load.get('offset', 0)),
               '-loader-length', hex(original.stat().st_size-load.get('offset', 0)),
               '-processor', 'PSX:LE:32:default', '-cspec', 'default',
               '-scriptPath', str(scripts), '-preScript', 'SeedPseudocodeFunctions.java', str(run/'input.json'),
               str(run/'seed-report.json'), '-postScript', 'ExportPseudocodeFunctions.java',
               str(run/'input.json'), str(run/'exports')]
    script_hashes = {name: startup.digest_file(scripts/name)
                     for name in ('SeedPseudocodeFunctions.java', 'ExportPseudocodeFunctions.java')}
    startup.atomic_json(run/'command.json', {'argv': command, 'gp_verification': gp_check, 'scripts': script_hashes})
    with (run/'headless.log').open('wb') as log:
        subprocess.run(command, cwd=root, stdout=log, stderr=subprocess.STDOUT, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    startup.validate_gp_config(root, profile)
    comparison = verify(root, run, profile, inventory)
    startup.atomic_json(run/'exports/comparison.json', comparison)
    for name in ('input.json', 'seed-report.json', 'command.json'):
        shutil.copy2(run/name, run/'exports'/name)
    files = [{'path': path.relative_to(run/'exports').as_posix(), 'sha256': startup.digest_file(path)}
             for path in sorted((run/'exports').rglob('*')) if path.is_file()]
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(run/'exports', destination)
    for row in files:
        if startup.digest_file(destination/row['path']) != row['sha256']:
            raise ValueError('Supplemental publication hash mismatch')
    startup.atomic_json(root/'status/ghidra'/('accepted-'+label+'.json'),
                        {'image': image, 'run': startup.relative(root, run), 'destination': startup.relative(root, destination),
                         'original_image_sha256': input_data['original_image_sha256'], 'files': files,
                         'command': command, 'scripts': script_hashes, 'gp_verification': gp_check})
    return {'image': image, 'destination': startup.relative(root, destination), 'functions': len(inventory),
            'comparison_counts': comparison['counts'], 'failures': len(comparison['failures'])}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--image', required=True)
    parser.add_argument('--label', required=True)
    parser.add_argument('--destination-root', default='orig/ghidra/images')
    parser.add_argument('--standalone', action='store_true', help='Analyze explicitly requested additional accepted images outside the startup image set')
    parser.add_argument('--config-root', help='Additional reviewed profiles under project tools/ida')
    parser.add_argument('--accepted-root', help='Immutable accepted IDA input root; receipt and hash validation remain required')
    args = parser.parse_args()
    print(json.dumps(export(args.project, args.image, args.label, args.destination_root, args.standalone,
                            config_root=args.config_root, accepted_root=args.accepted_root)))
