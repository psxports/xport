"""Find byte-bound PsyQ object candidates without loading or decompiling code."""
import argparse
import hashlib
import json
from pathlib import Path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def literal_runs(tokens):
    runs = []
    start = 0
    current = bytearray()
    for offset, token in enumerate(tokens + ['??']):
        if token == '??':
            if current:
                runs.append((start, bytes(current)))
                current.clear()
        else:
            if not current:
                start = offset
            current.append(int(token, 16))
    return runs


def match(catalog, source, base):
    raw = source.read_bytes()
    patterns = {}
    inputs = []
    skipped = 0
    for path in sorted(catalog.glob('[0-9]*/*.json')):
        data = path.read_bytes()
        inputs.append(dict(path=str(path.relative_to(catalog)), sha256=digest(data)))
        for row in json.loads(data):
            if not isinstance(row, dict) or 'sig' not in row:
                continue
            tokens = row['sig'].upper().split()
            if any(token != '??' and (len(token) != 2 or any(c not in '0123456789ABCDEF' for c in token)) for token in tokens):
                raise ValueError('Unsupported catalog token in ' + str(path))
            runs = literal_runs(tokens)
            if sum(len(value) for _, value in runs) < 8:
                skipped += 1
                continue
            key = ' '.join(tokens)
            item = patterns.setdefault(key, dict(tokens=tokens, runs=runs, identities=[]))
            item['identities'].append(dict(version=path.parent.name, library=path.name,
                                           object=row['name'], labels=row.get('labels', [])))
    matches = []
    for item in patterns.values():
        length = len(item['tokens'])
        anchor_offset, anchor = max(item['runs'], key=lambda pair: len(pair[1]))
        cursor = 0
        while True:
            hit = raw.find(anchor, cursor)
            if hit < 0:
                break
            cursor = hit + 1
            offset = hit - anchor_offset
            if offset < 0 or offset + length > len(raw) or (base + offset) % 4:
                continue
            if not all(raw[offset + start:offset + start + len(value)] == value for start, value in item['runs']):
                continue
            pattern = bytes(0 if token == '??' else int(token, 16) for token in item['tokens'])
            mask = bytes(0 if token == '??' else 255 for token in item['tokens'])
            # Independently check every masked byte before saving a candidate
            actual = raw[offset:offset + length]
            if any((a & m) != (p & m) for a, p, m in zip(actual, pattern, mask)):
                raise RuntimeError('Masked-byte verification failed')
            matches.append(dict(address=base + offset, file_offset=offset, bytes=length,
                                original_sha256=digest(actual), pattern=pattern.hex(), mask=mask.hex(),
                                identities=item['identities']))
    return dict(schema='xport-raw-psyq-candidates-v1', input=str(source), input_sha256=digest(raw),
                candidate_base=base, catalog=str(catalog), catalog_inputs=inputs,
                unique_patterns=len(patterns), skipped_weak_patterns=skipped,
                matches=sorted(matches, key=lambda row: (row['address'], row['bytes'])),
                classification_status='Unreviewed candidates; no SDK exclusions authorized',
                limitations=['No GP assumptions or pseudocode', 'No image-specific signature patches applied',
                             'Object labels can denote internal blocks or data, not independent functions',
                             'Conflicting identities and wrapper ABI require review'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--base', type=lambda value: int(value, 0), required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError('Refusing to overwrite evidence')
    report = match(args.catalog, args.input, args.base)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf8')
    print(json.dumps(dict(input=str(args.input), matched_objects=len(report['matches']),
                          unique_patterns=report['unique_patterns'], output=str(args.output))))


if __name__ == '__main__':
    main()
