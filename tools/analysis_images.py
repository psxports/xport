"""Resolve explicitly reviewed resident parents without inferring active overlay identities"""
from pathlib import Path


def resident_spans(profile, root):
    if root is None or not profile.get('loads'):
        return [(row['start'], row['end']) for row in profile['segments']]
    root = Path(root).resolve()
    spans = []
    for load in profile['loads']:
        source = (root/load['path']).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            raise ValueError('Resident load must use an existing project original')
        offset = load.get('offset', 0)
        size = source.stat().st_size-offset
        if offset < 0 or size <= 0:
            raise ValueError('Invalid resident original load bounds')
        spans.append((load['base'], load['base']+size))
    spans.extend((row['start'], row['end']) for row in profile['segments'] if row.get('class') == 'BSS')
    return spans


def resident_parents(config, profiles, *, root=None):
    selected = config.get('analysis', {}).get('resident_parents', {})
    if not isinstance(selected, dict):
        raise ValueError('Resident parent selection must be an image mapping')
    for child, parent in selected.items():
        if child == parent or child not in profiles or parent not in profiles:
            raise ValueError('Resident parent refers to missing or identical images')
        left, right = profiles[child], profiles[parent]
        if (left.get('gp') != right.get('gp') or
                right.get('gp_evidence', {}).get('source') not in ('runtime_initializer', 'entry_runtime_initializer')):
            raise ValueError('Resident parent requires matching GP and a direct initializer')
        for a, z in resident_spans(left, root):
            for b, end in resident_spans(right, root):
                if a < end and b < z:
                    raise ValueError('Resident parent and child load segments overlap')
    return selected


def resident_targets(image, target, parents, exported, by_address):
    parent = parents.get(image)
    if not parent:
        return []
    exact = [item for item in by_address.get(target, []) if item[0] == parent]
    if exact:
        return exact
    return [(parent, function['address']) for function in exported[parent]
            if any(start <= target < end for start, end in function['chunks'])]
