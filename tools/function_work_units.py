"""Group exact original bodies into decompilation tasks while retaining every image occurrence"""
from collections import defaultdict
import hashlib
import json
from pathlib import Path


def manifest_path(root, config):
    value = config.get('analysis', {}).get('function_work_unit_manifest',
                                          'status/decompilation-units.json')
    if not isinstance(value, str):
        raise ValueError('Invalid exact-body manifest path')
    path = (root / value).resolve()
    if not path.is_relative_to((root / 'status').resolve()) or path.suffix != '.json':
        raise ValueError('Exact-body manifest must remain under status')
    return path


def comparison_bodies(root, config, sources, originals):
    selected = config.get('analysis', {}).get('function_queue_ghidra_evidence')
    if not selected:
        return {}
    path = (root / selected['path']).resolve()
    if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest() != selected['sha256']:
        raise ValueError('Unique-body Ghidra evidence selection changed')
    document = json.loads(path.read_text(encoding='utf-8-sig'))
    if document.get('schema') != 'xport-work-unit-ghidra-evidence-v1':
        raise ValueError('Unsupported unique-body Ghidra evidence schema')
    result, seen = {}, set()
    bindings = [(False, item) for item in document['images']]
    bindings += [(True, item) for item in document.get('supplemental_images', [])]
    for supplemental, binding in bindings:
        image = binding['image']
        if (image not in sources or (supplemental and image not in seen)
                or (not supplemental and image in seen)):
            raise ValueError('Duplicate or foreign Ghidra image selection')
        seen.add(image)
        report_path, receipt_path = [(root / binding[key]).resolve() for key in ('report', 'receipt')]
        if (not report_path.is_relative_to(root) or not receipt_path.is_relative_to(root)
                or hashlib.sha256(report_path.read_bytes()).hexdigest() != binding['report_sha256']
                or hashlib.sha256(receipt_path.read_bytes()).hexdigest() != binding['receipt_sha256']):
            raise ValueError('Unique-body Ghidra report or acceptance receipt changed')
        receipt = json.loads(receipt_path.read_text(encoding='utf-8-sig'))
        accepted = [row for row in receipt.get('files', []) if row['path'] == 'export-report.json']
        if (receipt.get('image') != image or report_path != (root / receipt['destination'] / 'export-report.json').resolve()
                or len(accepted) != 1 or accepted[0]['sha256'] != binding['report_sha256']):
            raise ValueError('Unique-body Ghidra report is not accepted')
        report = json.loads(report_path.read_text(encoding='utf-8-sig'))
        raw, base, offset = sources[image]
        if report.get('image') != image or report.get('original_image_sha256') != hashlib.sha256(raw).hexdigest():
            raise ValueError('Unique-body Ghidra original image mismatch')
        for row in report['functions']:
            address = int(row['address'], 16)
            identity = (image, address)
            if identity in result or identity not in originals or row['original_function_sha256'] != originals[identity][0]:
                raise ValueError('Unique-body Ghidra original function mismatch')
            if sorted(row['original_chunks']) != [[address + a, address + z] for a, z in originals[identity][1]]:
                raise ValueError('Unique-body Ghidra IDA chunk inventory mismatch')
            if int(row['actual_gp'], 16) != originals[identity][2]:
                raise ValueError('Unique-body Ghidra actual GP mismatch')
            body = bytearray()
            for start, end in row.get('chunks', []):
                a, z = start - base + offset, end - base + offset
                if not offset <= a < z <= len(raw):
                    raise ValueError('Unique-body Ghidra chunk escapes original image')
                body.extend(raw[a:z])
            if body:
                sha = hashlib.sha256(body).hexdigest()
                if sha != row.get('ghidra_body_sha256'):
                    raise ValueError('Unique-body Ghidra body differs from original bytes')
                result[identity] = [sha, [[a - address, z - address] for a, z in row['chunks']]]
            elif row.get('error'):
                result[identity] = ['unavailable', image, address]
            else:
                raise ValueError('Missing independent body without explicit failure')
    if seen != set(sources) or set(result) != set(originals):
        raise ValueError('Independent Ghidra work-unit evidence is incomplete')
    return result


def populate(db, root, config):
    rows = db.execute('SELECT f.image,f.address,f.sha256,f.bytes,i.gp FROM functions f JOIN images i ON i.id=f.image ORDER BY f.image,f.address').fetchall()
    libraries = {(row[0], row[1]) for row in db.execute('SELECT image,address FROM library_classification')}
    chunks = defaultdict(list)
    for image, address, start, end in db.execute('SELECT image,function,start,end FROM chunks ORDER BY image,function,start'):
        chunks[(image, address)].append([start - address, end - address])
    sources = {}
    for image, source, original_sha, base, offset in db.execute('SELECT id,source,sha256,base,file_offset FROM images'):
        path = Path(source)
        path = path if path.is_absolute() else root / path
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != original_sha:
            raise ValueError('Exact-body grouping original image hash changed: ' + image)
        sources[image] = (raw, base, offset)
    comparisons = comparison_bodies(root, config, sources,
                                    {(image, address): (sha, chunks[(image, address)], gp) for image, address, sha, size, gp in rows})
    groups = defaultdict(list)
    for image, address, sha, size, gp in rows:
        layout = chunks[(image, address)]
        raw, base, offset = sources[image]
        complete = bytearray()
        for begin, end in layout:
            first, last = address + begin - base + offset, address + end - base + offset
            if not offset <= first < last <= len(raw):
                raise ValueError('Exact-body grouping chunk escapes original image')
            complete.extend(raw[first:last])
        chunk_sha = hashlib.sha256(complete).hexdigest()
        independent = comparisons.get((image, address))
        key = json.dumps([sha, chunk_sha, size, gp, layout, independent], separators=(',', ':'))
        groups[key].append({'image': image, 'address': address, 'sha256': sha, 'complete_chunk_sha256': chunk_sha, 'bytes': size, 'gp': gp, 'chunk_layout': layout, 'independent_ghidra_body': independent})
    db.executescript('''
    DROP VIEW IF EXISTS function_reuse;
    DROP VIEW IF EXISTS functions_by_size;
    DROP TABLE IF EXISTS function_work_unit_members;
    DROP TABLE IF EXISTS function_work_units;
    CREATE TABLE function_work_units(id TEXT PRIMARY KEY,representative_image TEXT NOT NULL,representative_address INTEGER NOT NULL,sha256 TEXT NOT NULL,bytes INTEGER NOT NULL,gp INTEGER NOT NULL,chunk_layout TEXT NOT NULL,member_count INTEGER NOT NULL,evidence TEXT NOT NULL,FOREIGN KEY(representative_image,representative_address) REFERENCES functions(image,address));
    CREATE TABLE function_work_unit_members(unit_id TEXT NOT NULL,image TEXT NOT NULL,address INTEGER NOT NULL,PRIMARY KEY(image,address),FOREIGN KEY(unit_id) REFERENCES function_work_units(id),FOREIGN KEY(image,address) REFERENCES functions(image,address));
    CREATE INDEX function_work_unit_group ON function_work_unit_members(unit_id,image,address);
    CREATE VIEW function_reuse AS SELECT a.image,a.address,b.image peer_image,b.address peer_address,u.id,'byte_identical_body' kind,0 size_delta,1 control_shape_equal,'["Image-specific callers, data and indirect dispatch remain separate; no implementation or SDK acceptance is transferred"]' risks,u.evidence FROM function_work_unit_members a JOIN function_work_unit_members b ON a.unit_id=b.unit_id AND (a.image!=b.image OR a.address!=b.address) JOIN function_work_units u ON u.id=a.unit_id;
    CREATE VIEW functions_by_size AS SELECT f.* FROM functions f ORDER BY f.bytes,f.image,f.address;
    ''')
    default = config.get('analysis', {}).get('default_image')
    inventory = []
    for key, members in groups.items():
        members.sort(key=lambda row: ((row['image'], row['address']) in libraries, row['image'] != default, row['image'], row['address']))
        representative = members[0]
        unit = 'BODY-' + hashlib.sha256(key.encode()).hexdigest()
        evidence = manifest_path(root, config).relative_to(root).as_posix()
        db.execute('INSERT INTO function_work_units VALUES(?,?,?,?,?,?,?,?,?)', (unit, representative['image'], representative['address'], representative['sha256'], representative['bytes'], representative['gp'], json.dumps(representative['chunk_layout']), len(members), evidence))
        db.executemany('INSERT INTO function_work_unit_members VALUES(?,?,?)', [(unit, row['image'], row['address']) for row in members])
        inventory.append({'unit': unit, 'representative': {'image': representative['image'], 'address': representative['address']}, 'original_sha256': representative['sha256'], 'complete_chunk_sha256': representative['complete_chunk_sha256'], 'bytes': representative['bytes'], 'gp': representative['gp'], 'chunk_layout': representative['chunk_layout'], 'independent_ghidra_body': representative['independent_ghidra_body'], 'occurrences': [{'image': row['image'], 'address': row['address'], 'reviewed_sdk_identity': (row['image'], row['address']) in libraries} for row in members]})
    inventory.sort(key=lambda row: (row['representative']['image'], row['representative']['address']))
    summary = {'version': 'exact-original-body-units-v1', 'functions': len(rows), 'work_units': len(groups), 'duplicate_occurrences': len(rows) - len(groups), 'independent_ghidra_bodies_checked': len(comparisons), 'grouping': 'Instruction bytes and complete original chunk bytes including embedded data, GP and relative chunk layout; selected independent Ghidra bodies must also agree; no immediate or NOP normalization', 'status_policy': 'Unique decompilation task templates only; every original image occurrence, SDK classification and source binding remains separate', 'scope': 'Grouping does not prove context-independent native reuse or transfer semantic completeness'}
    manifest_path(root, config).write_text(json.dumps({'schema': 'xport-decompilation-work-units-v1', 'summary': summary, 'units': inventory}, indent=2) + '\n')
    db.execute('INSERT OR REPLACE INTO metadata VALUES(?,?)', ('function_work_units', json.dumps(summary)))
    return summary


def validate(db, root, config):
    """reconstruct exact unit keys from current originals and independent body evidence"""
    rows = db.execute('SELECT f.image,f.address,f.sha256,f.bytes,i.gp FROM functions f JOIN images i ON i.id=f.image').fetchall()
    sources = {}
    for image, source, expected, base, offset in db.execute('SELECT id,source,sha256,base,file_offset FROM images'):
        path = Path(source)
        raw = (path if path.is_absolute() else root / path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('Work-unit original image changed')
        sources[image] = raw, base, offset
    layouts = defaultdict(list)
    for image, address, start, end in db.execute('SELECT image,function,start,end FROM chunks ORDER BY image,function,start'):
        layouts[image, address].append([start - address, end - address])
    comparisons = comparison_bodies(root, config, sources,
                                    {(im, ea): (sha, layouts[im, ea], gp) for im, ea, sha, size, gp in rows})
    expected_members = {}
    expected_counts = defaultdict(int)
    for image, address, sha, size, gp in rows:
        raw, base, offset = sources[image]
        body = bytearray()
        for begin, end in layouts[image, address]:
            a, z = address + begin - base + offset, address + end - base + offset
            if not offset <= a < z <= len(raw):
                raise ValueError('Work-unit chunk escapes original')
            body.extend(raw[a:z])
        chunk_sha = hashlib.sha256(body).hexdigest()
        key = json.dumps([sha, chunk_sha, size, gp, layouts[image, address], comparisons.get((image, address))], separators=(',', ':'))
        unit = 'BODY-' + hashlib.sha256(key.encode()).hexdigest()
        expected_members[image, address] = unit
        expected_counts[unit] += 1
    actual_members = {(im, ea): unit for unit, im, ea in db.execute('SELECT unit_id,image,address FROM function_work_unit_members')}
    if actual_members != expected_members:
        raise ValueError('Work-unit membership differs from original evidence')
    actual_counts = dict(db.execute('SELECT id,member_count FROM function_work_units'))
    if actual_counts != dict(expected_counts):
        raise ValueError('Work-unit counts differ from complete inventory')
    manifest = json.loads(manifest_path(root, config).read_text())
    saved = {(m['image'], m['address']): u['unit'] for u in manifest['units'] for m in u['occurrences']}
    if saved != expected_members or len(manifest['units']) != len(expected_counts):
        raise ValueError('Work-unit manifest differs from indexed evidence')
    if db.execute('PRAGMA foreign_key_check').fetchall():
        raise ValueError('Work-unit database foreign keys failed')
    result = dict(passed=True, mode='unique_exact_bodies', functions_checked=len(rows),
                  work_units_checked=len(expected_counts), independent_ghidra_bodies_checked=len(comparisons))
    (root / 'status/similarity-validation.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def queue_groups(db, originals):
    original_map = {(row['image'], row['address']): row for row in originals}
    membership = {(row['image'], row['address']): row['unit_id'] for row in db.execute('SELECT unit_id,image,address FROM function_work_unit_members')}
    if not set(original_map) <= set(membership):
        raise ValueError('Unique function queue is missing original occurrence bindings; rebuild analysis')
    groups = defaultdict(list)
    for identity, row in original_map.items():
        groups[membership[identity]].append(row)
    return groups
