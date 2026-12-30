"""validate explicit canonical-code corrections backed by original SDK data"""
import hashlib
import json
from pathlib import Path
import sqlite3

from psyq_catalog import parse_lnk, sdk_library_members


def digest(data):
    return hashlib.sha256(data).hexdigest()


def validate(root, project, proof, image, original_sha256, row, raw, load, profile, functions):
    if (proof.get('schema') != 'xport-sdk-data-correction-v1' or proof.get('image') != image
            or proof.get('original_sha256') != original_sha256 or digest(raw) != original_sha256
            or proof.get('address') != row['address'] or proof.get('original_function_sha256') != row['sha256']
            or proof.get('original_chunks') != row['chunks']):
        raise ValueError('SDK data correction original identity changed')
    start, size = proof.get('section_start'), proof.get('section_size')
    if type(start) is not int or type(size) is not int or start % 4 or size <= 0 or size % 4:
        raise ValueError('Invalid SDK data section extent')
    end = start + size
    offset = start - load['base'] + load.get('offset', 0)
    if offset < load.get('offset', 0) or offset + size > len(raw):
        raise ValueError('SDK data section escapes original load')
    section_bytes = raw[offset:offset + size]
    if digest(section_bytes) != proof.get('section_sha256'):
        raise ValueError('SDK data section original bytes changed')
    if (not row['chunks'] or any(not start <= a < z <= end for a, z in row['chunks'])
            or sum(z - a for a, z in row['chunks']) != row['size']):
        raise ValueError('Canonical body escapes verified SDK data')
    body = b''.join(raw[a - load['base'] + load.get('offset', 0):z - load['base'] + load.get('offset', 0)]
                    for a, z in row['chunks'])
    if digest(body) != row['sha256']:
        raise ValueError('Canonical data-owner bytes changed')
    if any(max(a, start) < min(z, end) for a, z in profile['code_ranges']):
        raise ValueError('SDK data correction remains inside selected code ranges')
    if any(max(a, start) < min(z, end) for f in functions for a, z in f['chunks']):
        raise ValueError('Selected function overlaps corrected SDK data')
    store = (Path(project['toolset']).resolve().parent / 'psyq').resolve()
    catalog = store / 'catalog.sqlite'
    expected_catalog = proof.get('catalog_sha256')
    if (digest(catalog.read_bytes()) != expected_catalog or
            json.loads((store / 'validation/latest.json').read_text(encoding='utf-8'))['catalog_sha256'] != expected_catalog):
        raise ValueError('SDK data correction catalog is not the validated selection')
    if type(proof.get('object_id')) is not int or type(proof.get('section_id')) is not int:
        raise ValueError('Invalid SDK data object or section identity')
    with sqlite3.connect(catalog.as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        member = db.execute('SELECT o.*,f.path library_path,f.sha256 library_sha256,s.path sdk_path '
            'FROM objects o JOIN files f ON f.id=o.file_id JOIN sdks s ON s.id=f.sdk_id WHERE o.id=?',
            (proof['object_id'],)).fetchone()
    if member is None:
        raise ValueError('Missing SDK data object')
    library = (Path(member['sdk_path']) / member['library_path']).resolve()
    if not library.is_relative_to(store):
        raise ValueError('SDK data library escapes the preserved store')
    library_bytes = library.read_bytes()
    if (digest(library_bytes) != member['library_sha256'] or
            member['library_sha256'] != proof.get('library_sha256')):
        raise ValueError('SDK data library changed')
    objects = [r for r in sdk_library_members(library_bytes) if r[1] == member['member_offset']]
    if (len(objects) != 1 or objects[0][0] != member['name']
            or digest(objects[0][2]) != member['sha256'] or member['sha256'] != proof.get('member_sha256')):
        raise ValueError('SDK data library member changed')
    sections, symbols, imports, relocations = parse_lnk(objects[0][2])
    section = sections.get(proof['section_id'])
    if (section is None or section['name'] != '.data' or imports or relocations
            or any(s['data'] for i, s in sections.items() if i != proof['section_id'])):
        raise ValueError('SDK data correction requires an isolated relocation-free data object')
    data = bytes(section['data'])
    catalog_section = json.loads(member['sections']).get(str(proof['section_id']))
    if (catalog_section is None or catalog_section['name'] != '.data'
            or catalog_section['bytes'] != len(data) or catalog_section['sha256'] != digest(data)
            or data != section_bytes):
        raise ValueError('Original image differs from complete SDK data section')
