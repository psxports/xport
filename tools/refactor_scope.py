"""Find a bounded refactor family from current sources without refreshing SQL"""

import argparse
from collections import Counter
import hashlib
import json
from io import BytesIO
from pathlib import Path
import re
import subprocess
import time

from source_index import functions, mask_c, PARSER_VERSION
from xport_project import load_project


def index_files(root, paths):
    paths = list(paths)
    if any('\n' in path or '\r' in path for path in paths):
        raise ValueError('Index paths must not contain line breaks')
    if not paths:
        return {}
    result = subprocess.run(
        ['git', '-C', str(root), 'cat-file', '--batch'],
        input=''.join(':' + path + '\n' for path in paths).encode('utf-8'),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    stream = BytesIO(result.stdout)
    files = {}
    for path in paths:
        header = stream.readline().split()
        if len(header) != 3 or header[1] != b'blob':
            raise ValueError('No unique staged blob: ' + path)
        size = int(header[2])
        files[path] = stream.read(size)
        if len(files[path]) != size or stream.read(1) != b'\n':
            raise ValueError('Incomplete staged blob: ' + path)
    return files


def scan(files, symbols=(), literals=(), include_callers=False, cache=None):
    signature = {
        'parser': PARSER_VERSION,
        'parser_sha256': hashlib.sha256(Path(__file__).with_name('source_index.py').read_bytes()).hexdigest(),
        'tool_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    prior = cache.get('files', {}) if cache and cache.get('signature') == signature else {}
    if not isinstance(prior, dict):
        prior = {}
    current = {}
    rows = []
    file_hashes = {}
    parsed_files = 0
    for path, data in sorted(files.items()):
        file_hashes[path] = hashlib.sha256(data).hexdigest()
        text = data.decode('utf-8-sig').replace('\r\n', '\n')
        entry = prior.get(path, {})
        if not isinstance(entry, dict) or not isinstance(entry.get('functions'), list):
            entry = {}
        if entry.get('file_sha256') != file_hashes[path]:
            parsed_files += 1
            templates = []
            for item in functions(text, path):
                code = mask_c(text[item['start']:item['end']])
                body = code[code.find('{') + 1:]
                calls = sorted(set(re.findall(r'\b([A-Za-z_]\w*(?:::\w+)*)\s*\(', body)))
                templates.append({
                    'source': path, 'symbol': item['name'],
                    'start': item['start'], 'end': item['end'],
                    'start_line': item['start_line'], 'end_line': item['end_line'],
                    'current_body_sha256': item['sha256'],
                    'declared_identities': [{'image': image, 'address': hex(address)}
                                            for address, image in item['markers']],
                    'identifiers': item['identifiers'], 'named_calls': calls,
                })
            entry = {'file_sha256': file_hashes[path], 'functions': templates}
        current[path] = entry
        for template in entry['functions']:
            whole = text[template['start']:template['end']]
            candidates = [literal for literal in literals if literal in whole]
            code = mask_c(whole) if candidates else ''
            rows.append(dict(template, identifiers=set(template['identifiers']),
                             matched_literals=[literal for literal in candidates if literal in code]))
    defined = {row['symbol'] for row in rows}
    counts = Counter(row['symbol'] for row in rows)
    missing = sorted(set(symbols) - defined)
    if missing:
        raise ValueError('Undefined requested symbols: ' + ', '.join(missing))
    roots = [row for row in rows if row['symbol'] in symbols or row['matched_literals']]
    root_names = {row['symbol'] for row in roots}
    selected = [row for row in rows if row in roots or
                (include_callers and row['identifiers'] & root_names)]
    result = []
    for row in selected:
        item = {key: value for key, value in row.items()
                if key not in ('identifiers', 'named_calls', 'start', 'end')}
        item['known_direct_callees'] = sorted(set(row['named_calls']) & defined)
        item['referenced_roots'] = sorted(row['identifiers'] & root_names)
        item['selection'] = 'root' if row in roots else 'identifier reference to root'
        result.append(item)
    if cache is not None:
        cache.clear()
        cache.update(signature=signature, files=current)
    return {
        'schema': 1, 'kind': 'STATIC_REFACTOR_SCOPE', 'parser': PARSER_VERSION,
        'source_files': len(files), 'indexed_functions': len(rows),
        'parsed_files': parsed_files, 'reused_files': len(files) - parsed_files,
        'selected_functions': len(result), 'requested_symbols': list(symbols),
        'ambiguous_symbols': sorted(name for name, count in counts.items() if count > 1),
        'requested_literals': list(literals), 'include_callers': include_callers,
        'file_sha256': file_hashes, 'functions': result,
        'limits': [
            'Read-only source inventory; no source, SQL or acceptance updates',
            'Identifier references are conservative; named calls exclude indirect resolution',
            'Shared parser covers free/out-of-class definitions, not inline class bodies',
            'Conditional and #if 0 definitions remain in the physical source inventory',
            'Body identities and projections do not prove semantics or runtime behavior',
            'Headers, build inputs and original/indirect contracts need separate affected review',
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project')
    parser.add_argument('--symbol', action='append', default=[])
    parser.add_argument('--literal', action='append', default=[])
    parser.add_argument('--callers', action='store_true')
    parser.add_argument('--output')
    parser.add_argument('--cache', help='One replaceable metadata cache; contains no source bodies')
    args = parser.parse_args()
    if not args.symbol and not args.literal:
        parser.error('Select at least one --symbol or --literal')
    root, _ = load_project(args.project)
    def report_path(value):
        if not value:
            return None
        path = (root / value).resolve()
        if (root / 'status').resolve() not in path.parents or path.suffix.lower() != '.json':
            parser.error('Report/cache must be a JSON path below project status')
        return path
    output = report_path(args.output)
    cache_path = report_path(args.cache)
    if cache_path and cache_path == output:
        parser.error('Report and cache paths must differ')
    cache = {}
    if cache_path and cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding='utf-8'))
            if not isinstance(cache, dict):
                cache = {}
        except (ValueError, OSError):
            cache = {}
    start = time.perf_counter()
    files = {path.relative_to(root).as_posix(): path.read_bytes()
             for path in (root / 'src').rglob('*')
             if path.is_file() and path.suffix.lower() in ('.c', '.cpp')}
    try:
        report = scan(files, args.symbol, args.literal, args.callers, cache)
    except ValueError as error:
        parser.error(str(error))
    report['elapsed_seconds'] = round(time.perf_counter() - start, 3)
    if cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, ensure_ascii=False) + '\n', encoding='utf-8')
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                          encoding='utf-8')
        print(json.dumps({key: report[key] for key in
                          ('source_files', 'indexed_functions', 'selected_functions',
                           'parsed_files', 'reused_files', 'elapsed_seconds')}
                          | {'output': str(output)}))
    else:
        print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
