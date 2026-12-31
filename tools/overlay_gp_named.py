"""Validate inherited GP for reviewed named-file or resource-indexed overlay copies"""
import hashlib
import json
from pathlib import Path

from overlay_gp import _bound, _digest, _owned
from overlay_gp_static import _destination, _integer


def validate(root, profile, evidence):
    import startup

    root = Path(root).resolve()
    source = evidence.get('source')
    resource_loader = source == 'inherited_resource_loader'
    if source not in ('inherited_named_loader', 'inherited_resource_loader'):
        raise ValueError('Unsupported named loader GP source')
    parent_path = _bound(root, evidence, 'parent_config', 'tools/ida')
    parent = json.loads(parent_path.read_text(encoding='utf-8-sig'))
    if (parent.get('image') == profile.get('image') or
            parent.get('gp_evidence', {}).get('source') not in
            ('runtime_initializer', 'entry_runtime_initializer')):
        raise ValueError('Named loader requires a distinct direct initializer parent')
    result = startup.validate_gp_config(root, parent)
    if profile.get('gp') != result['gp']:
        raise ValueError('Named overlay GP differs from parent initializer')
    parent_raw_path = _bound(root, evidence, 'parent_original_path')
    loads = parent.get('loads', [])
    if len(loads) != 1 or _owned(root, loads[0].get('path')) != parent_raw_path:
        raise ValueError('Named loader parent original differs from load')
    load = loads[0]
    parent_raw = parent_raw_path.read_bytes()[load.get('offset', 0):]
    parent_base = _integer(load.get('base'), 'parent base')

    def data(address, size):
        _integer(address, 'parent address')
        if type(size) is not int or size <= 0:
            raise ValueError('Invalid original byte span')
        offset = address - parent_base
        if offset < 0 or offset + size > len(parent_raw):
            raise ValueError('Named loader evidence escapes original')
        return parent_raw[offset:offset + size]

    def word(address):
        if address % 4:
            raise ValueError('Unaligned original instruction')
        return int.from_bytes(data(address, 4), 'little')

    receipt_path = _bound(root, evidence, 'parent_acceptance_receipt', 'status/ida/accepted')
    receipt = json.loads(receipt_path.read_text(encoding='utf-8-sig'))
    rows = [row for row in receipt.get('images', []) if row.get('image') == parent['image']]
    if receipt.get('version') != 1 or len(rows) != 1:
        raise ValueError('Missing unique accepted named loader parent')
    accepted = rows[0]
    if (_owned(root, accepted.get('config')) != parent_path or
            accepted.get('config_sha256') != _digest(parent_path)):
        raise ValueError('Named loader parent profile is not accepted')
    image_root = (root / receipt.get('destination', '') / parent['image']).resolve()
    if not image_root.is_relative_to(root) or not accepted.get('files'):
        raise ValueError('Invalid accepted named loader artifact root')
    names = set()
    for item in accepted['files']:
        artifact = (image_root / item['path']).resolve()
        if (item['path'] in names or not artifact.is_relative_to(image_root) or
                not artifact.is_file() or _digest(artifact) != item.get('sha256')):
            raise ValueError('Stale or duplicate accepted named loader artifact')
        names.add(item['path'])
    if not {'functions.json', 'export-report.json'} <= names:
        raise ValueError('Missing accepted named loader metadata')
    functions = json.loads((image_root / 'functions.json').read_text(encoding='utf-8-sig'))
    by_entry = {row['address']: row for row in functions}
    if len(by_entry) != len(functions):
        raise ValueError('Duplicate accepted parent function')

    # Scan every declared text word, including gaps outside discovered functions
    initializer = result['initializer']['site']
    expected_writers = {initializer: word(initializer), initializer + 4: word(initializer + 4)}
    writers = {}
    ranges = parent.get('code_ranges', [])
    if not ranges:
        raise ValueError('Missing parent text partition')
    previous_end = 0
    for start, end in sorted(ranges):
        if start % 4 or end % 4 or start >= end or start < previous_end:
            raise ValueError('Invalid parent text partition')
        data(start, end - start)
        previous_end = end
        for site in range(start, end, 4):
            value = word(site)
            if _destination(value) == 28:
                writers[site] = value
    if writers != expected_writers:
        raise ValueError('Parent text contains another GP writer')

    review_path = _bound(root, evidence, 'loader_review', 'status')
    review = json.loads(review_path.read_text(encoding='utf-8-sig'))
    if (review.get('schema') != 1 or review.get('source') != source or
            review.get('reviewed_complete') is not True or review.get('runtime_observed') is not False or
            review.get('parent_image') != parent['image'] or review.get('gp') != profile['gp']):
        raise ValueError('Missing complete named loader machine review')
    semantics = review.get('semantic_contract', {})
    required = {'filename_forwarding', 'size_read_copy', 'completion_before_dispatch',
                'copy_destination', 'callee_preserved_gp', 'code_partition'}
    if (set(semantics) != required or
            any(not isinstance(value, str) or not value.strip() for value in semantics.values())):
        raise ValueError('Incomplete named loader semantic contract')

    def function(binding):
        address = _integer(binding.get('address'), 'reviewed function')
        original = by_entry.get(address)
        if (not original or original['sha256'] != binding.get('sha256') or
                original['chunks'] != binding.get('chunks')):
            raise ValueError('Named loader function is not an exact accepted identity')
        body = b''.join(data(a, z - a) for a, z in original['chunks'])
        if len(body) != original['size'] or hashlib.sha256(body).hexdigest() != original['sha256']:
            raise ValueError('Accepted named loader body differs from original')
        return original

    loader = function(review['loader'])
    caller = function(review['caller'])
    start = loader['address']
    if loader['chunks'] != [[start, start + 0x78]]:
        raise ValueError('Named sized-copy loader requires the complete reviewed form')
    route = review['route']
    route_start, route_end = route['start'], route['end']
    if (not any(a <= route_start < route_end <= z for a, z in caller['chunks']) or
            hashlib.sha256(data(route_start, route_end - route_start)).hexdigest() != route['sha256']):
        raise ValueError('Named loader route is not byte-bound to its caller')

    def call(site, target):
        value = word(site)
        if value >> 26 != 3 or (((site + 4) & 0xf0000000) | ((value & 0x3ffffff) << 2)) != target:
            raise ValueError('Named loader JAL differs from reviewed target')

    # These words establish filename, returned size, temporary buffer and copy ABI
    fixed = {8: 0x00808021, 0x1c: 0x02002021, 0x20: 0x00408821,
             0x28: 0x02202021, 0x2c: 0x02002021, 0x30: 0x00408021,
             0x38: 0x02002821, 0x3c: 0x02002821, 0x4c: 0x02203021,
             0x54: 0x02002021, 0x5c: 0, 0: 0x27bdffe0,
             4: 0xafb00010, 0xc: 0xafbf0018, 0x14: 0xafb10014,
             0x60: 0x8fbf0018, 0x64: 0x8fb10014, 0x68: 0x8fb00010,
             0x6c: 0x27bd0020, 0x70: 0x03e00008, 0x74: 0}
    if any(word(start + offset) != value for offset, value in fixed.items()):
        raise ValueError('Named loader argument, frame or delay instruction differs')
    offsets = {'prepare': 0x10, 'size': 0x18, 'allocate': 0x24,
               'read': 0x34, 'copy': 0x48, 'release': 0x50, 'sweep': 0x58}
    if set(review['callees']) != set(offsets):
        raise ValueError('Missing named loader callee roles')
    for role, offset in offsets.items():
        callee = function(review['callees'][role])
        call(start + offset, callee['address'])
        if role in ('prepare', 'copy'):
            address = callee['address']
            service = 0x44 if role == 'prepare' else 0x2a
            expected = (0x240a00a0, 0x01400008, 0x24090000 | service)
            if (callee['chunks'] != [[address, address + 12]] or
                    tuple(word(address + n * 4) for n in range(3)) != expected):
                raise ValueError('Named loader BIOS cache/copy ABI differs')
    first, second = word(start + 0x40), word(start + 0x44)
    if first >> 16 != 0x3c04 or second >> 16 != 0x8c84:
        raise ValueError('Named loader destination is not a pointer load')
    pointer = ((first & 0xffff) << 16) + ((second & 0xffff) - (0x10000 if second & 0x8000 else 0))
    if pointer != review['destination_pointer']:
        raise ValueError('Named loader destination pointer differs')

    overlay = _bound(root, evidence, 'overlay_original_path')
    overlay_raw = overlay.read_bytes()
    overlay_loads = profile.get('loads', [])
    if (len(overlay_loads) != 1 or _owned(root, overlay_loads[0].get('path')) != overlay or
            overlay_loads[0].get('offset', 0) != 0):
        raise ValueError('Named overlay requires one exact raw load')
    base = _integer(overlay_loads[0].get('base'), 'overlay base')
    end = base + len(overlay_raw)
    if (base % 4 or not 0x80000000 <= base < end <= 0x80200000 or
            word(pointer) != base or review.get('overlay_sha256') != _digest(overlay)):
        raise ValueError('Named overlay load identity differs')
    segments = profile.get('segments', [])
    cursor = base
    for segment in sorted(segments, key=lambda row: row['start']):
        a, z = segment['start'], segment['end']
        if (type(a) is not int or type(z) is not int or a != cursor or a % 4 or
                (segment.get('class') == 'CODE' and z % 4) or
                not a < z <= end or segment.get('class') not in ('CODE', 'DATA')):
            raise ValueError('Named overlay segments do not partition its raw bytes')
        cursor = z
    if cursor != end:
        raise ValueError('Named overlay segments omit original bytes')
    noncode = {}
    for candidate in review.get('noncode_gp_candidates', []):
        address, value = candidate.get('address'), candidate.get('word')
        if (type(address) is not int or address % 4 or address in noncode or
                type(value) is not int or not 0 <= value <= 0xffffffff or
                not isinstance(candidate.get('reason'), str) or not candidate['reason'].strip() or
                not any(row['class'] == 'DATA' and row['start'] <= address < address + 4 <= row['end']
                        for row in segments)):
            raise ValueError('Invalid explicit DATA GP candidate classification')
        noncode[address] = value
    classified = {}
    for offset in range(0, len(overlay_raw) - 3, 4):
        value = int.from_bytes(overlay_raw[offset:offset + 4], 'little')
        if _destination(value) == 28:
            address = base + offset
            if noncode.get(address) != value:
                raise ValueError('Raw named overlay contains a possible GP writer')
            classified[address] = value
    if classified != noncode:
        raise ValueError('Explicit DATA GP candidates differ from original words')
    load_site = review['load_site']
    entry = profile.get('entry')
    call(load_site, start)
    if resource_loader:
        # The reviewed case advances one script word after its indexed name load
        if not route_start <= load_site - 0x20 < load_site + 16 <= route_end:
            raise ValueError('Resource loader case escapes reviewed caller route')
        selector = review.get('resource_selector', {})
        index, table, record = (selector.get(key) for key in ('index', 'name_table', 'record'))
        count, loop = selector.get('name_count'), selector.get('script_loop')
        if (type(table) is not int or table % 4 or type(count) is not int or
                not 0 < count <= 256 or type(loop) is not int or loop % 4 or
                not route_start <= loop < route_end):
            raise ValueError('Invalid resource name table or script continuation')
        expected_case = (0x1622000b, 0x02209821, 0x8e420000, 0,
                         0x00021080, 0x3c010000 | (((table + 0x8000) >> 16) & 0xffff),
                         0x00220821, 0x8c240000 | (table & 0xffff))
        if tuple(word(load_site - 0x20 + n * 4) for n in range(8)) != expected_case:
            raise ValueError('Resource overlay index/name lookup differs from original')
        if (word(load_site + 4) != 0x26520004 or
                word(load_site + 8) != (0x08000000 | ((loop >> 2) & 0x3ffffff)) or
                word(load_site + 12) != 0):
            raise ValueError('Resource overlay script continuation differs from original')
        if (type(index) is not int or not 0 <= index < count or
                type(record) is not int or record % 4 or
                word(record) != 0xfffffff7 or word(record + 4) != index):
            raise ValueError('Resource overlay selector differs from its original record')
        script = selector.get('script', {})
        script_start, script_end = script.get('start'), script.get('end')
        if (type(script_start) is not int or type(script_end) is not int or
                script_start % 4 or script_end % 4 or
                not script_start <= record < record + 8 <= script_end or
                hashlib.sha256(data(script_start, script_end - script_start)).hexdigest() != script.get('sha256')):
            raise ValueError('Resource selector has no exact bounded script')
        cursor, selected, terminated = script_start, False, False
        widths = {-1: 1, -2: 2, -3: 2, -4: 2, -5: 2,
                  -6: 6, -7: 1, -8: 7, -9: 2}
        while cursor < script_end:
            opcode = word(cursor)
            opcode = opcode if opcode < 0x80000000 else opcode - 0x100000000
            width = widths.get(opcode, 2 if opcode >= 0 else 0)
            if not width or cursor + width * 4 > script_end:
                raise ValueError('Invalid resource script command extent')
            selected |= cursor == record and opcode == -9
            cursor += width * 4
            if opcode == -1:
                terminated = cursor == script_end
                break
        if not selected or not terminated:
            raise ValueError('Overlay selector is not an active bounded script command')
        filename_address = word(table + index * 4)
    else:
        dispatch_site = review['dispatch_site']
        if not route_start <= load_site - 8 < load_site + 8 <= dispatch_site < dispatch_site + 8 <= route_end:
            raise ValueError('Named load and dispatch escape ordered caller route')
        call(dispatch_site, entry)
        if word(load_site + 4) != 0:
            raise ValueError('Named caller changes filename in the call delay')
        first, second = word(load_site - 8), word(load_site - 4)
        if first >> 16 != 0x3c04 or second >> 16 != 0x2484:
            raise ValueError('Named filename lacks its adjacent LUI/ADDIU pair')
        filename_address = ((first & 0xffff) << 16) + ((second & 0xffff) - (0x10000 if second & 0x8000 else 0))
    literal = review.get('filename')
    if not isinstance(literal, str) or not literal or '\0' in literal:
        raise ValueError('Invalid original filename')
    if data(filename_address, len(literal.encode('ascii')) + 1) != literal.encode('ascii') + b'\0':
        raise ValueError('Named filename differs from original')
    asset_root = (root / review['asset_root']).resolve()
    asset = (asset_root / literal.replace('\\', '/')).resolve()
    if not asset_root.is_relative_to(root) or not asset.is_relative_to(asset_root) or asset != overlay:
        raise ValueError('Named literal selects another original asset')
    seeds, code_ranges = profile.get('seeds'), profile.get('code_ranges')
    if (not isinstance(seeds, list) or not seeds or len(set(seeds)) != len(seeds) or
            entry not in seeds or review.get('seeds') != seeds or review.get('code_ranges') != code_ranges):
        raise ValueError('Named overlay reviewed code inventory differs')
    if not isinstance(code_ranges, list) or not code_ranges:
        raise ValueError('Missing named overlay code partition')
    if code_ranges != [[row['start'], row['end']] for row in segments if row['class'] == 'CODE']:
        raise ValueError('Named overlay code ranges differ from its reviewed segments')
    for a, z in code_ranges:
        if type(a) is not int or type(z) is not int or a % 4 or z % 4 or not base <= a < z <= end:
            raise ValueError('Named overlay code partition escapes raw load')
    if any(type(seed) is not int or seed % 4 or not any(a <= seed < z for a, z in code_ranges) for seed in seeds):
        raise ValueError('Named overlay seed escapes code partition')
    return {'gp': profile['gp'], 'initializer': result['initializer'],
            'inherited_from': parent['image'], 'static_entries': seeds, 'observed_entries': [],
            'loader_review_sha256': _digest(review_path), 'parent_gp_writers': writers}
