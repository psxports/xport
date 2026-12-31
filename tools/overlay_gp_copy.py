"""Validate a statically reviewed indexed disc read and fixed-address overlay copy"""
import hashlib
import json
from pathlib import Path
import struct

from overlay_gp import _bound, _digest, _owned
from overlay_gp_static import _destination


def validate(root, profile, evidence):
    import startup
    root = Path(root).resolve()
    parent_path = _bound(root, evidence, 'parent_config', 'tools')
    parent = startup.read_json(parent_path)
    if parent['image'] == profile['image'] or parent.get('gp_evidence', {}).get('source') != 'runtime_initializer':
        raise ValueError('Copy loader requires a distinct direct initializer parent')
    result = startup.validate_gp_config(root, parent)
    if profile.get('gp') != parent['gp']:
        raise ValueError('Overlay GP differs from parent')
    original_path = _bound(root, evidence, 'parent_original_path')
    load = parent['loads'][0]
    if _owned(root, load['path']) != original_path:
        raise ValueError('Copy loader parent original mismatch')
    original = original_path.read_bytes()[load.get('offset', 0):]

    def data(address, size):
        begin = address-load['base']
        if begin < 0 or begin+size > len(original):
            raise ValueError('Copy loader evidence escapes original')
        return original[begin:begin+size]

    def word(address):
        return int.from_bytes(data(address, 4), 'little')

    acceptance_path = _bound(root, evidence, 'parent_acceptance_receipt', 'status/ida/accepted')
    receipt = startup.read_json(acceptance_path)
    matches = [row for row in receipt['images'] if row['image'] == parent['image']]
    if len(matches) != 1 or matches[0]['config_sha256'] != _digest(parent_path):
        raise ValueError('Copy loader requires accepted parent profile')
    image_root = root/receipt['destination']/parent['image']
    for item in matches[0]['files']:
        if _digest(_owned(root, str((image_root/item['path']).relative_to(root)))) != item['sha256']:
            raise ValueError('Changed accepted parent artifact')
    review_path = _bound(root, evidence, 'loader_review', 'status')
    review = startup.read_json(review_path)
    overlay = _bound(root, evidence, 'overlay_original_path')
    raw = overlay.read_bytes()
    overlay_load = profile['loads'][0]
    if (len(profile['loads']) != 1 or _owned(root, overlay_load['path']) != overlay or overlay_load.get('offset', 0) != 0 or
            review.get('reviewed_complete') is not True or review.get('runtime_observed') is not False or
            review.get('overlay_sha256') != _digest(overlay) or review.get('gp') != profile['gp']):
        raise ValueError('Copy loader review does not bind this raw overlay')
    for binding in review['source_ranges']:
        if hashlib.sha256(data(binding['start'], binding['end']-binding['start'])).hexdigest() != binding['sha256']:
            raise ValueError('Changed copy loader review bytes')
    base = overlay_load['base']
    if not 0x80000000 <= base < base+len(raw) <= 0x80200000 or base % 4:
        raise ValueError('Copy loader overlay escapes RAM')
    site = review['read_site']
    source_register = review['source_register']
    if source_register not in range(16, 24):
        raise ValueError('Copy loader source must use a callee-preserved register')

    def call(site, target):
        w = word(site)
        if w >> 26 != 3 or (((site+4)&0xf0000000)|((w&0x3ffffff)<<2)) != target:
            raise ValueError('Copy loader JAL differs from reviewed target')

    roles = review['calls']
    for delta, name in ((0, 'read'), (8, 'draw_sync'), (16, 'enter_critical'), (24, 'flush_cache'),
                        (32, 'exit_critical'), (48, 'size'), (64, 'copy')):
        call(site+delta, roles[name])
    file_id = review['file_id']
    move_source = source_register << 21 | 5 << 11 | 0x21
    required = {site-4: 0x24040000|file_id, site+4: move_source, site+12: 0x00002021,
                site+20: 0, site+28: 0, site+36: 0, site+52: 0x24040000|file_id,
                site+56: move_source, site+60: 0x00403021, site+68: 0x02002021}
    if any(word(pc) != expected for pc, expected in required.items()):
        raise ValueError('Copy loader argument or delay slot mismatch')
    high, low = word(site+40), word(site+44)
    if high >> 16 != 0x3c10 or low >> 16 != 0x8e10:
        raise ValueError('Copy loader destination is not a reviewed pointer load')
    pointer = ((high&0xffff)<<16)+((low&0xffff)-(0x10000 if low&0x8000 else 0))
    if word(pointer) != base or pointer != review['destination_pointer']:
        raise ValueError('Copy loader destination mismatch')
    if word(review['size_table']+4*file_id) != len(raw):
        raise ValueError('Copy loader file size mismatch')
    extraction_path = _bound(root, review, 'extraction_receipt', 'status')
    extraction = startup.read_json(extraction_path)
    assets = [item for disc in extraction['discs'] for item in disc['files']
              if (root/item['path']).resolve() == overlay]
    if len(assets) != 1 or assets[0]['sha256'] != _digest(overlay):
        raise ValueError('Copy loader original extraction mismatch')
    msf = data(review['position_table']+4*file_id, 3)
    if any((v&15) > 9 or v>>4 > 9 for v in msf):
        raise ValueError('Invalid indexed disc MSF')
    m, s, f = [(v>>4)*10+(v&15) for v in msf]
    if (m*60+s)*75+f-150 != assets[0]['lba']:
        raise ValueError('Copy loader disc position selects a different asset')
    functions = startup.read_json(image_root/'functions.json')
    for function in functions:
        body = b''.join(data(a, z-a) for a, z in function['chunks'])
        if hashlib.sha256(body).hexdigest() != function['sha256']:
            raise ValueError('Accepted parent body differs from original')
        for instruction in function['raw_instructions']:
            raw_word = bytes.fromhex(instruction['bytes'])
            if data(instruction['address'], len(raw_word)) != raw_word:
                raise ValueError('Accepted parent word differs from original')
    writers = {ins['address']: int.from_bytes(bytes.fromhex(ins['bytes']), 'little')
               for function in functions for ins in function['raw_instructions']
               if _destination(int.from_bytes(bytes.fromhex(ins['bytes']), 'little')) == 28}
    declared = {int(pc, 0): value for pc, value in review['parent_gp_writers'].items()}
    if writers != declared:
        raise ValueError('Unreviewed parent GP writer')
    initializer = result['initializer']['site']
    for pc, value in writers.items():
        if pc in (initializer, initializer+4):
            continue
        if value != 0x8e1c000c:
            raise ValueError('Unreviewed parent GP restore form')
    semantics = review.get('semantic_contract', {})
    if any(not semantics.get(key) for key in ('gp_context_preservation', 'read_completion', 'cache_residency', 'copy_abi', 'code_partition')):
        raise ValueError('Incomplete copy loader semantic review')
    if review['code_ranges'] != profile['code_ranges'] or review['seeds'] != profile['seeds']:
        raise ValueError('Copy loader code inventory mismatch')
    for a, z in profile['code_ranges']:
        if a % 4 or z % 4 or not base <= a < z <= base+len(raw):
            raise ValueError('Copy loader code range escapes original')
        for pos in range(a-base, z-base, 4):
            if _destination(int.from_bytes(raw[pos:pos+4], 'little')) == 28:
                raise ValueError('Overlay code changes inherited GP')
    if not profile['seeds'] or profile['entry'] not in profile['seeds'] or any(not any(a <= seed < z for a, z in profile['code_ranges']) for seed in profile['seeds']):
        raise ValueError('Unbounded copy loader seed')
    return {'gp': profile['gp'], 'initializer': result['initializer'], 'inherited_from': parent['image'],
            'static_entries': profile['seeds'], 'observed_entries': [], 'loader_review_sha256': _digest(review_path)}
