"""Bind audited byte-identical original functions to one explicitly declared C body"""
import hashlib
from functools import lru_cache
import json
import re
import sqlite3


def callback_frame_contract(instructions, chunks):
    """recognize a single balanced native-callback frame without observing RA"""
    if len(chunks) != 1 or len(instructions) < 6:
        raise ValueError('Callback relocation requires one complete frame')
    words = [word for _, word in instructions]
    first, last = words[0], words[-1]
    immediate = (first & 65535) - (65536 if first & 32768 else 0)
    if (first >> 16 != 0x27bd or immediate >= 0 or immediate % 8 or
            last != (0x27bd0000 | (-immediate)) or words[-2] != 0x03e00008):
        raise ValueError('Callback relocation requires balanced stack entry/return')
    saves = [n for n, word in enumerate(words) if word >> 16 == 0xafbf]
    loads = [n for n, word in enumerate(words) if word >> 16 == 0x8fbf]
    if (len(saves) != 1 or len(loads) != 1 or saves[0] >= loads[0] or
            words[saves[0]] & 65535 != words[loads[0]] & 65535 or
            not 0 <= (words[saves[0]] & 65535) <= -immediate - 4):
        raise ValueError('Callback relocation requires one private RA spill slot')
    control = []
    callbacks = []
    for n, word in enumerate(words):
        op, rs, rt, rd, fn = word >> 26, word >> 21 & 31, word >> 16 & 31, word >> 11 & 31, word & 63
        if op == 0 and fn == 8 and n != len(words) - 2:
            raise ValueError('Callback relocation cannot return before its common epilogue')
        if op == 0 and fn == 9:
            if rd != 31 or rs in (0, 28, 29, 31) or word & 0x7c0 or rt or n + 1 >= len(words):
                raise ValueError('Callback relocation requires an ordinary JALR')
            callbacks.append(n)
        if op in (1, 2, 3, 4, 5, 6, 7) or op in (16, 17, 18) and rs == 8 or op == 0 and fn in (8, 9):
            if n != len(words) - 2:
                control.append(n)
        writes_sp = (op in (8, 9, 10, 11, 12, 13, 14, 15, 32, 33, 34, 35, 36, 37, 38) and rt == 29 or
                     op == 0 and fn not in (8, 12, 13, 17, 19, 24, 25, 26, 27) and rd == 29 or
                     op in (16, 17, 18) and rs in (0, 2) and rt == 29)
        if writes_sp and n not in (0, len(words) - 1):
            raise ValueError('Callback relocation cannot mutate its frame')
    if not callbacks or not control or not saves[0] < min(control) or not max(control) < loads[0]:
        raise ValueError('Callback relocation requires a dominating save and common restore')
    return {instructions[n][0] for n in saves + loads}, {instructions[n][0] for n in callbacks}, saves[0], loads[0]


def direct_call_frame_contract(instructions, chunks):
    """require one private balanced frame around identical direct leaf calls"""
    words = [word for _, word in instructions]
    if len(chunks) != 1 or len(words) < 6:
        raise ValueError('Direct-call relocation requires one complete frame')
    size = 0x10000 - (words[0] & 65535)
    if words[0] >> 16 != 0x27bd or not 0 < size <= 32768 or size % 8:
        raise ValueError('Direct-call relocation requires a fixed stack frame')
    end = len(words) - 1 if words[-1] == (0x27bd0000 | size) else len(words) - 3
    if words[-2] != 0x03e00008 or words[end] != (0x27bd0000 | size) or (end == len(words)-3 and words[-1] != 0):
        raise ValueError('Direct-call relocation requires a balanced common return')
    saves = [n for n, word in enumerate(words) if word >> 16 == 0xafbf]
    loads = [n for n, word in enumerate(words) if word >> 16 == 0x8fbf]
    if len(saves) != 1 or len(loads) != 1 or not 0 < saves[0] < loads[0] < end:
        raise ValueError('Direct-call relocation requires a private RA spill')
    slot = words[saves[0]] & 65535
    if slot != words[loads[0]] & 65535 or slot % 4 or slot > size-4:
        raise ValueError('Direct-call relocation requires matching private RA slots')
    controls = []
    for n, word in enumerate(words):
        op, rs, rt, rd, fn = word >> 26, word >> 21 & 31, word >> 16 & 31, word >> 11 & 31, word & 63
        if op not in (0, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15, 32, 33, 35, 36, 37, 40, 41, 43):
            raise ValueError('Direct-call relocation cannot use opaque control effects')
        if op == 0 and fn not in (0, 2, 3, 4, 6, 7, 8, 16, 18, 24, 25, 26, 27, 33, 35, 36, 37, 38, 39, 42, 43):
            raise ValueError('Direct-call relocation uses unsupported integer control')
        if op == 0 and fn == 8 and n != len(words)-2:
            raise ValueError('Direct-call relocation requires its common return')
        registers = (rs, rt, rd) if op == 0 else (rs, rt) if op not in (2, 3) else ()
        if 29 in registers and n not in (0, end):
            if op not in (35, 43) or rs != 29 or rt == 29 or (word & 65535) >= size or word & 3:
                raise ValueError('Direct-call relocation cannot expose or change its stack')
            if (word & 65535) == slot and n not in (saves[0], loads[0]):
                raise ValueError('Direct-call relocation cannot alias its RA slot')
        if op in (1, 2, 3, 4, 5, 6, 7):
            controls.append(n)
    if not any(words[n] >> 26 == 3 for n in controls) or not saves[0] < min(controls) or not max(controls) < loads[0]:
        raise ValueError('Direct-call relocation requires guarded direct calls')
    for n in controls:
        delay = words[n+1]
        if delay >> 26 in (1, 2, 3, 4, 5, 6, 7) or delay >> 26 == 0 and delay & 63 in (8, 9):
            raise ValueError('Direct-call relocation cannot transfer in a delay slot')
    return {instructions[n][0] for n in saves + loads}, saves[0], loads[0]


def direct_leaf_contract(instructions, chunks, entry):
    """reject leaf targets that can expose their incoming return address or stack"""
    local_jump_shape(instructions, chunks, entry)
    if len(chunks) != 1 or chunks[0][0] != entry or len(instructions) < 2 or instructions[0][0] != entry or instructions[-2][1] != 0x03e00008 or instructions[-1][1] != 0:
        raise ValueError('Direct target requires a leaf return and NOP delay')
    for n, (_, word) in enumerate(instructions):
        op, rs, rt, rd, fn = word >> 26, word >> 21 & 31, word >> 16 & 31, word >> 11 & 31, word & 63
        if n == len(instructions)-2:
            continue
        if op not in (0, 1, 2, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15, 32, 33, 35, 36, 37, 40, 41, 43):
            raise ValueError('Direct target uses an unsupported leaf instruction')
        if op == 0 and fn not in (0, 2, 3, 4, 6, 7, 16, 18, 24, 25, 26, 27, 33, 35, 36, 37, 38, 39, 42, 43):
            raise ValueError('Direct target uses unsupported leaf control')
        registers = (rs, rt, rd) if op == 0 else (rs, rt) if op != 2 else ()
        if 29 in registers or 31 in registers:
            raise ValueError('Direct target cannot observe SP or RA')
        if op in (1, 2, 4, 5, 6, 7):
            delay = instructions[n+1][1]
            if delay >> 26 in (1, 2, 3, 4, 5, 6, 7) or delay >> 26 == 0 and delay & 63 in (8, 9):
                raise ValueError('Direct target cannot transfer in a delay slot')


def local_jump_shape(instructions, chunks, entry, *, allow_callback_frame=False, direct_calls=None):
    """Retain every word except the destination bits of internal non-linking jumps"""
    addresses = {address: index for index, (address, word) in enumerate(instructions)}
    expected = [address for start, end in chunks for address in range(start, end, 4)]
    if not instructions or sorted(addresses) != expected or len(addresses) != len(instructions):
        raise ValueError('Relocated body requires complete aligned instruction coverage')
    values = dict(instructions)
    for start, end in chunks:
        previous = values.get(end-8, 0)
        if previous >> 26 != 2 and not (previous >> 26 == 0 and previous & 63 == 8 and previous >> 21 & 31 == 31):
            raise ValueError('Relocated body cannot fall through a chunk boundary')
    ra_spills, callback_sites, saved_index, restore_index = set(), set(), None, None
    if allow_callback_frame:
        ra_spills, callback_sites, saved_index, restore_index = callback_frame_contract(instructions, chunks)
    if direct_calls is not None:
        if allow_callback_frame or not direct_calls:
            raise ValueError('Direct-call relocation requires its separate explicit contract')
        if chunks[0][0] != entry or instructions[0][0] != entry:
            raise ValueError('Direct-call relocation requires its complete entry frame')
        ra_spills, saved_index, restore_index = direct_call_frame_contract(instructions, chunks)
        actual = {site for site, word in instructions if word >> 26 == 3}
        if actual != set(direct_calls):
            raise ValueError('Direct-call relocation callsite set differs')
    guarded_frame = allow_callback_frame or direct_calls is not None
    shape = []
    for address, word in instructions:
        op, rs, rt, rd, fn = word >> 26, word >> 21 & 31, word >> 16 & 31, word >> 11 & 31, word & 63
        if op in (2, 3):
            target = ((address + 4) & 0xf0000000) | ((word & 0x3ffffff) << 2)
            if op == 3 and direct_calls is not None and direct_calls.get(address) == target:
                shape.append(word)
                continue
            if op != 2 or target not in addresses or address + 4 not in addresses:
                raise ValueError('Relocated body cannot call or jump outside its own instructions')
            if guarded_frame and (addresses[target] <= saved_index or addresses[target] > restore_index):
                raise ValueError('Callback relocation cannot bypass its frame guards')
            shape.append(('local_jump', addresses[target]))
            continue
        if address in callback_sites:
            shape.append(word)
            continue
        if op == 0 and fn in (8, 9) and not (fn == 8 and rs == 31):
            raise ValueError('Relocated body cannot dispatch indirectly or link')
        if op == 0 and fn == 8 and address + 4 not in addresses:
            raise ValueError('Relocated return lacks its delay slot')
        if op == 1 and rt in (16, 17):
            raise ValueError('Relocated body cannot link through REGIMM')
        if not (op == 0 and fn == 8 and rs == 31):
            if op == 0 and (rs == 31 or rt == 31 or rd == 31) or op not in (0, 2, 3, 16, 17, 18) and (rs == 31 or rt == 31):
                if address not in ra_spills:
                    raise ValueError('Relocated body cannot observe or repurpose RA')
        if op in (1, 4, 5, 6, 7) or op in (16, 17, 18) and rs == 8:
            immediate = (word & 65535) - (65536 if word & 32768 else 0)
            target = (address + 4 + immediate * 4) & 0xffffffff
            if target not in addresses or address + 4 not in addresses:
                raise ValueError('Relocated conditional branch leaves its body')
            if guarded_frame and (addresses[target] <= saved_index or addresses[target] > restore_index):
                raise ValueError('Callback relocation cannot bypass its frame guards')
        if op == 0 and (rs == 28 or rt == 28 or rd == 28) or op not in (0, 2, 3) and (rs == 28 or rt == 28):
            raise ValueError('Cross-image local-jump reuse cannot depend on GP')
        shape.append(word)
    return [[start-entry, end-entry] for start, end in chunks], shape


def direct_leaf_targets(root, db, group):
    """bind each common direct callee to its complete current original bytes"""
    images = {member['image'] for member in group['occurrences']}
    calls = group.get('direct_calls', [])
    if len(images) != 1 or not calls or not group.get('direct_call_abi_review', '').strip():
        raise ValueError('Direct-call relocation requires one image and explicit leaf ABI review')
    image = next(iter(images))
    im = db.execute('SELECT * FROM images WHERE id=?', (image,)).fetchone()
    raw = (root / im['source']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != im['sha256']:
        raise ValueError('Changed direct-call source image')
    result = {}
    for call in calls:
        index, target = call['instruction_index'], call['target']
        if type(index) is not int or index < 0 or index in result or type(target) is not int or target < 0 or target > 0xffffffff or target % 4:
            raise ValueError('Invalid or duplicate direct-call instruction index')
        identity = image, target
        function = db.execute('SELECT * FROM functions WHERE image=? AND address=?', identity).fetchone()
        if function is None or function['sha256'] != call['original_sha256']:
            raise ValueError('Changed direct-call target identity')
        chunks = [(row[0], row[1]) for row in db.execute('SELECT start,end FROM chunks WHERE image=? AND function=? ORDER BY start', identity)]
        words = [(row[0], int(row[1], 16)) for row in db.execute('SELECT address,word FROM instructions WHERE image=? AND function=? ORDER BY address', identity)]
        payload = b''.join(raw[start-im['base']+im['file_offset']:end-im['base']+im['file_offset']] for start, end in chunks)
        if hashlib.sha256(payload).hexdigest() != function['sha256']:
            raise ValueError('Changed direct-call target bytes')
        for site, word in words:
            offset = site-im['base']+im['file_offset']
            if offset < 0 or raw[offset:offset+4] != word.to_bytes(4, 'little'):
                raise ValueError('Changed direct-call target instruction')
        direct_leaf_contract(words, chunks, target)
        result[index] = target
    return result


def relocated_origins(root, config, row, image, address, original):
    certificate = bound(root, row['relocated_bodies'])
    if certificate.get('schema') != 'xport-local-jump-origins-v1':
        raise ValueError('Unsupported local-jump origin certificate')
    groups = [group for group in certificate['groups'] if group['id'] == row['relocated_group']]
    if len(groups) != 1:
        raise ValueError('Missing local-jump origin group')
    group = groups[0]
    kind = group.get('kind', 'local_jump')
    if kind not in ('local_jump', 'local_jump_callback_frame', 'local_jump_direct_leaf_frame'):
        raise ValueError('Unsupported local-jump relocation kind')
    if kind == 'local_jump_callback_frame' and not group.get('callback_abi_review', '').strip():
        raise ValueError('Callback frame relocation requires its explicit native ABI review')
    declared = {(member['image'], member['address']) for member in row['origins']}
    members = {(member['image'], member['address']) for member in group['occurrences']}
    if len(members) != len(group['occurrences']) or declared != members or (image, address) not in members:
        raise ValueError('Local-jump origin set differs')
    path = (root / config.get('paths', {}).get('analysis_database', 'status/analysis.sqlite')).resolve()
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        from project_context import current_library_classification
        libraries = current_library_classification(root, config, db)
        direct_targets = direct_leaf_targets(root, db, group) if kind == 'local_jump_direct_leaf_frame' else None
        common = None
        for member in group['occurrences']:
            identity = member['image'], member['address']
            function = db.execute('SELECT * FROM functions WHERE image=? AND address=?', identity).fetchone()
            if identity in libraries or function is None or function['sha256'] != member['original_sha256']:
                raise ValueError('Changed local-jump original or SDK boundary')
            if identity == (image, address) and original['sha256'] != function['sha256']:
                raise ValueError('Local-jump requested original hash differs')
            im = db.execute('SELECT * FROM images WHERE id=?', (identity[0],)).fetchone()
            raw = (root / im['source']).read_bytes()
            if hashlib.sha256(raw).hexdigest() != im['sha256']:
                raise ValueError('Changed local-jump source image')
            chunks = [(r[0], r[1]) for r in db.execute('SELECT start,end FROM chunks WHERE image=? AND function=? ORDER BY start', identity)]
            words = [(r[0], int(r[1], 16)) for r in db.execute('SELECT address,word FROM instructions WHERE image=? AND function=? ORDER BY address', identity)]
            payload = b''.join(raw[start-im['base']+im['file_offset']:end-im['base']+im['file_offset']] for start, end in chunks)
            if hashlib.sha256(payload).hexdigest() != function['sha256']:
                raise ValueError('Changed local-jump original bytes')
            for site, word in words:
                offset = site-im['base']+im['file_offset']
                if offset < 0 or raw[offset:offset+4] != word.to_bytes(4, 'little'):
                    raise ValueError('Changed local-jump indexed instruction')
            if direct_targets is not None and any(index >= len(words) for index in direct_targets):
                raise ValueError('Direct-call instruction index leaves its owner')
            shape = local_jump_shape(words, chunks, identity[1],
                                     allow_callback_frame=kind == 'local_jump_callback_frame',
                                     direct_calls={words[index][0]: target for index, target in direct_targets.items()}
                                     if direct_targets is not None else None)
            if common is None:
                common = shape
            elif common != shape:
                raise ValueError('Local-jump reuse differs beyond internal non-linking jump relocation')
    finally:
        db.close()
    return certificate


@lru_cache(maxsize=8)
def _decoded_bound(data):
    """reuse parsing only after the current bytes pass their full hash check"""
    return json.loads(data.decode('utf-8-sig'))


def bound(root, reference):
    path = (root / reference['path']).resolve()
    if not path.is_relative_to(root):
        raise ValueError('Shared original binding evidence changed')
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != reference['sha256']:
        raise ValueError('Shared original binding evidence changed')
    return _decoded_bound(data)


def prefix_origins(root, config, row, image, address, original):
    """bind reviewed prefix tails and whole entries from one physical code span"""
    from function_entry_bindings import reviewed_entries
    from project_context import current_library_classification
    entries = reviewed_entries(root, config)
    identities = {(member['image'], member['address']) for member in row['origins']}
    if (image, address) not in identities:
        raise ValueError('Requested prefix origin is not declared')
    path = (root / config.get('paths', {}).get('analysis_database', 'status/analysis.sqlite')).resolve()
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    common, prefixes, whole = None, 0, 0
    try:
        libraries = current_library_classification(root, config, db)
        for member in row['origins']:
            identity = member['image'], member['address']
            function = db.execute('SELECT * FROM functions WHERE image=? AND address=?', identity).fetchone()
            if identity in libraries or function is None or function['sha256'] != member['original_sha256']:
                raise ValueError('Changed prefix original or SDK boundary')
            if identity == (image, address) and function['sha256'] != original['sha256']:
                raise ValueError('Requested prefix original hash differs')
            chunks = [(r[0], r[1]) for r in db.execute('SELECT start,end FROM chunks WHERE image=? AND function=? ORDER BY start', identity)]
            if chunks != [(identity[1], function['end'])]:
                raise ValueError('Shared prefix origins require one contiguous code span')
            entry = entries.get(identity)
            if entry:
                if (entry.get('kind') != 'code_prefix' or entry['original_sha256'] != function['sha256'] or
                        entry['code_sha256'] != row['entry_code_sha256']):
                    raise ValueError('Shared prefix entry contract differs')
                native_entry = entry['native_entry']
                prefixes += 1
            else:
                if function['sha256'] != row['entry_code_sha256']:
                    raise ValueError('Whole shared entry differs from prefix code')
                native_entry = identity[1]
                whole += 1
            im = db.execute('SELECT * FROM images WHERE id=?', (identity[0],)).fetchone()
            if im is None:
                raise ValueError('Missing shared prefix source image')
            source = (root / im['source']).resolve()
            if not source.is_relative_to(root):
                raise ValueError('Shared prefix image leaves project')
            raw = source.read_bytes()
            if hashlib.sha256(raw).hexdigest() != im['sha256'] or entry and entry['image_sha256'] != im['sha256']:
                raise ValueError('Shared prefix image changed')
            start = identity[1] - im['base'] + im['file_offset']
            end = function['end'] - im['base'] + im['file_offset']
            first = native_entry - im['base'] + im['file_offset']
            if first < im['file_offset'] or first > start or end > len(raw):
                raise ValueError('Shared prefix code leaves mapped image')
            if (hashlib.sha256(raw[start:end]).hexdigest() != function['sha256'] or
                    hashlib.sha256(raw[first:end]).hexdigest() != row['entry_code_sha256']):
                raise ValueError('Shared prefix code bytes differ')
            layout = im['sha256'], im['base'], im['file_offset'], native_entry, end - first
            if common is not None and common != layout:
                raise ValueError('Shared prefix origins require the same physical code mapping')
            common = layout
        if not prefixes or not whole:
            raise ValueError('Shared prefix origins require reviewed tail and whole entry')
    finally:
        db.close()
    return {'native_entry': common[3]}


def binding(root, config, image, address, original, body):
    reference = config.get('analysis', {}).get('shared_function_origins')
    if not reference:
        return None
    document = bound(root, reference)
    if document.get('schema') not in ('xport-shared-function-origins-v1', 'xport-shared-function-origins-v2', 'xport-shared-function-origins-v3', 'xport-shared-function-origins-v4'):
        raise ValueError('Unsupported shared original binding schema')
    rows = [row for row in document['functions'] if row['source'] == body['path'] and row['symbol'] == body['name']]
    if not rows:
        return None
    if len(rows) != 1 or rows[0]['source_body_sha256'] != body['sha256'] or body['markers']:
        raise ValueError('Shared original C body changed or contains misleading runtime markers')
    row = rows[0]
    origins = {(member['image'], member['address']) for member in row['origins']}
    if len(origins) != len(row['origins']):
        raise ValueError('Duplicate shared original origins')
    entry_binding = {}
    if document['schema'] == 'xport-shared-function-origins-v4' and sum(
            key in row for key in ('byte_command_origins', 'entry_code_sha256', 'relocated_bodies', 'exact_bodies')) != 1:
        raise ValueError('Shared schema v4 requires one exclusive origin proof')
    if 'byte_command_origins' in row:
        if document['schema'] != 'xport-shared-function-origins-v4':
            raise ValueError('Byte-command origins require shared binding schema v4')
        certificate = bound(root, row['byte_command_origins'])
        if certificate.get('schema') != 'xport-byte-command-origins-v1':
            raise ValueError('Unsupported byte-command origin certificate')
        from byte_command_origins import validate_group
        members = validate_group(root, config, certificate['group'], (image, address))
        if origins != {(member['image'], member['address']) for member in members}:
            raise ValueError('Byte-command shared origin set differs')
        member = next(member for member in members if (member['image'], member['address']) == (image, address))
        if member['original_sha256'] != original['sha256']:
            raise ValueError('Byte-command requested original hash differs')
        entry_binding['native_arguments'] = member['native_arguments']
        origin_evidence = row['byte_command_origins']['path']
    elif 'entry_code_sha256' in row:
        if document['schema'] not in ('xport-shared-function-origins-v3', 'xport-shared-function-origins-v4') or 'relocated_bodies' in row or 'exact_bodies' in row:
            raise ValueError('Shared prefix origins require exclusive schema v3 proof')
        entry_binding = prefix_origins(root, config, row, image, address, original)
        origin_evidence = config['analysis']['reviewed_function_entries']
    elif 'relocated_bodies' in row:
        if document['schema'] not in ('xport-shared-function-origins-v2', 'xport-shared-function-origins-v4'):
            raise ValueError('Local-jump origins require shared binding schema v2')
        relocated_origins(root, config, row, image, address, original)
        origin_evidence = row['relocated_bodies']['path']
    else:
        exact = bound(root, row['exact_bodies'])
        units = [unit for unit in exact['units'] if unit['unit'] == row['exact_unit']]
        if len(units) != 1:
            raise ValueError('Missing exact original body unit')
        unit = units[0]
        members = {(member['image'], member['address']) for member in unit['occurrences']}
        if origins != members or any(member['reviewed_sdk_identity'] for member in unit['occurrences']):
            raise ValueError('Shared original origin set differs or includes a reviewed SDK boundary')
        if (image, address) not in origins or original['sha256'] != unit['original_sha256']:
            raise ValueError('Shared original identity/hash mismatch')
        origin_evidence = row['exact_bodies']['path']
    from marker_names import aliases
    names = aliases(root, config)
    source = (root / row['source']).read_text(encoding='utf-8-sig')[body['start']:body['end']]
    if 'native_arguments' in entry_binding:
        types = ['uint32'] * len(entry_binding['native_arguments'])
        if 'byte_command_origins' in row and certificate['group']['kind'] == 'ignored_eighth_argument_wrapper':
            types = ['sint32', 'uint32']
        result_type = ('void' if 'byte_command_origins' in row and
                       certificate['group']['kind'] == 'constant_zero_byte_store' else 'uint32')
        parameters = r'\s*,\s*'.join(type_name + r'\s+\w+' for type_name in types)
        if not re.match(r'\s*' + result_type + r'\s+' + re.escape(body['name']) +
                        r'\s*\(\s*' + parameters + r'\s*\)\s*\{', source):
            raise ValueError('Constant-leaf native ABI differs from decoded arguments/result')
    comments = re.findall(r'/\* [Oo]riginal occurrences\s*\n(.*?)\*/', source, re.S)
    if len(comments) != 1:
        raise ValueError('Shared body needs its complete original-occurrence comment')
    labels = re.findall(r'^\s*\*\s+([A-Za-z0-9_.-]+):0x([0-9A-Fa-f]{8})\s*$', comments[0], re.M)
    declared = {(names.get(label, label), int(value, 16)) for label, value in labels}
    if len(labels) != len(origins) or declared != origins:
        raise ValueError('Shared body origin comment is incomplete or contradictory')
    review = (root / row['review']['path']).resolve()
    if not review.is_relative_to(root) or hashlib.sha256(review.read_bytes()).hexdigest() != row['review']['sha256']:
        raise ValueError('Shared complete-body audit changed')
    return dict(entry_binding, evidence=[reference['path'], origin_evidence, row['review']['path']],
                shared_originals=len(origins))
