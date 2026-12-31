"""Recover byte-bound SDK symbol candidates directly from a PsyQ CD archive."""
import argparse
import collections
import csv
import hashlib
import json
import re
import struct
import zipfile
from pathlib import Path


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


class Iso:
    def __init__(self, raw):
        self.raw = raw
        pvd = self.read(16, 2048)
        if pvd[:7] != b'\x01CD001\x01':
            raise ValueError('Missing ISO9660 primary volume descriptor')
        self.volume = pvd[40:72].decode('ascii').strip()
        self.root = self.record(pvd[156:])

    def read(self, lba, length):
        chunks = []
        while length:
            sector = self.raw[lba * 2352:(lba + 1) * 2352]
            if len(sector) != 2352 or sector[15] != 2 or sector[18] & 0x20:
                raise ValueError('Expected complete Mode2 Form1 sector at ' + str(lba))
            size = min(length, 2048)
            chunks.append(sector[24:24 + size])
            length -= size
            lba += 1
        return b''.join(chunks)

    @staticmethod
    def record(raw):
        lba, length = struct.unpack_from('<I', raw, 2)[0], struct.unpack_from('<I', raw, 10)[0]
        if lba != struct.unpack_from('>I', raw, 6)[0] or length != struct.unpack_from('>I', raw, 14)[0]:
            raise ValueError('ISO9660 endian copies disagree')
        return dict(lba=lba, bytes=length, directory=bool(raw[25] & 2),
                    name=raw[33:33 + raw[32]].decode('latin1').split(';')[0])

    def inventory(self):
        files, visited = [], set()

        def walk(node, prefix):
            if node['lba'] in visited:
                raise ValueError('Repeated ISO directory extent')
            visited.add(node['lba'])
            data = self.read(node['lba'], node['bytes'])
            pos = 0
            while pos < len(data):
                size = data[pos]
                if not size:
                    pos = (pos // 2048 + 1) * 2048
                    continue
                row = self.record(data[pos:pos + size])
                pos += size
                if row['name'] in ('\x00', '\x01'):
                    continue
                row['path'] = prefix + row['name']
                if row['directory']:
                    walk(row, row['path'] + '/')
                else:
                    files.append(row)

        walk(self.root, '')
        return files


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, size):
        if size < 0 or self.pos + size > len(self.data):
            raise ValueError('Truncated object record')
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def number(self, fmt):
        result = struct.unpack(fmt, self.take(struct.calcsize(fmt)))
        return result[0] if len(result) == 1 else result

    def string(self):
        return self.take(self.number('<B')).decode('latin1')

    def expression(self):
        op = self.number('<B')
        if op == 0:
            return [op, self.number('<I')]
        if op in (2, 4, 12, 22):
            return [op, self.number('<H')]
        if op in (44, 46, 50, 54):
            return [op, self.expression(), self.expression()]
        raise ValueError('Unsupported expression opcode ' + str(op))


def parse_object(data):
    r = Reader(data)
    if r.take(4) != b'LNK\x02':
        raise ValueError('Expected LNK version2')
    sections, symbols, imports, relocations = {}, [], {}, []
    current = None
    while r.pos < len(data):
        op = r.number('<B')
        if op == 0:
            break
        if op == 46:
            r.take(1)
        elif op == 16:
            sid, group, alignment = r.number('<HHB')
            sections[sid] = dict(name=r.string(), alignment=alignment, data=bytearray(), chunks=0)
        elif op == 6:
            current = r.number('<H')
        elif op == 2:
            block = r.take(r.number('<H'))
            sections[current]['data'].extend(block)
            sections[current]['chunks'] += 1
        elif op == 8:
            sections[current]['data'].extend(bytes(r.number('<I')))
        elif op == 10:
            kind, offset = r.number('<BH')
            relocations.append(dict(section=current, kind=kind, offset=offset, expression=r.expression()))
        elif op == 12:
            symbol, section, offset = r.number('<HHI')
            symbols.append(dict(id=symbol, section=section, offset=offset, name=r.string(), visibility='export'))
        elif op == 14:
            symbol = r.number('<H')
            imports[symbol] = r.string()
        elif op == 18:
            section, offset = r.number('<HI')
            symbols.append(dict(section=section, offset=offset, name=r.string(), visibility='local'))
        elif op == 28:
            r.take(2)
            r.string()
        elif op == 48:
            r.take(8)
            r.string()
        else:
            raise ValueError('Unsupported LNK opcode ' + str(op))
    if r.pos != len(data):
        raise ValueError('Unconsumed object bytes')
    return sections, symbols, imports, relocations


def library_members(data):
    if data[:4] != b'LIB\x01':
        raise ValueError('Expected LIB version1')
    pos = 4
    while pos < len(data):
        code_offset, total = struct.unpack_from('<II', data, pos + 12)
        if not 20 <= code_offset < total or pos + total > len(data):
            raise ValueError('Invalid library member bounds')
        name = data[pos:pos + 8].decode('ascii').strip()
        yield name, pos, data[pos + code_offset:pos + total]
        pos += total
    if pos != len(data):
        raise ValueError('Library extent mismatch')


def runs(code, mask):
    result, start = [], None
    for i, value in enumerate(mask + b'\x00'):
        if value and start is None:
            start = i
        elif not value and start is not None:
            result.append((start, code[start:i]))
            start = None
    return result


def refine(objects, matches, symbols, target, base):
    by_object = {(o['library'], o['object'], o['object_sha256']): o for o in objects}
    surviving = list(matches)
    rejected = []
    for iteration in range(8):
        known = collections.defaultdict(set)
        for match in surviving:
            if match['fixed_bytes'] >= 64 and match['longest_fixed_run'] >= 16:
                obj = by_object[(match['library'], match['object'], match['object_sha256'])]
                for symbol in obj['text_symbols']:
                    known[symbol['name']].add(match['address'] + symbol['offset'])
        next_matches = []
        for match in surviving:
            obj = by_object[(match['library'], match['object'], match['object_sha256'])]
            own = {s['id']: match['address'] + s['offset'] for s in obj['text_symbols'] if 'id' in s}
            checks, conflicts = [], []
            for relocation in obj['text_relocations']:
                if relocation['kind'] != 74:
                    continue
                expr = relocation['expression']
                name, expected = None, None
                if expr[0] == 2:
                    name = obj['imports'].get(expr[1])
                    if expr[1] in own:
                        expected = own[expr[1]]
                    elif name and len(known.get(name, set())) == 1:
                        expected = next(iter(known[name]))
                site = match['address'] + relocation['offset']
                word = struct.unpack_from('<I', target, site - base)[0]
                actual = ((site + 4) & 0xF0000000) | ((word & 0x03FFFFFF) << 2)
                check = dict(site=site, actual_target=actual, imported_name=name, expected_target=expected)
                checks.append(check)
                if expected is not None and actual != expected:
                    conflicts.append(check)
            if conflicts:
                rejected.append(dict(match, rejection='Resolved relocation target mismatch', conflicts=conflicts))
            else:
                match['call_relocation_checks'] = checks
                next_matches.append(match)
        if len(next_matches) == len(surviving):
            surviving = next_matches
            break
        surviving = next_matches
    else:
        raise ValueError('Relocation candidate refinement did not stabilize')
    identities = {(m['library'], m['object'], m['object_sha256'], m['address']): m for m in surviving}
    refined = []
    for symbol in symbols:
        match = identities.get((symbol['library'], symbol['object'], symbol['object_sha256'], symbol['object_address']))
        if match:
            refined.append(dict(symbol, strong_object=match['fixed_bytes'] >= 64 and match['longest_fixed_run'] >= 16))
    return surviving, refined, rejected


def coff_members(data):
    if data[:8] != b'!<arch>\n':
        raise ValueError('Expected COFF ar archive')
    pos = 8
    while pos < len(data):
        header = data[pos:pos + 60]
        if len(header) != 60 or header[58:] != b'`\n':
            raise ValueError('Invalid ar member header')
        name = header[:16].decode('ascii').strip().rstrip('/')
        size = int(header[48:58])
        member = data[pos + 60:pos + 60 + size]
        if len(member) != size:
            raise ValueError('Truncated ar member')
        if name.lower().endswith('.o'):
            yield name, pos, member
        pos += 60 + size + size % 2
    if pos != len(data):
        raise ValueError('Ar extent mismatch')


def parse_coff(data):
    magic, count, timestamp, sympos, symsize, optional, flags = struct.unpack_from('>HHIIIHH', data)
    if magic != 0x162 or symsize != 96:
        raise ValueError('Expected big-endian ECOFF metadata for little-endian MIPS code')
    sections = []
    for i in range(count):
        name, physical, virtual, size, offset, reloc, line, nr, nl, section_flags = struct.unpack_from(
            '>8sIIIIIIHHI', data, 20 + optional + i * 40)
        sections.append(dict(name=name.split(b'\0', 1)[0].decode('ascii').strip(), virtual=virtual, bytes=size, offset=offset))
    text = next((s for s in sections if s['name'] == '.text'), dict(offset=0, bytes=0, virtual=0))
    code = data[text['offset']:text['offset'] + text['bytes']]
    if len(code) != text['bytes']:
        raise ValueError('Truncated ECOFF text')
    header = struct.unpack_from('>HH23I', data, sympos)
    if header[0] != 0x7009:
        raise ValueError('Invalid ECOFF symbolic header')
    fields = header[2:]
    strings = data[fields[14]:fields[14] + fields[13]]
    if len(strings) != fields[13]:
        raise ValueError('Truncated ECOFF local strings')
    procedures, descriptors = [], []
    covered = set()
    for fd_index in range(fields[17]):
        fd = struct.unpack_from('>10I2H7I', data, fields[18] + fd_index * 72)
        rss, string_base, string_size, symbol_base, symbol_count = fd[1:6]
        if string_base + string_size > len(strings) or symbol_base + symbol_count > fields[7]:
            raise ValueError('ECOFF file descriptor extent outside tables')
        local_strings = strings[string_base:string_base + string_size]
        if rss >= len(local_strings):
            raise ValueError('Invalid ECOFF source filename')
        source = local_strings[rss:].split(b'\0', 1)[0].decode('latin1')
        for i in range(symbol_base, symbol_base + symbol_count):
            if i in covered:
                raise ValueError('Overlapping ECOFF symbol ranges')
            covered.add(i)
            descriptors.append((i, local_strings, source))
    if len(covered) != fields[7]:
        raise ValueError('Unassigned ECOFF local symbols')
    for i, local_strings, source in descriptors:
        iss, value, bits = struct.unpack_from('>III', data, fields[8] + i * 12)
        if iss >= len(local_strings):
            raise ValueError('Invalid ECOFF string offset')
        name = local_strings[iss:].split(b'\0', 1)[0].decode('latin1')
        kind, storage = bits >> 26, (bits >> 21) & 31
        if kind == 11:
            source = name
        if kind in (6, 14) and storage == 1:
            offset = value - text['virtual']
            if not 0 <= offset < len(code):
                raise ValueError('ECOFF procedure outside text')
            procedures.append(dict(name=name, offset=offset, visibility='static' if kind == 14 else 'export',
                                   coff_symbol_index=i, source=source))
        if kind == 8 and procedures and procedures[-1]['name'] == name:
            if procedures[-1]['offset'] + value > len(code):
                raise ValueError('ECOFF procedure extent outside text')
            procedures[-1]['bytes'] = value
    return code, procedures


def recover_coff(iso, files, objects, code_by_object, matches):
    by_name = {(Path(o['library']).stem, o['object']): o for o in objects}
    inventory, recovered, errors = [], [], []
    for row in files:
        if not row['path'].startswith('COFF/LIB/') or not row['path'].endswith('.A'):
            continue
        data = iso.read(row['lba'], row['bytes'])
        for name, offset, member in coff_members(data):
            identity = dict(library=row['path'], library_sha256=sha(data), object=name,
                            library_offset=offset, object_sha256=sha(member))
            try:
                code, procedures = parse_coff(member)
                obj = by_name.get((Path(row['path']).stem, Path(name).stem.upper()))
                record = dict(identity, text_sha256=sha(code), procedures=procedures, equivalent_lnk_text=False)
                inventory.append(record)
                if obj is None:
                    record['reason'] = 'No corresponding LNK member'
                    continue
                lnk_code = code_by_object[(obj['library'], obj['object'], obj['object_sha256'])]
                mask = bytearray(b'\xff' * len(lnk_code))
                for relocation in obj['text_relocations']:
                    keep = {74: 0xFC000000, 82: 0xFFFF0000, 84: 0xFFFF0000}[relocation['kind']]
                    at = relocation['offset']
                    mask[at:at + 4] = struct.pack('<I', keep)
                equal = len(code) == len(lnk_code) and all(a & m == b & m for a, b, m in zip(code, lnk_code, mask))
                record['equivalent_lnk_text'] = equal
                record['lnk_object_sha256'] = obj['object_sha256']
                if not equal:
                    record['reason'] = 'COFF/LNK code differs beyond relocation immediates'
                    continue
                for match in matches:
                    if (match['library'], match['object'], match['object_sha256']) != (obj['library'], obj['object'], obj['object_sha256']):
                        continue
                    for procedure in procedures:
                        recovered.append(dict(address=match['address'] + procedure['offset'], name=procedure['name'],
                                              visibility=procedure['visibility'], object_address=match['address'],
                                              symbol_offset=procedure['offset'], library=obj['library'], object=obj['object'],
                                              library_offset=obj['library_offset'], object_sha256=obj['object_sha256'],
                                              strong_object=match['fixed_bytes'] >= 64 and match['longest_fixed_run'] >= 16,
                                              coff_provenance=identity, coff_procedure=procedure))
            except (ValueError, struct.error, StopIteration) as error:
                errors.append(dict(identity, error=str(error)))
    return inventory, recovered, errors


def analyze(archive, image, original_inventory, output):
    if output.exists():
        raise ValueError('Refusing to overwrite evidence directory')
    image_data = image.read_bytes()
    if image_data[:8] != b'PS-X EXE':
        raise ValueError('Expected PS-X EXE')
    base, declared = struct.unpack_from('<II', image_data, 0x18)
    target = image_data[0x800:0x800 + declared]
    if len(target) != declared:
        raise ValueError('Truncated executable payload')
    tracks, cue, raw_data = [], '', None
    with zipfile.ZipFile(archive) as z:
        for entry in z.infolist():
            if entry.is_dir():
                continue
            h, blocks = hashlib.sha256(), []
            is_data = '(Track 1)' in entry.filename and entry.filename.lower().endswith('.bin')
            with z.open(entry) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    h.update(block)
                    if is_data or entry.filename.lower().endswith('.cue'):
                        blocks.append(block)
            if is_data:
                raw_data = b''.join(blocks)
            if entry.filename.lower().endswith('.cue'):
                cue = b''.join(blocks).decode('utf-8')
            tracks.append(dict(path=entry.filename, bytes=entry.file_size, crc32=f'{entry.CRC:08x}',
                               sha256=h.hexdigest(), zip_crc_verified=True))
    if raw_data is None or 'TRACK 01 MODE2/2352' not in cue or cue.count(' AUDIO') != 7:
        raise ValueError('Expected one Mode2 data track and seven audio tracks')
    iso = Iso(raw_data)
    files = iso.inventory()
    libraries, objects, matches, symbols, errors = [], [], [], [], []
    code_by_object = {}
    for row in files:
        if not row['path'].upper().startswith('PSX/LIB/') or not row['path'].upper().endswith(('.LIB', '.OBJ')):
            continue
        data = iso.read(row['lba'], row['bytes'])
        library = dict(row, sha256=sha(data))
        libraries.append(library)
        members = library_members(data) if data[:4] == b'LIB\x01' else [(Path(row['path']).stem, 0, data)]
        for name, member_offset, member in members:
            identity = dict(library=row['path'], object=name, library_offset=member_offset, object_sha256=sha(member))
            try:
                sections, labels, imports, relocs = parse_object(member)
                text_ids = [sid for sid, section in sections.items() if section['name'] == '.text']
                if len(text_ids) != 1:
                    raise ValueError('Expected one .text section')
                sid = text_ids[0]
                section = sections[sid]
                if section['chunks'] > 1:
                    raise ValueError('Multiple text chunks require relocation base review')
                code = bytes(section['data'])
                mask = bytearray(b'\xff' * len(code))
                text_relocs = [r for r in relocs if r['section'] == sid]
                for relocation in text_relocs:
                    offset = relocation['offset']
                    if offset % 4 or offset + 4 > len(code):
                        raise ValueError('Unaligned or out-of-range relocation')
                    mask[offset:offset + 4] = b'\x00' * 4
                labels = [label for label in labels if label['section'] == sid]
                obj = dict(identity, text_bytes=len(code), text_sha256=sha(code), fixed_bytes=sum(bool(x) for x in mask),
                           text_symbols=labels, text_relocations=text_relocs, imports=imports)
                objects.append(obj)
                code_by_object[(identity['library'], name, identity['object_sha256'])] = code
                fixed_runs = runs(code, bytes(mask))
                if not fixed_runs or obj['fixed_bytes'] < 8:
                    continue
                anchor_offset, anchor = max(fixed_runs, key=lambda pair: len(pair[1]))
                cursor = 0
                while True:
                    hit = target.find(anchor, cursor)
                    if hit < 0:
                        break
                    cursor = hit + 1
                    offset = hit - anchor_offset
                    if offset < 0 or offset + len(code) > len(target) or (base + offset) % 4:
                        continue
                    if not all(target[offset + at:offset + at + len(value)] == value for at, value in fixed_runs):
                        continue
                    actual = target[offset:offset + len(code)]
                    valid = True
                    for relocation in text_relocs:
                        at, kind = relocation['offset'], relocation['kind']
                        keep = {74: 0xFC000000, 82: 0xFFFF0000, 84: 0xFFFF0000}.get(kind)
                        if keep is None:
                            raise ValueError('Unsupported relocation bit mask')
                        expected_word = struct.unpack_from('<I', code, at)[0]
                        actual_word = struct.unpack_from('<I', actual, at)[0]
                        if expected_word & keep != actual_word & keep:
                            valid = False
                            break
                    if not valid:
                        continue
                    match = dict(identity, address=base + offset, bytes=len(code), fixed_bytes=obj['fixed_bytes'],
                                 longest_fixed_run=len(anchor), actual_sha256=sha(actual), relocations_masked=len(text_relocs))
                    matches.append(match)
                    for label in labels:
                        if not 0 <= label['offset'] < len(code):
                            continue
                        symbols.append(dict(address=base + offset + label['offset'], name=label['name'],
                                            visibility=label['visibility'], object_address=base + offset,
                                            symbol_offset=label['offset'], **identity))
            except ValueError as error:
                errors.append(dict(identity, error=str(error)))
    matches, symbols, rejected = refine(objects, matches, symbols, target, base)
    coff_inventory, coff_symbols, coff_errors = recover_coff(iso, files, objects, code_by_object, matches)
    symbols.extend(coff_symbols)
    address_names = collections.defaultdict(set)
    strong_names = collections.defaultdict(set)
    for symbol in symbols:
        address_names[symbol['address']].add(symbol['name'])
        if symbol['strong_object']:
            strong_names[symbol['address']].add(symbol['name'])
    original_rows = []
    for listing in sorted(original_inventory.glob('*.mips.txt')):
        text = listing.read_text()
        header = re.search(r'entry=([0-9A-F]{8}) SHA256=([0-9a-f]{64})', text)
        if not header:
            raise ValueError('Missing original identity in ' + str(listing))
        address = int(header[1], 16)
        raw_body = b''.join(bytes.fromhex(word) for word in re.findall(
            r'^[0-9A-F]{8} ([0-9a-f]{8}) [0-9A-F]{8} ', text, re.M))
        if sha(raw_body) != header[2]:
            raise ValueError('Original listing hash mismatch: ' + str(listing))
        names = sorted(address_names.get(address, set()))
        if names:
            image_offset = 0x800 + address - base
            if image_data[image_offset:image_offset + len(raw_body)] != raw_body:
                raise ValueError('Original body differs from image: ' + str(listing))
            original_rows.append(dict(address=address, original_sha256=header[2], names=names,
                                      strong_names=sorted(strong_names.get(address, set())),
                                      status='single_sdk_symbol_candidate' if len(names) == 1 else 'ambiguous_sdk_symbols'))
    output.mkdir(parents=True)
    report = dict(schema='xport-psyq-sdk-symbols-v1', archive=str(archive), archive_sha256=file_sha(archive),
                  tracks=tracks, cue=cue, volume=iso.volume, iso_file_count=len(files),
                  iso_extensions=dict(collections.Counter(Path(row['path']).suffix.upper() for row in files)),
                  image=str(image), image_sha256=sha(image_data), image_base=base,
                  libraries=libraries, objects=objects, matches=matches, symbols=symbols,
                  coff_objects=coff_inventory, coff_parse_errors=coff_errors,
                  original_function_names=original_rows, rejected_object_candidates=rejected, parse_errors=errors,
                  limitations=['Only main selected executable is scanned; excluded MOVPLAY is not analyzed',
                               'Complete text matched outside conservatively masked whole relocation words',
                               'Resolved imported call targets are checked against strong symbol anchors',
                               'Unresolved relocation expressions and HI/LO destination addresses remain candidates',
                               'Symbol labels can denote blocks or data; candidate does not prove function boundary',
                               'Multiple symbol names or multiple matching locations require review',
                               'No source, native ABI, classification, original export or analysis database is renamed'])
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    (output / 'disc-files.json').write_text(json.dumps(files, indent=2) + '\n', encoding='utf-8')
    with (output / 'function-name-candidates.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(['address', 'strong_names', 'all_candidates', 'original_sha256'])
        for row in original_rows:
            writer.writerow([f"{row['address']:08X}", ' | '.join(row['strong_names']), ' | '.join(row['names']), row['original_sha256']])
    summary = dict(libraries=len(libraries), objects_parsed=len(objects), parse_errors=len(errors),
                   coff_objects_parsed=len(coff_inventory), coff_parse_errors=len(coff_errors),
                   coff_lnk_equivalent_objects=sum(row['equivalent_lnk_text'] for row in coff_inventory),
                   recovered_coff_procedures=len(coff_symbols),
                   object_matches=len(matches), symbol_candidates=len(symbols),
                   original_entries_named=len(original_rows),
                   strong_single_name_entries=sum(len(row['strong_names']) == 1 for row in original_rows),
                   single_name_entries=sum(len(row['names']) == 1 for row in original_rows),
                   rejected_relocation_candidates=len(rejected), output=str(output))
    (output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', required=True, type=Path)
    parser.add_argument('--image', required=True, type=Path)
    parser.add_argument('--original-inventory', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(analyze(args.archive, args.image, args.original_inventory, args.output)))


if __name__ == '__main__':
    main()
