"""Validate complete reviewed overlay extents against preserved loader inheritance"""
import hashlib
import json
from pathlib import Path

from overlay_gp import _bound, _digest, _owned
from overlay_gp_static import _destination


def validate(root, profile, evidence):
    import startup
    from overlay_gp_table import _accepted, validate as validate_table

    root = Path(root).resolve()
    if evidence.get('source') != 'inherited_reviewed_overlay':
        raise ValueError('Unsupported reviewed overlay source')
    review_path = _bound(root, evidence, 'review', 'status')
    review = json.loads(review_path.read_text(encoding='utf-8-sig'))
    if review.get('schema') != 'xport-reviewed-overlay-extents-v1':
        raise ValueError('Unsupported overlay extent review')
    loads = profile.get('loads', [])
    if len(loads) != 1 or loads[0].get('offset', 0) != 0:
        raise ValueError('Reviewed overlay requires one unchanged raw load')
    load = loads[0]
    original = _owned(root, load['path'])
    raw = original.read_bytes()
    base = load['base']
    if (type(base) is not int or base % 4 or len(raw) % 4 or
            not 0x80000000 <= base < base + len(raw) <= 0x80200000 or
            review.get('image') != profile.get('image') or
            review.get('original_sha256') != _digest(original) or
            review.get('base') != base or review.get('gp') != profile.get('gp')):
        raise ValueError('Reviewed overlay identity differs from original')
    if review.get('mode') == 'accepted_physical_overlay':
        accepted = _accepted(root, evidence, 'source')
        inherited = startup.validate_gp_config(root, accepted['config'])
        if original != accepted['raw_path'] or base != accepted['base']:
            raise ValueError('Reviewed overlay differs from accepted physical load')
        parent_image = accepted['config']['image']
    elif review.get('mode') == 'level_table_copy':
        anchor_path = _bound(root, evidence, 'table_anchor_profile', 'status')
        anchor = json.loads(anchor_path.read_text(encoding='utf-8-sig'))
        inherited = validate_table(root, anchor, anchor['gp_evidence'])
        table_review_path = _bound(root, anchor['gp_evidence'], 'loader_review', 'status')
        table_review = json.loads(table_review_path.read_text(encoding='utf-8-sig'))
        loader_profile_path = _bound(root, anchor['gp_evidence'], 'loader_config', 'tools/ida')
        loader_profile = json.loads(loader_profile_path.read_text(encoding='utf-8-sig'))
        retained_loader_base = loader_profile['loads'][0]['base']
        indices = [row['level_index'] for row in table_review['table']['rows']
                   if row['basename'] + '.OVL' == original.name]
        if (not indices or review.get('table_indices') != indices or base != anchor['loads'][0]['base'] or
                base + len(raw) > retained_loader_base):
            raise ValueError('Reviewed overlay is outside the proven copied table load')
        parent_image = inherited['inherited_from']
    else:
        raise ValueError('Missing reviewed physical loader mode')
    if inherited['gp'] != profile.get('gp'):
        raise ValueError('Reviewed overlay GP differs from loader inheritance')
    boundary_path = _bound(root, review, 'boundary_review', 'status')
    boundary = json.loads(boundary_path.read_text(encoding='utf-8-sig'))
    if boundary.get('status') != 'reviewed_original_boundaries':
        raise ValueError('Overlay original boundaries are not reviewed')
    functions = review.get('functions')
    if not isinstance(functions, list) or not functions:
        raise ValueError('Missing complete overlay extents')
    claimed, entries = set(), set()
    for function in functions:
        entry = function.get('address')
        if type(entry) is not int or entry in entries:
            raise ValueError('Duplicate overlay extent entry')
        entries.add(entry)
        body = bytearray()
        contains_entry = False
        for start, end in function.get('chunks', []):
            if start % 4 or end % 4 or not base <= start < end <= base + len(raw):
                raise ValueError('Overlay extent escapes original load')
            contains_entry |= start <= entry < end
            body.extend(raw[start-base:end-base])
            claimed.update(range(start, end, 4))
        if not contains_entry or not any(body) or hashlib.sha256(body).hexdigest() != function.get('sha256'):
            raise ValueError('Overlay complete extent hash differs')
    expected = boundary.get('images', {}).get(profile['image'])
    if expected != functions:
        raise ValueError('Reviewed overlay function inventory differs')
    ranges = profile.get('code_ranges', [])
    selected = {site for start, end in ranges for site in range(start, end, 4)}
    if selected != claimed or set(profile.get('seeds', [])) != entries or profile.get('entry') not in entries:
        raise ValueError('Profile code/seed partition differs from reviewed extents')
    if any(_destination(int.from_bytes(raw[site-base:site-base+4], 'little')) == 28 for site in claimed):
        raise ValueError('Reviewed overlay code writes GP')
    outside = [{'address': base + offset, 'word': format(int.from_bytes(raw[offset:offset+4], 'little'), '08X')}
               for offset in range(0, len(raw), 4) if base + offset not in claimed and
               _destination(int.from_bytes(raw[offset:offset+4], 'little')) == 28]
    if review.get('gp_patterns_outside_reviewed_code') != outside:
        raise ValueError('Unclassified outside-code GP pattern inventory changed')
    return {'gp': inherited['gp'], 'initializer': inherited['initializer'], 'inherited_from': parent_image,
            'static_entries': sorted(entries), 'observed_entries': [],
            'boundary_review_sha256': _digest(boundary_path),
            'outside_code_gp_patterns': outside,
            'scope': 'Reviewed static entries only; outside-code words and runtime reachability are not promoted'}
