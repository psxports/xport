"""Import a frozen original-code scope without indexing or formatting native source."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scope', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--backup', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    args = parser.parse_args()
    if args.backup.exists() or args.receipt.exists():
        raise ValueError('Refusing to overwrite evidence')
    scope = read(args.scope)
    if scope['schema'] != 'cw-full-game-entry-scope-v1':
        raise ValueError('Unsupported scope schema')
    inputs = read(args.inputs)
    payloads = {}
    for item in inputs['images']:
        raw = Path(item['path']).read_bytes()
        if sha(raw) != item['sha256']:
            raise ValueError('Stale image: ' + item['image'])
        payloads[item['image']] = (item, raw[item.get('file_offset', 0):])
    inventories = {}
    for item in scope['inventory_inputs']:
        path = Path(item['path'])
        if sha(path.read_bytes()) != item['sha256']:
            raise ValueError('Stale inventory')
        inventories[item['image']] = {r['address']: r for r in read(path)}
    records = []
    for entry in scope['entries']:
        image, address = entry['image'], entry['address']
        item, raw = payloads[image]
        if entry['entry_kind'] == 'IDA_function_entry':
            original = inventories[image][address]
            instructions = original['instructions']
            chunks = original['chunks']
            listing = str(Path(entry['original_inventory']).parent / 'functions' / ('%08X.lst' % address))
            end = original['end']
        else:
            audit = read(Path(entry['original_inventory']))
            original = next(r for r in audit['functions'] if int(r['address'], 16) == address)
            end = int(original['original_end'], 16)
            instructions = [dict(address=address, bytes=raw[address-item['base']:end-item['base']].hex(),
                                 text='Reviewed helper words; see complete original listing')]
            chunks = [[address, end]]
            listing = original['listing']
        body = b''
        words = []
        for instruction in instructions:
            data = bytes.fromhex(instruction['bytes'])
            site = instruction['address']
            offset = site - item['base']
            if offset < 0 or raw[offset:offset+len(data)] != data or len(data) % 4:
                raise ValueError('Instruction bytes differ from original')
            body += data
            for k in range(0, len(data), 4):
                word = int.from_bytes(data[k:k+4], 'little')
                text = instruction['text'] if k == 0 else 'Original macro/helper word 0x%08X' % word
                words.append((site+k, word, data[k:k+4].hex(), text))
        if sha(body) != entry['original_sha256']:
            raise ValueError('Stale body: %s:%08X' % (image, address))
        records.append((entry, end, chunks, listing, body, words))
    args.backup.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.database)) as old, closing(sqlite3.connect(args.backup)) as backup:
        old.backup(backup)
    temporary = args.database.with_suffix('.original-import.tmp')
    if temporary.exists():
        raise ValueError('Import temporary file already exists')
    shutil.copy2(args.backup, temporary)
    db = sqlite3.connect(temporary)
    db.execute('PRAGMA foreign_keys=OFF')
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        db.execute('DELETE FROM "' + table.replace('"', '""') + '"')
    for image, (item, raw) in payloads.items():
        db.execute('INSERT INTO images VALUES(?,?,?,?,?,?,?,?)', (image, str(Path(item['path']).resolve()),
                   item['sha256'], item['base'], item.get('file_offset', 0), len(raw), item.get('gp'), item.get('entry')))
    identities = {(e['image'], e['address']) for e, *_ in records}
    edges = []
    for entry, end, chunks, listing, body, words in records:
        image, address = entry['image'], entry['address']
        db.execute('INSERT INTO functions VALUES(?,?,?,?,?,?,?,?,?,?)', (image, address, end, 'sub_%08X' % address,
                   'TODO', len(body), entry['original_sha256'], entry['boundary_status'], listing, entry.get('pseudocode')))
        db.executemany('INSERT INTO chunks VALUES(?,?,?,?)', [(image, address, a, b) for a, b in chunks])
        previous = None
        for site, word, data, text in words:
            delay = int(previous is not None and previous[0]+4 == site and
                        (previous[1] >> 26 in (1, 2, 3, 4, 5, 6, 7) or
                         previous[1] >> 26 == 0 and previous[1] & 63 in (8, 9)))
            db.execute('INSERT INTO instructions VALUES(?,?,?,?,?,?,?)',
                       (image, address, site, '%08X' % word, data, text, delay))
            previous = (site, word)
            if word >> 26 == 0 and word & 63 in (8, 9) and not (word & 63 == 8 and (word >> 21) & 31 == 31):
                db.execute('INSERT INTO indirect_transfers VALUES(?,?,?,?,?)',
                           (image, address, site, text, 'unresolved_static'))
            if word >> 26 in (2, 3):
                target = ((site+4) & 0xF0000000) | ((word & 0x03FFFFFF) << 2)
                if word >> 26 == 3 or not any(a <= target < b for a, b in chunks):
                    edges.append((image, address, site, target, 'call' if word >> 26 == 3 else 'tail_candidate'))
        if entry['classification'] == 'reviewed_sdk_identity':
            db.execute('INSERT INTO library_classification VALUES(?,?,?,?,?)', (image, address, 'Reviewed SDK identity',
                       'Existing runtime boundary; caller ABI and compatibility remain separate',
                       json.dumps(dict(evidence=entry['sdk_evidence'], wrapper_status='Not runtime acceptance'))))
    for item in scope['inventory_inputs']:
        refs = Path(item['path']).parent / 'data-xrefs.json'
        if refs.exists():
            for row in read(refs):
                if (item['image'], row['source']) in identities:
                    db.execute('INSERT INTO data_refs VALUES(?,?,?,?,?)',
                               (item['image'], row['source'], row['site'], row['target'], row['type']))
    for image, address, site, target, kind in edges:
        candidates = [(image, target)] if (image, target) in identities else []
        resolution = 'same_image' if candidates else 'unresolved_target'
        cursor = db.execute('INSERT INTO edges(source_image,source_function,site,target,kind,resolution) VALUES(?,?,?,?,?,?)',
                            (image, address, site, target, kind, resolution))
        db.executemany('INSERT INTO edge_candidates VALUES(?,?,?)', [(cursor.lastrowid, i, a) for i, a in candidates])
    for key, value in dict(schema_version='5', original_scope_sha256=sha(args.scope.read_bytes()),
                           source_index_state='Deferred until complete translation pass',
                           source='Original bytes imported from frozen static inventory; native source not indexed').items():
        db.execute('INSERT INTO metadata VALUES(?,?)', (key, value))
    db.commit()
    if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchall():
        raise ValueError('Imported database integrity failure')
    db.close()
    temporary.replace(args.database)
    receipt = dict(scope=str(args.scope), scope_sha256=sha(args.scope.read_bytes()), inputs=str(args.inputs),
                   backup=str(args.backup), backup_sha256=sha(args.backup.read_bytes()),
                   database=str(args.database), database_sha256=sha(args.database.read_bytes()),
                   functions=len(records), sdk=sum(e['classification']=='reviewed_sdk_identity' for e, *_ in records),
                   native_source_indexed=False, native_source_formatted=False, native_build_run=False,
                   limitation='Relationship tables contain direct same-image calls only; external/indirect and data references require further import/review')
    args.receipt.write_text(json.dumps(receipt, indent=2)+'\n', encoding='utf8')
    print(json.dumps(receipt))


if __name__ == '__main__':
    main()
