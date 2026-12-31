"""Publish standalone SDK identities through the existing startup review gate"""
import argparse
import collections
import json
from pathlib import Path
import re

from psyq_analyzer import bind_inventory, load_objects, read_image, save_scan, scan_loaded
from psyq_catalog import file_sha
from xport_project import atomic_json, load_project


def image_layout(profile, source):
    load = profile['loads'][0]
    with Path(source).open('rb') as stream:
        executable = stream.read(8) == b'PS-X EXE'
    if executable:
        _, base, _ = read_image(source)
        if load['base'] != base or load.get('offset') != 0x800:
            raise ValueError('SDK image does not match original load profile')
        return None
    ranges = profile.get('code_ranges', [])
    if len(ranges) != 1 or len(ranges[0]) != 2:
        raise ValueError('Raw SDK image requires one reviewed bounded code range')
    start, end = ranges[0]
    if start < load['base']:
        raise ValueError('Raw SDK code range precedes load base')
    layout = dict(base=start, offset=load.get('offset', 0) + start - load['base'], bytes=end - start)
    read_image(source, layout)
    return layout


def recognize(project, label, catalog=None):
    root, config = load_project(project)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', label):
        raise ValueError('Invalid SDK analysis label')
    state_path = root / 'status/startup.json'
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.is_file() else {}
    recovery_sha256 = None
    if state.get('step') != 'psyq' or state.get('status') != 'running':
        if state.get('step') != 'database' or state.get('status') != 'failed':
            raise ValueError('STARTUP_PSYQ_STAGE_REQUIRED: use psyq_analyzer for independent analysis')
        expected_path = f'status/psyq-analyzer/runs/{label}/classification.json'
        manifests = sorted((root / 'status/startup-recovery').glob('revision-*.json'),
                           key=lambda path: int(path.stem.split('-')[-1]), reverse=True)
        for manifest_path in manifests:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            match = next((row for row in manifest.get('files', []) if row.get('path') == expected_path), None)
            if match:
                recovery_sha256 = match['sha256']
                break
        if not recovery_sha256:
            raise ValueError('STARTUP_PSYQ_STAGE_REQUIRED: no hash-bound classification recovery')
    configured = catalog or config.get('paths', {}).get('sdk_catalog')
    database = Path(configured) if configured else Path(__file__).resolve().parent.parent / 'psyq/catalog.sqlite'
    if not database.is_absolute():
        database = root / database
    if not database.is_file():
        raise ValueError('PSYQ_CATALOG_MISSING: build psyq/catalog.sqlite from psyq/sources.json')
    run = (root / 'status/psyq-analyzer/runs' / label).resolve()
    if not run.is_relative_to(root):
        raise ValueError('SDK reports must remain inside the project')
    if run.exists():
        raise ValueError('Refusing to overwrite SDK analysis run')
    run.mkdir(parents=True)
    accepted, pending, inputs = [], [], []
    excluded = {r['image'] for r in config.get('analysis', {}).get('excluded_images', [])}
    images = [i for i in config['analysis']['images'] if i not in excluded]
    if not images:
        raise ValueError('No selected SDK analysis images')
    objects, catalog_info = load_objects(database)
    for image in images:
        if Path(image).name != image:
            raise ValueError('Invalid SDK image identity')
        profile_path = root / config['paths'].get('ida_configs', 'tools/ida') / (image + '.json')
        profile = json.loads(profile_path.read_text(encoding='utf-8-sig'))
        if profile.get('image') != image or len(profile['loads']) != 1:
            raise ValueError('SDK analysis requires an image-qualified single-load profile')
        from startup import validate_gp_config
        validate_gp_config(root, profile)
        load = profile['loads'][0]
        source = Path(load['path'])
        source = source if source.is_absolute() else root / source
        layout = image_layout(profile, source)
        report = scan_loaded(objects, catalog_info, source, image, profile.get('gp'), layout)
        exports = root / config['paths'].get('ida_exports', 'orig/images') / image
        entries = bind_inventory(report, exports / 'functions')
        image_output = run / image
        save_scan(report, image_output)
        report_path = (image_output / 'report.json').relative_to(root).as_posix()
        inputs.append(dict(image=image, original_sha256=report['input_sha256'],
                           profile=profile_path.relative_to(root).as_posix(), profile_sha256=file_sha(profile_path),
                           report=report_path, report_sha256=file_sha(image_output / 'report.json')))
        original = {f['address']: f for f in json.loads((exports / 'functions.json').read_text(encoding='utf-8-sig'))}
        signatures = collections.defaultdict(list)
        for match in report['matches']:
            signatures[match['signature_id']].append(match)
        symbols = {s['address']: s for s in report['symbols']}
        for entry in entries:
            if entry['library_status'] == 'unrecognized':
                continue
            function = original.get(entry['address'])
            if function is None or function['sha256'] != entry['original_sha256']:
                raise ValueError('SDK original body differs from accepted function inventory')
            symbol = symbols.get(entry['address'], {})
            matches = []
            seen = set()
            for signature_id in entry['signatures']:
                for m in signatures[signature_id]:
                    key = (signature_id, m['address'])
                    if key in seen or not all(m['address'] <= start < end <= m['address'] + m['bytes'] for start, end in function['chunks']):
                        continue
                    seen.add(key)
                    matches.append(dict(version=m['version'], library=m['library'], object=m['name'],
                                        object_start=m['address'], object_end=m['address'] + m['bytes'],
                                        object_sha256=m['actual_sha256'], signature_id=signature_id,
                                        sdk_object_id=m['object_id'], checks=m['checks']))
            row = dict(image=image, address=entry['address'], original_name=function['name'],
                       sha256=entry['original_sha256'],
                       listing=(exports / 'functions' / f"{entry['address']:08X}.lst").relative_to(root).as_posix(),
                       pseudocode=(exports / function['pseudocode']).relative_to(root).as_posix() if function.get('pseudocode') else None,
                       matches=matches, names=[symbol['name']] if symbol.get('name') else symbol.get('names', []),
                       name_status=symbol.get('status', 'unavailable'),
                       sdk_name_candidates=symbol.get('names', []),
                       sdk_evidence=dict(report=report_path, report_sha256=inputs[-1]['report_sha256'],
                                         catalog_sha256=report['catalog']['sha256'], library_status=entry['library_status'],
                                         boundary_status=entry['boundary_status']))
            if not matches or entry['library_status'] != 'confirmed':
                row['reason'] = ('Original body crosses SDK signature boundaries; review original ownership'
                                 if entry['boundary_status'] == 'sdk_overlap' else
                                 'SDK candidate lacks a fully checked complete-body identity')
                pending.append(row)
            elif symbol.get('status') == 'ambiguous':
                row['reason'] = 'Conflicting SDK names; full library membership is retained separately'
                pending.append(row)
            else:
                if not symbol.get('name'):
                    row['names'] = []
                row.update(alias=symbol.get('name') or f"SDK_INTERNAL_{entry['address']:08X}", status='SKIP',
                           replacement='Existing xport SDK API or reviewed host boundary; caller ABI remains to verify',
                           wrapper_references=[], wrapper_status='SDK identity confirmed; native ABI/runtime integration unreviewed',
                           reason='Complete original body lies in a strong relocation-checked original SDK signature')
                accepted.append(row)
    classification = dict(schema='xport-psyq-project-classification-v1',
                          policy='Binary SDK identity only; startup review required before database/queue construction',
                          detector='xport', catalog=str(database.resolve()), catalog_sha256=file_sha(database),
                          inputs=inputs, wrapper_files=[], accepted=accepted, pending=pending)
    output = run / 'classification.json'
    atomic_json(output, classification)
    if recovery_sha256 and file_sha(output) != recovery_sha256:
        raise ValueError('STARTUP_PSYQ_RECOVERY_HASH_MISMATCH')
    config['paths']['sdk_classification'] = output.relative_to(root).as_posix()
    atomic_json(root / 'xport-project.json', config)
    return (dict(run=run.relative_to(root).as_posix(), detector='xport', images=images,
                 catalog=str(database.resolve()), catalog_sha256=file_sha(database)),
            dict(output=output.relative_to(root).as_posix(), accepted=len(accepted), pending=len(pending)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path)
    parser.add_argument('--label', required=True)
    parser.add_argument('--catalog', type=Path)
    args = parser.parse_args()
    recognition, classification = recognize(args.project, args.label, args.catalog)
    print(json.dumps(dict(recognition=recognition, classification=classification)))


if __name__ == '__main__':
    main()
