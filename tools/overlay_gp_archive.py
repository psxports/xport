"""Validate hash-bound archive overlays with original-MIPS loader fixtures"""
import hashlib
import json
from pathlib import Path
import struct

from mips_function_fixture import MipsFunctionFixture
from overlay_gp import _bound, _digest, _owned
from overlay_gp_static import _destination


def validate(root, profile, evidence):
    import startup

    root = Path(root).resolve()
    parent_path = _bound(root, evidence, 'parent_config', 'tools/ida')
    original_path = _bound(root, evidence, 'parent_original_path')
    receipt_path = _bound(root, evidence, 'parent_acceptance_receipt', 'status/ida/accepted')
    review_path = _bound(root, evidence, 'loader_review', 'status')
    overlay_path = _bound(root, evidence, 'overlay_original_path')
    parent = json.loads(parent_path.read_text(encoding='utf-8-sig'))
    if parent.get('image') == profile.get('image') or parent.get('gp_evidence', {}).get('source') not in ('runtime_initializer', 'entry_runtime_initializer'):
        raise ValueError('Archive overlay requires a distinct direct-initializer parent')
    gp_result = startup.validate_gp_config(root, parent)
    gp = profile.get('gp')
    if not gp or gp != gp_result['gp']:
        raise ValueError('Archive overlay GP differs from original parent')
    if len(parent.get('loads', [])) != 1 or _owned(root, parent['loads'][0]['path']) != original_path:
        raise ValueError('Archive parent load mismatch')
    load = parent['loads'][0]
    original = original_path.read_bytes()
    payload = original[load.get('offset', 0):]
    base = load['base']
    receipt = json.loads(receipt_path.read_text(encoding='utf-8-sig'))
    accepted = [item for item in receipt.get('images', []) if item['image'] == parent['image']]
    if receipt.get('version') != 1 or len(accepted) != 1 or accepted[0]['config_sha256'] != _digest(parent_path):
        raise ValueError('Archive parent is not an unchanged accepted profile')
    parent_root = (root / receipt['destination'] / parent['image']).resolve()
    if not parent_root.is_relative_to(root) or not parent_root.is_dir():
        raise ValueError('Foreign or missing accepted archive parent directory')
    for item in accepted[0]['files']:
        path = (parent_root / item['path']).resolve()
        if not path.is_relative_to(parent_root) or _digest(path) != item['sha256']:
            raise ValueError('Accepted archive parent artifacts changed')
    functions = json.loads((parent_root / 'functions.json').read_text(encoding='utf-8-sig'))
    by_address = {function['address']: function for function in functions}
    review = json.loads(review_path.read_text(encoding='utf-8-sig'))
    if (review.get('schema') != 'xport-archive-loader-review-v1' or not review.get('reviewed_complete')
            or review.get('runtime_observed') is not False or review.get('gp') != gp):
        raise ValueError('Missing complete static archive loader review')
    audit_path = _bound(root, review, 'audit', 'status')
    if not audit_path.read_text(encoding='utf-8-sig').strip():
        raise ValueError('Empty archive loader audit')
    required_semantics = {'archive_layout', 'record_destination', 'completion_and_lifetime', 'entry_dispatch', 'gp_preservation', 'code_partition'}
    if set(review.get('semantic_contract', {})) != required_semantics or any(not isinstance(text, str) or not text.strip() for text in review['semantic_contract'].values()):
        raise ValueError('Incomplete archive loader semantic contract')
    for binding in review['functions']:
        function = by_address.get(binding['address'])
        if not function or function['sha256'] != binding['sha256'] or function['chunks'] != binding['chunks']:
            raise ValueError('Archive loader function binding changed')
        raw = b''.join(payload[start - base:end - base] for start, end in function['chunks'])
        if hashlib.sha256(raw).hexdigest() != function['sha256']:
            raise ValueError('Archive loader original bytes changed')
    for span in review['additional_original_spans']:
        raw = payload[span['start'] - base:span['end'] - base]
        if len(raw) != span['end'] - span['start'] or hashlib.sha256(raw).hexdigest() != span['sha256']:
            raise ValueError('Archive context-save/restore bytes changed')
    expected_writers = {int(item['address']): item['word'] for item in review['parent_gp_writers']}
    actual_writers = {base + offset: struct.unpack_from('<I', payload, offset)[0] for offset in range(0, len(payload) - 3, 4) if _destination(struct.unpack_from('<I', payload, offset)[0]) == 28}
    if actual_writers != expected_writers:
        raise ValueError('Whole original parent GP-writer inventory changed')
    initializer = gp_result['initializer']['site']
    pair = review['saved_context_pair']
    save_word = struct.unpack_from('<I', payload, pair['save'] + 4 - base)[0]
    restore_word = struct.unpack_from('<I', payload, pair['restore'] + 4 - base)[0]
    if (save_word != (0xAC000000 | pair['base_register'] << 21 | 28 << 16 | pair['offset'])
            or restore_word != (0x8C000000 | pair['base_register'] << 21 | 28 << 16 | pair['offset'])):
        raise ValueError('Original context GP save/restore slot mismatch')
    for item in review['parent_gp_writers']:
        address, word, kind = item['address'], item['word'], item['kind']
        if kind == 'initializer':
            if address not in (initializer, initializer + 4):
                raise ValueError('Unexpected parent GP initializer')
        elif kind == 'saved_context_restore':
            if address != pair['restore'] + 4 or word != restore_word:
                raise ValueError('Invalid saved-context GP load')
        elif kind == 'noncode':
            if any(start <= address < end for start, end in review['parent_text_ranges']):
                raise ValueError('Noncode GP candidate overlaps parent text')
            if any(start <= address < end for function in functions for start, end in function['chunks']):
                raise ValueError('Noncode GP candidate overlaps accepted instructions')
        else:
            raise ValueError('Unsupported parent GP writer classification')
    overlay = overlay_path.read_bytes()
    loads = profile.get('loads', [])
    if (len(loads) != 1 or _owned(root, loads[0]['path']) != overlay_path or loads[0].get('offset', 0) != 0):
        raise ValueError('Archive overlay requires one exact offset-zero load')
    overlay_base = loads[0]['base']
    if overlay_base != review['destination'] or overlay_base % 4 or not 0x80000000 <= overlay_base < overlay_base + len(overlay) <= 0x80200000:
        raise ValueError('Invalid archive overlay destination')
    discovery_path = _bound(root, evidence, 'discovery', 'status')
    discovery = json.loads(discovery_path.read_text(encoding='utf-8-sig'))
    selected = [item for item in discovery['images'] if item['image'] == profile['image']]
    if len(selected) != 1:
        raise ValueError('Missing unique overlay code-discovery binding')
    selected = selected[0]
    if (selected['sha256'] != _digest(overlay_path) or selected['base'] != overlay_base
            or selected['code_ranges'] != profile['code_ranges'] or selected['seeds'] != profile['seeds']):
        raise ValueError('Overlay profile differs from reviewed discovery')
    ranges = profile['code_ranges']
    previous = overlay_base
    for start, end in ranges:
        if start % 4 or end % 4 or start < previous or not overlay_base <= start < end <= overlay_base + len(overlay):
            raise ValueError('Invalid bounded archive overlay code range')
        for address in range(start, end, 4):
            if _destination(struct.unpack_from('<I', overlay, address - overlay_base)[0]) == 28:
                raise ValueError('Archive overlay selected code writes GP')
        previous = end
    if (not ranges or profile.get('entry') not in profile['seeds'] or not profile['seeds']
            or any(not any(start <= seed < end for start, end in ranges) for seed in profile['seeds'])):
        raise ValueError('Missing bounded original archive entry seeds')
    candidates = [{'address': overlay_base + offset, 'word': struct.unpack_from('<I', overlay, offset)[0], 'in_code': False} for offset in range(0, len(overlay) - 3, 4) if _destination(struct.unpack_from('<I', overlay, offset)[0]) == 28]
    if candidates != selected['noncode_gp_candidates']:
        raise ValueError('Unclassified original GP candidate inventory changed')
    archive_path = _bound(root, evidence, 'archive_original_path')
    selection = evidence['archive_selection']
    offset = selection['payload_offset']
    header = selection['record_offset']
    archive_size = archive_path.stat().st_size
    if (type(header) is not int or type(offset) is not int or header < 0 or offset < 0
            or header + 8 > archive_size or offset + len(overlay) > archive_size):
        raise ValueError('Original archive selection exceeds file bounds')
    with archive_path.open('rb') as stream:
        stream.seek(header)
        record = stream.read(8)
        stream.seek(offset)
        selected_payload = stream.read(len(overlay))
    _, mode, extension, size = struct.unpack('<HBBI', record)
    if ((mode, extension) != tuple(review['record_selector']) or size != len(overlay)
            or selected_payload != overlay or not selection['stage'] in selected['aliases']):
        raise ValueError('Original archive record does not select exact overlay bytes')
    # Replay the original destination initializer and selected loader branch without call substitutes
    fixture_results = []
    required_roles = {'initialize_destination', 'select_archive_record', 'save_context', 'restore_context'}
    if {item.get('role') for item in review['fixtures']} != required_roles:
        raise ValueError('Missing original loader and context fixtures')
    for item in review['fixtures']:
        memory = bytearray(2097152)
        memory[base - 0x80000000:base - 0x80000000 + len(payload)] = payload
        for address, value in item['memory_words']:
            struct.pack_into('<I', memory, address - 0x80000000, value)
        if item['role'] == 'select_archive_record':
            struct.pack_into('<II', memory, item['record_address'] - 0x80000000,
                             struct.unpack_from('<I', record)[0], len(overlay))
        registers = [0] * 32
        for register, value in item['registers']:
            registers[register] = value
        registers[28] = gp
        machine = MipsFunctionFixture(payload, base, memory, registers)
        exit_pc, steps = machine.execute(item['entry'], item.get('limit', 10000))
        if exit_pc != registers[31] or machine.registers[28] != gp:
            raise ValueError('Original archive loader does not preserve reviewed GP')
        for address, value in item['expected_words']:
            actual = int.from_bytes(machine.memory[address - 0x80000000:address - 0x80000000 + 4], 'little')
            if actual != value:
                raise ValueError('Original archive loader destination/size mismatch')
        if item['role'] == 'select_archive_record':
            for address in item['expected_size_addresses']:
                if struct.unpack_from('<I', machine.memory, address - 0x80000000)[0] != len(overlay):
                    raise ValueError('Original loader did not retain exact archive record length')
        fixture_results.append({'role': item['role'], 'instructions': steps, 'gp': gp})
    return {'gp': gp, 'source': 'inherited_archive_loader', 'static_entries': profile['seeds'],
            'observed_entries': [], 'destination': overlay_base, 'fixtures': fixture_results,
            'noncode_gp_candidates': len(candidates), 'audit_sha256': _digest(audit_path),
            'scope': 'Hash-bound original archive records and selected static code; runtime observation and unknown indirect paths are not claimed'}
