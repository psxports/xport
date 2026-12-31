"""Build a standalone PsyQ SQLite catalog from original SDK archives"""
import argparse
import collections
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import struct
import subprocess
import tarfile
import tempfile
import zipfile

from psyq_sdk_symbols import Iso, Reader, library_members, coff_members, parse_coff

SCHEMA = 2
MASKS = {16: 0, 74: 0xFC000000, 82: 0xFFFF0000, 84: 0xFFFF0000,
         100: 0xFFFF0000, 30: 0xFFFF0000}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    with Path(path).open('rb') as stream:
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
        return h.hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def safe_name(name):
    name = name.replace('\\', '/')
    p = PurePosixPath(name)
    if p.is_absolute() or '..' in p.parts or ':' in name or '\n' in name or '\r' in name:
        raise ValueError('Unsafe archive member: ' + name)
    return name


def sdk_member(name, include_headers=False):
    parts = safe_name(name).upper().split('/')
    if include_headers and Path(parts[-1]).suffix in ('.H', '.INC') and any(p in ('INCLUDE', 'INC') for p in parts[:-1]):
        return True
    if Path(parts[-1]).suffix not in ('.LIB', '.OBJ', '.A'):
        return False
    # Import runtime libraries and shipped patch variants, not sample or host libraries
    for i, part in enumerate(parts[:-1]):
        if part == 'LIB' and (i <= 1 or parts[i - 1] in ('PSX', 'PS-X', 'SDK', 'COFF', 'PSYQ')):
            return len(parts) == i + 2 or (len(parts) == i + 3 and parts[i + 1] == 'PATCHES')
    return False


def sevenzip(path, scratch, executable=None, include_headers=False):
    executable = executable or shutil.which('7z') or shutil.which('7zz')
    if executable is None:
        default = Path('C:/Program Files/7-Zip/7z.exe')
        executable = str(default) if default.is_file() else None
    if executable is None:
        raise ValueError('7-Zip is required for 7z/RAR archives; pass --sevenzip')
    listing = subprocess.run([executable, 'l', '-slt', '-sccUTF-8', str(path)], check=True,
                             capture_output=True, encoding='utf-8', errors='strict').stdout
    records = listing.split('----------\n', 1)
    if len(records) != 2:
        raise ValueError('Unrecognized 7-Zip listing')
    names = []
    for record in re.split(r'\r?\n\r?\n', records[1]):
        fields = dict(line.split(' = ', 1) for line in record.splitlines() if ' = ' in line)
        name = fields.get('Path', '')
        if name and sdk_member(name, include_headers):
            if any(k in fields for k in ('Symbolic Link', 'Hard Link')):
                raise ValueError('Archive links are not SDK inputs')
            names.append(safe_name(name))
    if not names:
        return
    destination = scratch / 'libraries'
    destination.mkdir()
    response = scratch / 'members.txt'
    response.write_text('\n'.join(names) + '\n', encoding='utf-8')
    subprocess.run([executable, 'x', '-y', '-spd', '-scsUTF-8', '-o' + str(destination),
                    str(path), '@' + str(response)], check=True, capture_output=True)
    for name in sorted(names):
        local = destination / name
        if not local.resolve().is_relative_to(destination.resolve()) or local.is_symlink():
            raise ValueError('Extracted SDK path escaped staging directory')
        yield name, local.read_bytes()


class SdkIso(Iso):
    def __init__(self, raw):
        self.sector_size = self.data_offset = None
        for sector, offset in ((2048, 0), (2352, 24), (2352, 16), (2336, 8)):
            if raw[16 * sector + offset:16 * sector + offset + 7] == b'\x01CD001\x01':
                self.sector_size, self.data_offset = sector, offset
                break
        if self.sector_size is None:
            raise ValueError('Unsupported SDK data-track layout')
        super().__init__(raw)

    def read(self, lba, length):
        chunks = []
        while length:
            at = lba * self.sector_size + self.data_offset
            take = min(2048, length)
            block = self.raw[at:at + take]
            if len(block) != take:
                raise ValueError('Truncated SDK ISO extent')
            chunks.append(block)
            length -= take
            lba += 1
        return b''.join(chunks)


def archive_files(path, executable=None, include_headers=False):
    """Read runtime members with archive hashes binding every extracted byte"""
    path = Path(path)
    if path.is_dir():
        for member in sorted(path.rglob('*')):
            if member.is_file() and sdk_member(member.relative_to(path).as_posix(), include_headers):
                yield member.relative_to(path).as_posix(), member.read_bytes()
        return
    if tarfile.is_tarfile(path):
        with tarfile.open(path) as archive:
            for member in archive:
                if member.isfile() and sdk_member(member.name.lstrip('./'), include_headers):
                    yield safe_name(member.name), archive.extractfile(member).read()
        return
    if not zipfile.is_zipfile(path):
        with tempfile.TemporaryDirectory(prefix='xport-psyq-') as temp:
            yield from sevenzip(path, Path(temp), executable, include_headers)
        return
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        tracks = [n for n in names if '(track 1)' in n.lower() and n.lower().endswith('.bin')]
        if not tracks and not any(sdk_member(n, include_headers) for n in names):
            candidates = [n for n in names if n.lower().endswith(('.bin', '.iso'))]
            if len(candidates) == 1:
                tracks = candidates
        if tracks:
            if len(tracks) != 1:
                raise ValueError('Ambiguous SDK data track')
            raw = archive.read(tracks[0])
            iso = SdkIso(raw)
            for row in iso.inventory():
                if sdk_member(row['path'], include_headers):
                    yield safe_name(tracks[0]) + '!/' + row['path'], iso.read(row['lba'], row['bytes'])
                elif row['path'].upper().endswith(('.LZH', '.LHA', '.ZIP')):
                    with tempfile.TemporaryDirectory(prefix='xport-psyq-') as temp:
                        nested = Path(temp) / PurePosixPath(row['path']).name
                        nested.write_bytes(iso.read(row['lba'], row['bytes']))
                        for name, data in archive_files(nested, executable, include_headers):
                            yield safe_name(tracks[0]) + '!/' + row['path'] + '!/' + name, data
            return
        volumes = {}
        for name in names:
            if sdk_member(name, include_headers):
                yield safe_name(name), archive.read(name)
            elif name.lower().endswith('.zip'):
                with zipfile.ZipFile(io.BytesIO(archive.read(name))) as inner:
                    for item in inner.namelist():
                        safe_name(item)
                        if sdk_member(item, include_headers):
                            yield safe_name(name) + '!/' + item, inner.read(item)
                        elif re.search(r'\.(rar|r\d\d)$', item, re.I):
                            basename = PurePosixPath(item).name
                            if basename in volumes:
                                raise ValueError('Duplicate RAR volume')
                            volumes[basename] = inner.read(item)
        if volumes:
            first = [name for name in volumes if name.lower().endswith('.rar')]
            if len(first) != 1:
                raise ValueError('Expected one multipart RAR set')
            with tempfile.TemporaryDirectory(prefix='xport-psyq-') as temp:
                scratch = Path(temp)
                for name, data in volumes.items():
                    (scratch / name).write_bytes(data)
                for name, data in sevenzip(scratch / first[0], scratch, executable, include_headers):
                    yield first[0] + '!/' + name, data


def parse_lnk(data):
    r = Reader(data)
    if r.take(4) != b'LNK\x02':
        raise ValueError('Expected LNK version 2')
    sections, symbols, imports, relocations = {}, [], {}, []
    current, chunk_base = None, {}
    ended = False
    while r.pos < len(data):
        at, op = r.pos, r.number('<B')
        if op == 0:
            ended = True
            break
        if op == 16:
            sid, group, alignment = r.number('<HHB')
            if sid in sections:
                raise ValueError('Duplicate section')
            sections[sid] = dict(name=r.string(), alignment=alignment, data=bytearray())
        elif op == 6:
            current = r.number('<H')
            if current not in sections:
                raise ValueError('Undefined section')
        elif op in (2, 8):
            block = r.take(r.number('<H')) if op == 2 else bytes(r.number('<I'))
            chunk_base[current] = len(sections[current]['data'])
            sections[current]['data'].extend(block)
        elif op == 10:
            kind, offset = r.number('<BH')
            relocations.append(dict(section=current, kind=kind,
                                    offset=chunk_base.get(current, 0) + offset, expression=r.expression()))
        elif op == 12:
            symbol, section, offset = r.number('<HHI')
            symbols.append(dict(id=symbol, section=section, offset=offset,
                                name=r.string(), visibility='export', kind='label'))
        elif op == 14:
            symbol = r.number('<H')
            imports[symbol] = r.string()
        elif op in (18, 40):
            section, offset = r.number('<HI')
            symbols.append(dict(section=section, offset=offset, name=r.string(),
                                visibility='local', kind='label'))
        elif op == 48:
            symbol, section, size = r.number('<HHI')
            alignment = sections[section]['alignment']
            if not alignment:
                raise ValueError('Invalid common symbol alignment')
            symbols.append(dict(id=symbol, section=section, alignment=alignment, size=size, name=r.string(),
                                visibility='bss', kind='data'))
        elif op == 74:
            fields = r.number('<HIHIHIHII')
            symbols.append(dict(section=fields[0], offset=fields[1], name=r.string(),
                                visibility='debug', kind='function'))
        elif op in (76, 78, 80):
            section, offset, line = r.number('<HII')
            if op == 76:
                for symbol in reversed(symbols):
                    if symbol['kind'] == 'function' and symbol['section'] == section:
                        symbol['bytes'] = offset - symbol['offset']
                        break
        elif op in (82, 84):
            r.take(14)
            if op == 84:
                r.take(4 * r.number('<H'))
                r.string()
            r.string()
        elif op in (28, 20):
            r.take(2 if op == 28 else 3)
            r.string()
        elif op in (4, 30):
            r.take(6)
        elif op in (32, 56):
            r.take(4 if op == 32 else 6)
        elif op in (34, 68, 70):
            pass
        elif op in (36, 46):
            r.take(1)
        elif op in (38, 50, 60):
            r.take(2)
        elif op in (44, 52):
            r.take(3)
        elif op == 54:
            r.take(4)
        elif op == 58:
            r.take(8)
        else:
            raise ValueError(f'Unsupported LNK record {op} at {at:#x}')
    if not ended or any(data[r.pos:]):
        raise ValueError('Missing LNK end or trailing bytes')
    for symbol in symbols:
        if symbol['section'] not in sections:
            raise ValueError('Symbol references undefined section')
        if (sections[symbol['section']]['name'] == '.text' and 'offset' in symbol
                and not 0 <= symbol['offset'] <= len(sections[symbol['section']]['data'])):
            raise ValueError('Symbol outside section')
    return sections, symbols, imports, relocations


def sdk_library_members(data):
    if data[:4] == b'LIB\x01':
        yield from library_members(data)
        return
    if data[:4] != b'LIB\x02':
        raise ValueError('Expected LIB version 1 or 2')
    directory, size = struct.unpack_from('<II', data, 4)
    if directory < 12 or directory + size != len(data):
        raise ValueError('Invalid LIB2 directory extent')
    reader = Reader(data[directory:])
    ranges = []
    while reader.pos < size:
        start, length, timestamp = reader.number('<III')
        name = reader.string().rstrip('\0')
        if not name or start < 12 or length < 4 or start + length > directory:
            raise ValueError('Invalid LIB2 member extent')
        while True:
            command = reader.number('<H')
            if command == 0:
                break
            if command not in (256, 512):
                raise ValueError('Unsupported LIB2 symbol record')
            reader.take(2)
            reader.string()
        ranges.append((start, start + length))
        yield Path(name).stem, start, data[start:start + length]
    for left, right in zip(sorted(ranges), sorted(ranges)[1:]):
        if left[1] > right[0]:
            raise ValueError('Overlapping LIB2 members')


def make_mask(code, relocations):
    mask = bytearray(b'\xff' * len(code))
    occupied = set()
    for relocation in relocations:
        at, kind = relocation['offset'], relocation['kind']
        if kind not in MASKS:
            raise ValueError('Unsupported relocation kind ' + str(kind))
        if at < 0 or at + 4 > len(code) or at % 4 or at in occupied:
            raise ValueError('Overlapping, unaligned or out-of-range relocation')
        occupied.add(at)
        mask[at:at + 4] = struct.pack('<I', MASKS[kind])
    return bytes(mask)


def literal_runs(code, mask):
    result, start = [], None
    for i, value in enumerate(mask + b'\x00'):
        if value == 255 and start is None:
            start = i
        elif value != 255 and start is not None:
            result.append((start, code[start:i]))
            start = None
    return result


def connect(path):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    if connection.execute('PRAGMA user_version').fetchone()[0] != SCHEMA:
        connection.close()
        raise ValueError('Unsupported PsyQ catalog schema')
    connection.row_factory = sqlite3.Row
    return connection


def build_catalog(sources, output, executable=None):
    output = Path(output)
    if output.exists():
        raise ValueError('Refusing to overwrite catalog')
    output.parent.mkdir(parents=True, exist_ok=True)
    # Publish only a fully constructed database
    temporary = output.with_suffix(output.suffix + '.building')
    if temporary.exists():
        raise ValueError('Catalog build already exists: ' + str(temporary))
    db = sqlite3.connect(temporary)
    try:
        db.executescript('''
            PRAGMA user_version=2;
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE sdks(id INTEGER PRIMARY KEY, version TEXT NOT NULL,
                path TEXT NOT NULL, sha256 TEXT NOT NULL, provenance TEXT NOT NULL,
                UNIQUE(version,path));
            CREATE TABLE files(id INTEGER PRIMARY KEY, sdk_id INTEGER NOT NULL,
                path TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL,
                UNIQUE(sdk_id,path));
            CREATE TABLE objects(id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL,
                name TEXT NOT NULL, member_offset INTEGER NOT NULL, sha256 TEXT NOT NULL,
                text_section INTEGER NOT NULL, text BLOB NOT NULL, mask BLOB NOT NULL,
                normalized_sha256 TEXT NOT NULL, sections TEXT NOT NULL, symbols TEXT NOT NULL,
                imports TEXT NOT NULL, relocations TEXT NOT NULL);
            CREATE INDEX object_signature ON objects(normalized_sha256);
            CREATE INDEX object_file ON objects(file_id);
            CREATE INDEX object_hash ON objects(sha256);
            CREATE TABLE signatures(id INTEGER PRIMARY KEY, object_id INTEGER NOT NULL,
                start INTEGER NOT NULL, bytes INTEGER NOT NULL, kind TEXT NOT NULL,
                normalized_sha256 TEXT NOT NULL, UNIQUE(object_id,start,bytes));
            CREATE INDEX signature_hash ON signatures(normalized_sha256);
            CREATE INDEX signature_object ON signatures(object_id);
            CREATE TABLE coff(id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL,
                name TEXT NOT NULL, member_offset INTEGER NOT NULL, sha256 TEXT NOT NULL,
                object_id INTEGER, equivalent INTEGER NOT NULL, procedures TEXT NOT NULL);
            CREATE TABLE issues(file_id INTEGER NOT NULL, member TEXT NOT NULL, error TEXT NOT NULL);
            CREATE INDEX coff_object ON coff(object_id);
        ''')
        db.execute('INSERT INTO metadata VALUES (?,?)', ('contract', 'xport-psyq-catalog-v2'))
        db.execute('INSERT INTO metadata VALUES (?,?)', ('parser_sha256', file_sha(__file__)))
        db.execute('INSERT INTO metadata VALUES (?,?)', ('symbol_parser_sha256',
                   file_sha(Path(__file__).with_name('psyq_sdk_symbols.py'))))
        for version, archive in sources:
            archive = Path(archive).resolve()
            archive_hash = (sha(canonical([(n, sha(d)) for n, d in archive_files(archive, executable)]).encode())
                            if archive.is_dir() else file_sha(archive))
            sidecar = archive.with_suffix('.source.json')
            provenance = json.loads(sidecar.read_text()) if sidecar.is_file() else {}
            if provenance and provenance.get('sha256') != archive_hash:
                raise ValueError('Source provenance hash mismatch')
            sdk_id = db.execute('INSERT INTO sdks(version,path,sha256,provenance) VALUES (?,?,?,?)',
                                (version, str(archive), archive_hash, canonical(provenance))).lastrowid
            coff_files, lnk = [], collections.defaultdict(list)
            count = 0
            for name, data in archive_files(archive, executable):
                count += 1
                file_id = db.execute('INSERT INTO files(sdk_id,path,sha256,bytes) VALUES (?,?,?,?)',
                                     (sdk_id, name, sha(data), len(data))).lastrowid
                if data.startswith(b'!<arch>\n'):
                    coff_files.append((file_id, name, data))
                    continue
                try:
                    members = list(sdk_library_members(data)) if data[:3] == b'LIB' else [(Path(name).stem, 0, data)]
                except (ValueError, struct.error) as error:
                    db.execute('INSERT INTO issues VALUES (?,?,?)', (file_id, '', str(error)))
                    continue
                for member_name, offset, member in members:
                    try:
                        sections, symbols, imports, relocs = parse_lnk(member)
                        text_ids = [k for k, s in sections.items() if s['name'] == '.text']
                        if len(text_ids) != 1:
                            raise ValueError('Expected one text section')
                        sid = text_ids[0]
                        code = bytes(sections[sid]['data'])
                        text_relocs = [r for r in relocs if r['section'] == sid]
                        mask = make_mask(code, text_relocs)
                        section_info = {k: dict(name=v['name'], bytes=len(v['data']),
                                               sha256=sha(v['data']), alignment=v['alignment'])
                                        for k, v in sections.items()}
                        normalized = bytes(a & b for a, b in zip(code, mask))
                        object_id = db.execute('''INSERT INTO objects(file_id,name,member_offset,sha256,
                            text_section,text,mask,normalized_sha256,sections,symbols,imports,relocations)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''', (file_id, member_name, offset, sha(member),
                            sid, code, mask, sha(mask + normalized), canonical(section_info), canonical(symbols),
                            canonical(imports), canonical(text_relocs))).lastrowid
                        lnk[(Path(name).stem.upper(), Path(member_name).stem.upper())].append((object_id, code, mask, sha(member)))
                    except (ValueError, struct.error, KeyError) as error:
                        db.execute('INSERT INTO issues VALUES (?,?,?)', (file_id, member_name, str(error)))
            if not count:
                raise ValueError('No SDK libraries found: ' + str(archive))
            for file_id, name, data in coff_files:
                try:
                    members = list(coff_members(data))
                except (ValueError, struct.error) as error:
                    db.execute('INSERT INTO issues VALUES (?,?,?)', (file_id, '', str(error)))
                    continue
                for member_name, offset, member in members:
                    try:
                        code, procedures = parse_coff(member)
                        equivalent = [(o, object_hash) for o, lcode, mask, object_hash in lnk[(Path(name).stem.upper(), Path(member_name).stem.upper())]
                                      if len(code) == len(lcode) and all((a & m) == (b & m)
                                                                       for a, b, m in zip(code, lcode, mask))]
                        unique = bool(equivalent) and len({h for _, h in equivalent}) == 1
                        db.execute('INSERT INTO coff(file_id,name,member_offset,sha256,object_id,equivalent,procedures) '
                                   'VALUES (?,?,?,?,?,?,?)', (file_id, member_name, offset, sha(member),
                                   equivalent[0][0] if unique else None,
                                   int(unique), canonical(procedures)))
                    except (ValueError, struct.error, KeyError, StopIteration) as error:
                        db.execute('INSERT INTO issues VALUES (?,?,?)', (file_id, member_name, str(error)))
        for oid, text, mask, symbols, sid, relocations in db.execute(
                'SELECT id,text,mask,symbols,text_section,relocations FROM objects').fetchall():
            spans = {(0, len(text)): 'object'}
            labels = sorted({s['offset'] for s in json.loads(symbols)
                             if s.get('section') == sid and 'offset' in s and s['visibility'] == 'export'
                             and 0 <= s['offset'] < len(text)})
            for start, end in zip(labels, labels[1:] + [len(text)]):
                spans.setdefault((start, end - start), 'export_span')
            for row in db.execute('SELECT procedures FROM coff WHERE object_id=? AND equivalent=1', (oid,)):
                for procedure in json.loads(row[0]):
                    size, start = procedure.get('bytes', 0), procedure['offset']
                    if size > 0 and start >= 0 and start + size <= len(text):
                        spans.setdefault((start, size), 'procedure')
            for (start, size), kind in sorted(spans.items()):
                if kind != 'object' and (start % 4 or size % 4 or any(
                        r['offset'] < start < r['offset'] + 4 or r['offset'] < start + size < r['offset'] + 4
                        for r in json.loads(relocations))):
                    continue
                code, keep = text[start:start + size], mask[start:start + size]
                normalized = bytes(a & b for a, b in zip(code, keep))
                db.execute('INSERT INTO signatures(object_id,start,bytes,kind,normalized_sha256) VALUES (?,?,?,?,?)',
                           (oid, start, size, kind, sha(keep + normalized)))
        summary = catalog_summary(db)
        db.execute('INSERT INTO metadata VALUES (?,?)', ('summary', canonical(summary)))
        db.commit()
        db.close()
        temporary.rename(output)
        return summary
    except BaseException:
        db.close()
        temporary.unlink(missing_ok=True)
        raise


def catalog_summary(db):
    versions = []
    for sid, version in db.execute('SELECT id,version FROM sdks ORDER BY version'):
        files = [r[0] for r in db.execute('SELECT id FROM files WHERE sdk_id=?', (sid,))]
        counts = {}
        for table in ('objects', 'coff', 'issues'):
            counts[table] = sum(db.execute(f'SELECT count(*) FROM {table} WHERE file_id=?', (f,)).fetchone()[0]
                                for f in files)
        versions.append(dict(version=version, files=len(files), **counts))
    issues = db.execute('SELECT count(*) FROM issues').fetchone()[0]
    unique_issues = db.execute('''SELECT count(*) FROM (SELECT DISTINCT f.sha256,i.member,i.error
                                  FROM issues i JOIN files f ON f.id=i.file_id)''').fetchone()[0]
    return dict(schema=SCHEMA, versions=versions, inventory_complete=issues == 0,
                objects=db.execute('SELECT count(*) FROM objects').fetchone()[0],
                unique_signatures=db.execute('SELECT count(DISTINCT normalized_sha256) FROM objects').fetchone()[0],
                symbol_signatures=db.execute('SELECT count(*) FROM signatures').fetchone()[0],
                unique_symbol_signatures=db.execute('SELECT count(DISTINCT normalized_sha256) FROM signatures').fetchone()[0],
                equivalent_coff=db.execute('SELECT count(*) FROM coff WHERE equivalent=1').fetchone()[0],
                issues=issues, unique_rejected_inputs=unique_issues)


def manifest_sources(path):
    path = Path(path).resolve()
    manifest = json.loads(path.read_text(encoding='utf-8'))
    if manifest.get('schema') != 'xport-psyq-store-v1':
        raise ValueError('Unsupported PsyQ source-store manifest')
    sources = []
    for source in manifest['sources']:
        evidence = (path.parent / source['manifest']).resolve()
        directory = (path.parent / source['directory']).resolve()
        if not evidence.is_relative_to(path.parent) or not directory.is_relative_to(path.parent):
            raise ValueError('SDK source escaped store')
        if file_sha(evidence) != source['manifest_sha256']:
            raise ValueError('SDK source manifest hash mismatch')
        record = json.loads(evidence.read_text(encoding='utf-8'))
        if record['version'] != source['version']:
            raise ValueError('SDK version does not match source evidence')
        expected = set()
        for row in record['files']:
            file = (evidence.parent / row['path']).resolve()
            if not file.is_relative_to(directory) or file.is_symlink():
                raise ValueError('SDK member escaped source directory')
            if file.stat().st_size != row['bytes'] or file_sha(file) != row['sha256']:
                raise ValueError('SDK member hash mismatch: ' + str(file))
            expected.add(file)
        actual = {p.resolve() for p in directory.rglob('*') if p.is_file()}
        if expected != actual:
            raise ValueError('SDK source contains missing or unrecorded files')
        sources.append((source['version'], directory))
    return sources


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk', action='append', default=[], metavar='VERSION=ARCHIVE_OR_DIRECTORY')
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--sevenzip')
    args = parser.parse_args()
    sources = []
    if args.manifest:
        sources.extend(manifest_sources(args.manifest))
    for value in args.sdk:
        version, separator, archive = value.partition('=')
        if not separator or not version or not archive:
            parser.error('--sdk requires VERSION=ARCHIVE')
        sources.append((version, archive))
    if not sources:
        parser.error('Supply --sdk or --manifest')
    print(json.dumps(build_catalog(sources, args.output, args.sevenzip)))


if __name__ == '__main__':
    main()
