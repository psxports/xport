"""Import verified operand templates while preserving original occurrence accounting"""
from collections import defaultdict
import hashlib
import json


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bound_document(root, reference):
    path = (root / reference['path']).resolve()
    if not path.is_relative_to(root) or digest(path) != reference['sha256']:
        raise ValueError('Operand-template evidence changed: ' + reference['path'])
    return json.loads(path.read_text(encoding='utf-8-sig'))


def selection(root, config):
    reference = config.get('analysis', {}).get('function_queue_templates')
    if not reference:
        raise ValueError('Operand-template queue needs a bound selection')
    document = bound_document(root, reference)
    if document.get('schema') != 'xport-operand-template-queue-v1' or document.get('tier') != 'scalar_constants':
        raise ValueError('Unsupported operand-template queue selection')
    return document


def populate(db, root, config):
    document = selection(root, config)
    inputs = document['inputs']
    report = bound_document(root, inputs['report'])
    verified = bound_document(root, inputs['verification'])
    plan = bound_document(root, inputs['plan'])
    exact = bound_document(root, inputs['exact_bodies'])
    families = bound_document(root, inputs['families'])
    if (verified['status'] != 'pass' or verified['report_sha256'] != inputs['report']['sha256']
            or plan['report_sha256'] != inputs['report']['sha256']
            or plan['verification_sha256'] != inputs['verification']['sha256']
            or report['inputs']['exact_body_manifest_sha256'] != inputs['exact_bodies']['sha256']):
        raise ValueError('Operand-template verification chain mismatch')
    for key in ('catalogue', 'variants'):
        reference = inputs[key]
        path = (root / reference['path']).resolve()
        if not path.is_relative_to(root) or digest(path) != reference['sha256']:
            raise ValueError('Operand substitution evidence changed')
    if (plan['catalogue']['sha256'] != inputs['catalogue']['sha256']
            or report['artifacts']['variants']['sha256'] != inputs['variants']['sha256']
            or report['artifacts']['scalar_constants']['sha256'] != inputs['families']['sha256']):
        raise ValueError('Operand-template source artifacts mismatch')
    catalogue = {}
    with (root / inputs['catalogue']['path']).open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            if row['id'] in catalogue:
                raise ValueError('Duplicate operand catalogue family')
            catalogue[row['id']] = row
    expected = {row['id']: set(row['exact_body_units']) for row in families['families']}
    exact_members = {(member['image'], member['address']): (row['unit'], row['original_sha256'])
                     for row in exact['units'] for member in row['occurrences']}
    current = {(image, address): (unit, sha) for image, address, unit, sha in db.execute(
        'SELECT f.image,f.address,m.unit_id,f.sha256 FROM functions f JOIN function_work_unit_members m ON m.image=f.image AND m.address=f.address')}
    if current != exact_members or len(current) != db.execute('SELECT count(*) FROM functions').fetchone()[0]:
        raise ValueError('Operand-template original/exact-body inventory changed')
    original_hashes = {row['image']: row['sha256'] for row in report['inputs']['originals']}
    for image, source, sha in db.execute('SELECT id,source,sha256 FROM images'):
        if original_hashes.get(image) != sha or digest(root / source) != sha:
            raise ValueError('Operand-template original image changed')
    if len(original_hashes) != db.execute('SELECT count(*) FROM images').fetchone()[0]:
        raise ValueError('Operand-template image selection changed')
    seen, unit_owners, entries = set(), {}, []
    for row in document['templates']:
        family = row['family']
        members = row['occurrences']
        cat = catalogue.get(family)
        if (cat is None or set(row['exact_body_units']) != expected.get(family)
                or row['representative'] != cat['representative']
                or set(row['exact_body_units']) != set(cat['exact_body_units'])):
            raise ValueError('Operand-template family differs from verified catalogue')
        cat_members = {(member['image'], member['address']): member['exact_body_unit'] for member in cat['occurrences']}
        if len(cat_members) != len(cat['occurrences']):
            raise ValueError('Duplicate function in operand catalogue')
        identities = {(member['image'], member['address']): member['exact_body_unit'] for member in members}
        if identities != cat_members or len(identities) != len(members):
            raise ValueError('Operand-template occurrence bindings changed')
        for identity, unit in identities.items():
            if identity in seen or current.get(identity, (None,))[0] != unit:
                raise ValueError('Duplicate or foreign operand-template occurrence')
            seen.add(identity)
        for unit in row['exact_body_units']:
            if unit in unit_owners:
                raise ValueError('Exact body assigned to multiple templates')
            unit_owners[unit] = row['id']
        if (row['representative']['image'], row['representative']['address']) not in identities:
            raise ValueError('Missing operand-template representative')
        entries.append(row)
    if (seen != set(current) or len(entries) != len(expected) or len(catalogue) != len(entries)
            or len(entries) != plan['scope_counts']['scalar_constants']['all_templates']
            or verified['functions_original_bytes_verified'] != len(seen)):
        raise ValueError('Incomplete operand-template queue')
    db.executescript('''
    DROP TABLE IF EXISTS function_template_members;
    DROP TABLE IF EXISTS function_templates;
    CREATE TABLE function_templates(id TEXT PRIMARY KEY,family TEXT NOT NULL UNIQUE,representative_image TEXT NOT NULL,representative_address INTEGER NOT NULL,member_count INTEGER NOT NULL,exact_body_count INTEGER NOT NULL,evidence TEXT NOT NULL,FOREIGN KEY(representative_image,representative_address) REFERENCES functions(image,address));
    CREATE TABLE function_template_members(template_id TEXT NOT NULL,image TEXT NOT NULL,address INTEGER NOT NULL,exact_body_unit TEXT NOT NULL,PRIMARY KEY(image,address),FOREIGN KEY(template_id) REFERENCES function_templates(id),FOREIGN KEY(image,address) REFERENCES functions(image,address),FOREIGN KEY(exact_body_unit) REFERENCES function_work_units(id));
    CREATE INDEX function_template_group ON function_template_members(template_id,image,address);
    ''')
    for row in entries:
        evidence = {'family': row['family'], 'tier': 'scalar_constants', 'baseline': row['representative'],
                    'exact_body_count': len(row['exact_body_units']), 'total_occurrences': len(row['occurrences']),
                    'selection': config['analysis']['function_queue_templates']['path'],
                    'substitution_catalogue': inputs['catalogue']['path'], 'operand_bindings': inputs['variants']['path'],
                    'variable_roles': catalogue[row['family']]['variable_roles'],
                    'blockers': catalogue[row['family']]['blockers']}
        db.execute('INSERT INTO function_templates VALUES(?,?,?,?,?,?,?)',
                   (row['id'], row['family'], row['representative']['image'], row['representative']['address'],
                    len(row['occurrences']), len(row['exact_body_units']), json.dumps(evidence)))
        db.executemany('INSERT INTO function_template_members VALUES(?,?,?,?)',
                       [(row['id'], member['image'], member['address'], member['exact_body_unit']) for member in row['occurrences']])
    summary = {'templates': len(entries), 'functions': len(seen), 'exact_bodies': len(unit_owners),
               'tier': 'scalar_constants', 'selection_sha256': config['analysis']['function_queue_templates']['sha256'],
               'status_policy': 'Per-occurrence source and SDK acceptance; no automatic transfer'}
    db.execute('INSERT OR REPLACE INTO metadata VALUES(?,?)', ('operand_template_queue', json.dumps(summary)))
    return summary


def queue_groups(db, originals, root, config):
    selection(root, config)
    row = db.execute("SELECT value FROM metadata WHERE key='operand_template_queue'").fetchone()
    if not row or json.loads(row[0])['selection_sha256'] != config['analysis']['function_queue_templates']['sha256']:
        raise ValueError('Operand-template queue needs reimporting')
    membership = {(row['image'], row['address']): row['template_id'] for row in db.execute('SELECT image,address,template_id FROM function_template_members')}
    groups = defaultdict(list)
    for original in originals:
        identity = (original['image'], original['address'])
        if identity not in membership:
            raise ValueError('Operand-template function binding missing')
        groups[membership[identity]].append(original)
    metadata = {row['id']: json.loads(row['evidence']) for row in db.execute('SELECT id,evidence FROM function_templates')}
    return groups, metadata
