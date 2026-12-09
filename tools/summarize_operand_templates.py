"""Publish scoped implementation planning counts and explicit family substitutions"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def overlay_images(root, config):
    result = {row['image'] for row in config['analysis'].get('overlay_binary_aliases', [])}
    profiles = root / config.get('paths', {}).get('ida_configs', 'tools/ida')
    for image in config['analysis'].get('images', []):
        path = profiles / (image + '.json')
        if not path.is_file():
            continue
        profile = json.loads(path.read_text(encoding='utf-8-sig'))
        source = profile.get('gp_evidence', {}).get('source', '')
        if profile.get('image') == image and (source.startswith('inherited_') or source == 'accepted_overlay_profile'):
            result.add(image)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--input', type=Path, required=True)
    args = parser.parse_args()
    root = args.project.resolve()
    directory = args.input if args.input.is_absolute() else root / args.input
    report_path = directory / 'report.json'
    verification_path = directory / 'verification.json'
    report = json.loads(report_path.read_text(encoding='utf-8-sig'))
    verified = json.loads(verification_path.read_text(encoding='utf-8-sig'))
    if verified['status'] != 'pass' or verified['report_sha256'] != sha(report_path):
        raise ValueError('Current independent verification required')
    config = json.loads((root / 'xport-project.json').read_text(encoding='utf-8-sig'))
    from function_work_units import manifest_path
    exact_path = manifest_path(root, config)
    exact = json.loads(exact_path.read_text(encoding='utf-8-sig'))
    if sha(exact_path) != report['inputs']['exact_body_manifest_sha256']:
        raise ValueError('Exact-body queue changed')
    units = {row['unit']: row for row in exact['units']}
    main_image = config['analysis']['default_image']
    source_map = overlay_images(root, config)
    scope_counts, family_map, by_unit = {}, {}, {}
    for tier in report['tiers']:
        document = json.loads((directory / report['artifacts'][tier]['path']).read_text(encoding='utf-8-sig'))
        stats = Counter()
        for family in document['families']:
            occurrences = [member for unit in family['exact_body_units'] for member in units[unit]['occurrences']]
            main = any(member['image'] == main_image for member in occurrences)
            overlay = any(member['image'] in source_map for member in occurrences)
            sdk_only = all(member['reviewed_sdk_identity'] for member in occurrences)
            stats['all_templates'] += 1
            stats['main_templates'] += main
            stats['overlay_templates'] += overlay
            stats['shared_main_overlay_templates'] += main and overlay
            stats['new_overlay_templates_relative_to_main'] += overlay and not main
            stats['sdk_only_templates'] += sdk_only
            stats['templates_with_unreviewed_game_occurrences'] += not sdk_only
            if tier == 'scalar_constants':
                family_map[family['id']] = family
                for unit in family['exact_body_units']:
                    by_unit[unit] = family['id']
        scope_counts[tier] = dict(stats)
    catalogue, prototypes, changing = {}, {}, defaultdict(set)
    variants_path = directory / report['artifacts']['variants']['path']
    if sha(variants_path) != report['artifacts']['variants']['sha256']:
        raise ValueError('Variant certificate changed')
    with variants_path.open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            family_id = by_unit[row['exact_body_unit']]
            family = family_map[family_id]
            identity = {'image': row['image'], 'address': row['address']}
            params = row['tiers']['scalar_constants']['parameters']
            parameter_map = {(param['index'], param['role']): param for param in params}
            if family_id not in catalogue:
                catalogue[family_id] = {'id': family_id, 'shared_template': family['shared_template'],
                                         'representative': identity, 'exact_body_units': family['exact_body_units'],
                                         'occurrences': [], 'blockers': set(), 'variable_roles': []}
                prototypes[family_id] = parameter_map
            record = catalogue[family_id]
            record['blockers'].update(row['tiers']['scalar_constants']['blockers'])
            substitutions = []
            if family['shared_template']:
                for key, param in parameter_map.items():
                    if param != prototypes[family_id].get(key):
                        substitutions.append(param)
                        changing[family_id].add(param['role'])
            record['occurrences'].append({**identity, 'exact_body_unit': row['exact_body_unit'],
                                           'substitutions_from_representative': substitutions})
    categories, examples = Counter(), []
    catalogue_path = directory / 'scalar-specialization-catalogue.jsonl'
    with catalogue_path.open('w', encoding='utf-8') as stream:
        for family_id, row in catalogue.items():
            roles = changing[family_id]
            row['variable_roles'] = sorted(roles)
            row['blockers'] = sorted(row['blockers'])
            if not row['shared_template']:
                category = 'separate_existing_exact_body'
            elif roles & {'scalar_immediate', 'shift_amount'}:
                category = 'shared_with_numeric_parameters'
            elif roles & {'address_hi16', 'address_lo16', 'gp_address', 'direct_call', 'tail_call'}:
                category = 'shared_with_addresses_or_call_bindings'
            else:
                category = 'shared_with_local_relocation'
            row['category'] = category
            categories[category] += 1
            stream.write(json.dumps(row, separators=(',', ':')) + '\n')
            if row['shared_template']:
                examples.append({'id': family_id, 'representative': row['representative'],
                                 'exact_bodies': len(row['exact_body_units']), 'occurrences': len(row['occurrences']),
                                 'variable_roles': row['variable_roles']})
    examples.sort(key=lambda row: (-row['exact_bodies'], -row['occurrences'], row['id']))
    output = {'status': 'complete', 'functions': report['functions'], 'existing_exact_body_units': report['exact_body_units'],
              'scope_counts': scope_counts, 'recommended_planning_tier': 'scalar_constants',
              'recommended_tier_family_categories': dict(categories),
              'interpretation': 'The scalar tier gives conservative, losslessly verified specialization templates; the exact minimum number of native C algorithms is unknown until full semantic/ABI/type audits. Memory-offset templates are an additional layout-dependent opportunity',
              'queue_modified': False, 'original_inputs_modified': False,
              'report_sha256': sha(report_path), 'verification_sha256': sha(verification_path),
              'catalogue': {'path': catalogue_path.name, 'sha256': sha(catalogue_path)},
              'largest_families': examples[:12]}
    (directory / 'plan.json').write_text(json.dumps(output, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: output[key] for key in ('functions', 'scope_counts', 'recommended_tier_family_categories')}))


if __name__ == '__main__':
    main()
