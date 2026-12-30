"""Compare indexed C/C++ functions with a preserved ZIP, without executing code"""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import zipfile

from source_index import functions, mask_c, KEYWORDS
from xport_project import load_project, atomic_json


# Maximal punctuation tokens distinguish ++ from + + and shifts from comparisons
TOKEN = re.compile(
    r'(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)'
    r'|(?P<literal>(?:u8|u|U|L)?"(?:\\.|[^"\\])*"|(?:u|U|L)?\'(?:\\.|[^\'\\])*\')'
    r'|(?P<raw_prefix>(?:u8|u|U|L)?R")'
    r'|(?P<identifier>[A-Za-z_][A-Za-z_0-9]*)'
    r'|(?P<number>(?:\.?[0-9])(?:[eEpP][+-]|[A-Za-z_0-9.])*)'
    r'|(?P<operator>%:%:|>>=|<<=|->\*|\.\.\.|::|->|\.\*|\+\+|--|<<|>>|<=|>=|==|!=|&&|\|\||\+=|-=|\*=|/=|%=|&=|\^=|\|=|##|<:|:>|<%|%>|%:|[^\s])'
)
IDENTITY = re.compile(r'(?:[A-Za-z_]\w*::)*[A-Za-z_]\w*\Z')
EXTENSIONS = {'.c', '.cpp'}
RESERVED = KEYWORDS | {'class', 'this', 'new', 'delete', 'public', 'private', 'protected',
                       'virtual', 'template', 'typename', 'try', 'catch', 'throw', 'namespace',
                       'using', 'true', 'false', 'nullptr', 'operator', 'mutable', 'friend'}


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def tokens(text):
    text = re.sub(r'\\\r?\n', '', text)
    result = []
    for match in TOKEN.finditer(text):
        if match.lastgroup == 'raw_prefix':
            raise ValueError('Raw C++ strings require AST review; lexical comparison refused')
        if match.lastgroup != 'comment':
            result.append(match.group())
    # Directive line boundaries can change macro meaning even with identical tokens
    directives = []
    for line in text.splitlines():
        if re.match(r'^\s*#', line):
            directives.append(line.strip())
    return result, directives


def rename_tokens(values, renames):
    rules = sorted(((tokens(old)[0], tokens(new)[0]) for old, new in renames.items()),
                   key=lambda item: -len(item[0]))
    result, index = [], 0
    while index < len(values):
        if values[index].startswith(('"', "'", 'L"', 'u"', 'U"', 'u8"')):
            result.append(values[index])
            index += 1
            continue
        for old, new in rules:
            if values[index:index + len(old)] == old:
                result.extend(new)
                index += len(old)
                break
        else:
            result.append(values[index])
            index += 1
    return result


def source_rows(files):
    rows = []
    for path, data in sorted(files.items()):
        text = data.decode('utf-8-sig')
        for item in functions(text, path):
            whole = text[item['start']:item['end']]
            opening = mask_c(whole).find('{')
            signature = tokens(whole[:opening])[0]
            tail = mask_c(text[item['end']:]).lstrip()
            if signature.count('(') != signature.count(')') or tail.startswith(('{', ',')):
                raise ValueError('Unsupported brace initializer/function parse: ' + path + ': ' + item['name'])
            values, directives = tokens(whole[opening:])
            # Use parsed marker invocations, never addresses found in comments/literals
            markers = []
            for i, value in enumerate(values[:-5]):
                if value in ('FUNCTION_MARKER', 'FUNCTION_MARKER_ARGS', 'FF_FUNCTION_MARKER', 'FF_FUNCTION_MARKER_ARGS'):
                    if values[i + 1] == '(' and values[i + 3] == ',':
                        address = re.fullmatch(r'0[xX]([0-9a-fA-F]{8})[uUlL]*', values[i + 2])
                        if address and values[i + 4].startswith('"'):
                            markers.append((json.loads(values[i + 4]), int(address[1], 16)))
            rows.append({'path': path, 'symbol': item['name'], 'line': item['start_line'],
                         'body_sha256': hashlib.sha256(whole[opening:].encode()).hexdigest(),
                         'file_sha256': hashlib.sha256(data).hexdigest(), 'markers': markers,
                         'body': values, 'directives': directives, 'signature': signature})
    return rows


def compare(before_files, after_files, renames):
    before, after = source_rows(before_files), source_rows(after_files)
    if not before:
        raise ValueError('No indexed baseline function definitions; select the correct source/archive prefix')
    owners = {}
    for item in before:
        for marker in set(item['markers']):
            if marker in owners:
                raise ValueError('Duplicate original identity in baseline: ' + str(marker))
            owners[marker] = item['path']
    by_marker, by_name = defaultdict(list), defaultdict(list)
    for item in after:
        for marker in set(item['markers']):
            by_marker[marker].append(item)
        by_name[item['symbol']].append(item)
    results = []
    for old in before:
        candidates = []
        if old['markers']:
            for marker in set(old['markers']):
                candidates.extend(by_marker[marker])
            candidates = list({(r['path'], r['line']): r for r in candidates}.values())
        else:
            target = ''.join(rename_tokens(tokens(old['symbol'])[0], renames))
            candidates = by_name.get(target, [])
        row = {'before': {k: old[k] for k in ('path', 'symbol', 'body_sha256', 'file_sha256')},
               'identities': [{'image': image, 'address': f'0x{address:08X}'} for image, address in old['markers']]}
        if len(candidates) != 1:
            row['result'] = 'missing' if not candidates else 'ambiguous'
        else:
            current = candidates[0]
            row['after'] = {k: current[k] for k in ('path', 'symbol', 'line', 'body_sha256', 'file_sha256')}
            row['markers_preserved'] = set(old['markers']) == set(current['markers'])
            row['signature_tokens_preserved'] = rename_tokens(old['signature'], renames) == current['signature']
            row['body_tokens_preserved'] = (rename_tokens(old['body'], renames) == current['body']
                                            and old['directives'] == current['directives'])
            row['result'] = ('tokens_preserved' if all(row[k] for k in (
                'markers_preserved', 'signature_tokens_preserved', 'body_tokens_preserved')) else 'review_required')
        results.append(row)
    counts = {key: sum(row['result'] == key for row in results)
              for key in ('tokens_preserved', 'review_required', 'missing', 'ambiguous')}
    return {'schema': 1, 'kind': 'STATIC_SOURCE_COMPARISON', 'counts': counts,
            'renames': renames, 'functions': results,
            'current_file_sha256': {path: hashlib.sha256(data).hexdigest() for path, data in after_files.items()},
            'limits': ['Indexed out-of-class/free C/C++ definitions only; inline class bodies, globals, headers, '
                       'build inputs, macros outside bodies and binding/type semantics need separate scoped review',
                       'Includes inactive branches; no preprocessing, AST name resolution, semantic or runtime proof',
                       'Explicit rename maps require binding/collision review; token preservation does not prove equivalence',
                       'Changed/missing functions are review candidates, not permission to revert native migration']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True, help='Existing preserved ZIP; never modified')
    parser.add_argument('--source-root', default='src')
    parser.add_argument('--archive-prefix', default='', help='Optional containing directory inside ZIP')
    parser.add_argument('--file', action='append', default=[], help='Baseline file to select; repeat for one family')
    parser.add_argument('--current-file', action='append', default=[], help='Current destination file; repeat to bound source parsing')
    parser.add_argument('--rename-map', help='Reviewed JSON object: old identifier/qualified name -> new name')
    parser.add_argument('--output', required=True, help='One current JSON report under project status')
    args = parser.parse_args()
    try:
        root, project = load_project()
    except (ValueError, OSError) as error:
        parser.error(str(error))
    source_root = PurePosixPath(args.source_root)
    prefix = PurePosixPath(args.archive_prefix)
    if any(p.is_absolute() or '..' in p.parts or ':' in str(p) for p in (source_root, prefix)):
        parser.error('Source root and archive prefix must be relative paths without parent traversal')
    source = (root / str(source_root)).resolve()
    output = (root / args.output).resolve()
    status = (root / project['paths']['status']).resolve()
    baseline = (root / args.baseline).resolve()
    if not source.is_relative_to(root.resolve()) or not output.is_relative_to(status) or output.suffix != '.json':
        parser.error('Source must stay inside project; output must be JSON under project status')
    if output == baseline or (args.rename_map and output == (root / args.rename_map).resolve()):
        parser.error('Output cannot replace an input')
    try:
        renames = json.loads((root / args.rename_map).read_text(encoding='utf-8-sig')) if args.rename_map else {}
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if not isinstance(renames, dict) or any(not isinstance(v, str) or not IDENTITY.fullmatch(k)
                                           or not IDENTITY.fullmatch(v)
                                           or any(part in RESERVED for part in (k + '::' + v).split('::'))
                                           for k, v in renames.items()):
        parser.error('Rename map must contain identifiers or qualified names only')
    try:
        before = {}
        with zipfile.ZipFile(baseline) as archive:
            for member in archive.infolist():
                path = PurePosixPath(member.filename)
                if path.is_absolute() or '..' in path.parts or ':' in str(path):
                    raise ValueError('Unsafe archive member: ' + member.filename)
                if not path.is_relative_to(prefix):
                    continue
                relative = path.relative_to(prefix)
                if relative.is_relative_to(source_root) and relative.suffix in EXTENSIONS:
                    key = relative.as_posix()
                    if args.file and key not in args.file:
                        continue
                    if key in before:
                        raise ValueError('Duplicate baseline member: ' + key)
                    before[key] = archive.read(member)
        if set(args.file) - set(before):
            raise ValueError('Requested baseline files missing: ' + str(sorted(set(args.file) - set(before))))
        paths = [(root / name).resolve() for name in args.current_file] if args.current_file else source.rglob('*')
        after = {}
        for path in paths:
            if args.current_file and (not path.is_file() or not path.is_relative_to(source) or path.suffix not in EXTENSIONS):
                raise ValueError('Current files must be existing C/C++ sources under the chosen source root')
            if path.is_file() and path.suffix in EXTENSIONS:
                after[path.relative_to(root).as_posix()] = path.read_bytes()
        report = compare(before, after, renames)
        report['baseline'] = str(baseline)
        report['baseline_sha256'] = file_sha256(baseline)
        atomic_json(output, report)
    except (ValueError, OSError, zipfile.BadZipFile) as error:
        parser.error(str(error))
    print(json.dumps({'kind': report['kind'], 'counts': report['counts'], 'output': str(output)}))
    raise SystemExit(1 if any(report['counts'][key] for key in ('review_required', 'missing', 'ambiguous')) else 0)


if __name__ == '__main__':
    main()
