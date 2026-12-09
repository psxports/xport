"""Bind audited byte-identical original functions to one explicitly declared C body"""
import hashlib
from functools import lru_cache
import json
import re
import sqlite3


def local_jump_shape(instructions, chunks, entry):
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
    shape = []
    for address, word in instructions:
        op, rs, rt, rd, fn = word >> 26, word >> 21 & 31, word >> 16 & 31, word >> 11 & 31, word & 63
        if op in (2, 3):
            target = ((address + 4) & 0xf0000000) | ((word & 0x3ffffff) << 2)
            if op != 2 or target not in addresses or address + 4 not in addresses:
                raise ValueError('Relocated body cannot call or jump outside its own instructions')
            shape.append(('local_jump', addresses[target]))
            continue
        if op == 0 and fn in (8, 9) and not (fn == 8 and rs == 31):
            raise ValueError('Relocated body cannot dispatch indirectly or link')
        if op == 0 and fn == 8 and address + 4 not in addresses:
            raise ValueError('Relocated return lacks its delay slot')
        if op == 1 and rt in (16, 17):
            raise ValueError('Relocated body cannot link through REGIMM')
        if not (op == 0 and fn == 8 and rs == 31):
            if op == 0 and (rs == 31 or rt == 31 or rd == 31) or op not in (0, 2, 3, 16, 17, 18) and (rs == 31 or rt == 31):
                raise ValueError('Relocated body cannot observe or repurpose RA')
        if op in (1, 4, 5, 6, 7) or op in (16, 17, 18) and rs == 8:
            immediate = (word & 65535) - (65536 if word & 32768 else 0)
            target = (address + 4 + immediate * 4) & 0xffffffff
            if target not in addresses or address + 4 not in addresses:
                raise ValueError('Relocated conditional branch leaves its body')
        if op == 0 and (rs == 28 or rt == 28 or rd == 28) or op not in (0, 2, 3) and (rs == 28 or rt == 28):
            raise ValueError('Cross-image local-jump reuse cannot depend on GP')
        shape.append(word)
    return [[start-entry, end-entry] for start, end in chunks], shape


def relocated_origins(root, config, row, image, address, original):
    certificate = bound(root, row['relocated_bodies'])
    if certificate.get('schema') != 'xport-local-jump-origins-v1':
        raise ValueError('Unsupported local-jump origin certificate')
    groups = [group for group in certificate['groups'] if group['id'] == row['relocated_group']]
    if len(groups) != 1:
        raise ValueError('Missing local-jump origin group')
    group = groups[0]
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
            shape = local_jump_shape(words, chunks, identity[1])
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
    if document.get('schema') not in ('xport-shared-function-origins-v1', 'xport-shared-function-origins-v2', 'xport-shared-function-origins-v3'):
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
    if 'entry_code_sha256' in row:
        if document['schema'] != 'xport-shared-function-origins-v3' or 'relocated_bodies' in row or 'exact_bodies' in row:
            raise ValueError('Shared prefix origins require exclusive schema v3 proof')
        entry_binding = prefix_origins(root, config, row, image, address, original)
        origin_evidence = config['analysis']['reviewed_function_entries']
    elif 'relocated_bodies' in row:
        if document['schema'] != 'xport-shared-function-origins-v2':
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
