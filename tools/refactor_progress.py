"""Count superficial C cleanup against a preserved source archive, without validation"""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile
import zipfile

from xport_project import load_project


COUNT_KEYS = ('F', 'R', 'P', 'S')
POINTER_NAMES = frozenset(('psx_addr', 'xport_guest_ptr', 'xport_guest_cptr'))


SCALAR_NAMES = frozenset(('r_u8', 'r_u16', 'r_u32', 'r_s8', 'r_s16', 'r_s32',
                          'w_u8', 'w_u16', 'w_u32'))
ADDRESS_NAME = re.compile(r'[A-Za-z_][A-Za-z_0-9]*_[0-9A-Fa-f]{8}(?:_[A-Za-z_0-9]+)?\Z')
LEXEME = re.compile(
    r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\])*"|'
    r"'(?:\\[\s\S]|[^'\\])*'|[A-Za-z_][A-Za-z_0-9]*|->|[^\s]"
)


def implementation_path(name, source_root, direct_c=False):
    path = PurePosixPath(name)
    return (not path.is_absolute() and '..' not in path.parts
            and path.is_relative_to(source_root) and path.suffix in ('.c', '.cpp')
            and (not direct_c or (path.parent == source_root and path.suffix == '.c')))


def scratchpad_references(tokens):
    # Count direct base references, excluding unevaluated operands and declarations
    ignored = set()
    unevaluated = {'sizeof', '_Alignof', 'alignof', '__alignof', '__alignof__'}
    types = {'extern', 'static', 'const', 'volatile', 'unsigned', 'signed', 'int',
             'char', 'short', 'long', 'uint8', 'uint16', 'uint32', 'uint64',
             'uint8_t', 'uint16_t', 'uint32_t', 'uint64_t'}
    for idx, token in enumerate(tokens):
        if token not in unevaluated or idx + 1 >= len(tokens):
            continue
        end = idx + 1
        if tokens[end] == '(':
            depth = 1
            end += 1
            while end < len(tokens) and depth:
                depth += (tokens[end] == '(') - (tokens[end] == ')')
                end += 1
        else:
            while end < len(tokens) and tokens[end] in ('*', '&', '+', '-', '!', '~'):
                end += 1
            end += 1
            while end < len(tokens) and tokens[end] in ('[', '.', '->'):
                if tokens[end] == '[':
                    depth = 1
                    end += 1
                    while end < len(tokens) and depth:
                        depth += (tokens[end] == '[') - (tokens[end] == ']')
                        end += 1
                else:
                    end += 2
        ignored.update(range(idx + 1, end))
    result = 0
    for idx, token in enumerate(tokens):
        if token != 'SCRATCHPAD' or idx in ignored or (idx and tokens[idx - 1] in ('.', '->')):
            continue
        begin = idx - 1
        while begin >= 0 and tokens[begin] not in (';', '{', '}'):
            begin -= 1
        prefix = tokens[begin + 1:idx]
        declaration = prefix and prefix[0] in types and '=' not in prefix and '(' not in prefix
        if not declaration:
            result += 1
    return result


def progress_values(before, current):
    denominator = sum(before[key] for key in COUNT_KEYS)
    remaining = sum(current[key] for key in COUNT_KEYS)
    raw = 100 * (1 - remaining / denominator) if denominator else None
    percent = round(raw) if raw is not None else None
    display = str(percent) if percent is not None else None
    title = 'refactor: ' + (display + '%' if display is not None else 'unavailable')
    return {'percent': percent, 'remaining_sites': remaining, 'chat_title': title}


def baseline_files(path, source_root, archive_prefix=None, direct_c=False):
    files = {}
    def selected_name(name):
        candidate = PurePosixPath(name)
        if candidate.is_absolute() or '..' in candidate.parts:
            return None
        if archive_prefix is not None:
            if not candidate.is_relative_to(archive_prefix):
                return None
            candidate = candidate.relative_to(archive_prefix)
        return candidate.as_posix() if implementation_path(candidate.as_posix(), source_root, direct_c) else None

    def add(name, data):
        name = selected_name(name)
        if name is None:
            return
        if name in files:
            raise ValueError('Baseline has duplicate source members: ' + name)
        files[name] = data
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for member in archive.infolist():
                if not member.is_dir() and selected_name(member.filename) is not None:
                    add(member.filename, archive.read(member))
        kind = 'ZIP'
    else:
        with tarfile.open(path, 'r:*') as archive:
            for member in archive.getmembers():
                if member.isfile() and selected_name(member.name) is not None:
                    add(member.name, archive.extractfile(member).read())
        kind = 'TAR'
    return files, kind


def source_counts(data):
    # Join translation-phase line splices before recognizing comments and tokens
    source = re.sub(r'\\\r?\n', '', data.decode('utf-8-sig'))
    lexemes = [match for match in LEXEME.finditer(source)
               if not match.group().startswith(('//', '/*', '"', "'"))]
    tokens = [match.group() for match in lexemes]
    scalars = sum(token in SCALAR_NAMES and tokens[idx + 1:idx + 2] == ['(']
                  for idx, token in enumerate(tokens))

    # Definitions must be at file scope, outside preprocessing directives
    directives = list(re.finditer(r'(?m)^[ \t]*#[^\n]*', source))
    directive_idx = 0
    declarations = []
    for match in lexemes:
        while directive_idx < len(directives) and directives[directive_idx].end() <= match.start():
            directive_idx += 1
        if directive_idx == len(directives) or match.start() < directives[directive_idx].start():
            declarations.append(match.group())
    functions = []
    depth = 0
    idx = 0
    while idx < len(declarations):
        token = declarations[idx]
        if depth == 0 and ADDRESS_NAME.fullmatch(token) and declarations[idx + 1:idx + 2] == ['(']:
            end = idx + 2
            parentheses = 1
            while end < len(declarations) and parentheses:
                parentheses += (declarations[end] == '(') - (declarations[end] == ')')
                end += 1
            if parentheses == 0 and declarations[end:end + 1] == ['{']:
                functions.append(token)
        if token == '{':
            depth += 1
        elif token == '}':
            depth -= 1
        idx += 1
    return {'F': len(functions), 'R': scalars,
            'P': sum(token in POINTER_NAMES and tokens[idx + 1:idx + 2] == ['('] for idx, token in enumerate(tokens)),
            'S': scratchpad_references(tokens), 'address_named_definitions': functions}


def inventory(files):
    counts = dict.fromkeys(COUNT_KEYS, 0)
    counts.update(file_count=len(files), nonzero_files={})
    identities = []
    for name, data in sorted(files.items()):
        identities.append(name + ':' + hashlib.sha256(data).hexdigest())
        row = source_counts(data)
        for key in COUNT_KEYS:
            counts[key] += row[key]
        if any(row[key] for key in COUNT_KEYS):
            counts['nonzero_files'][name] = row
    counts['source_set_sha256'] = hashlib.sha256('\n'.join(identities).encode()).hexdigest()
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True, help='Preserved pre-refactoring ZIP or TAR, regardless of extension')
    parser.add_argument('--source-root', default='src', help='Game-owned C source directory')
    parser.add_argument('--archive-prefix', help='Explicit enclosing directory inside the unchanged baseline archive')
    parser.add_argument('--direct-c', action='store_true', help='Preserve a legacy direct source-root/*.c scope without nested files or C++')
    parser.add_argument('--output', required=True, help='Current accounting JSON under status')
    args = parser.parse_args()
    root, project = load_project()
    source_root = PurePosixPath(args.source_root)
    if source_root.is_absolute() or '..' in source_root.parts:
        parser.error('Source root must be project-relative')
    archive_prefix = PurePosixPath(args.archive_prefix) if args.archive_prefix else None
    if archive_prefix is not None and (archive_prefix.is_absolute() or '..' in archive_prefix.parts):
        parser.error('Archive prefix must be a safe relative directory')
    baseline = (root / args.baseline).resolve()
    output = (root / args.output).resolve()
    status_root = (root / project['paths']['status']).resolve()
    if not output.is_relative_to(status_root) or output.suffix != '.json':
        parser.error('Output must be a JSON file under project status')
    files, archive_format = baseline_files(baseline, source_root, archive_prefix, args.direct_c)
    before = inventory(files)
    if not before['file_count']:
        parser.error('Baseline contains no implementation files in the chosen scope')
    candidates = (root / source_root).glob('*.c') if args.direct_c else (root / source_root).rglob('*')
    current = inventory({path.relative_to(root).as_posix(): path.read_bytes()
                         for path in candidates
                         if path.is_file() and path.suffix in ('.c', '.cpp')})
    progress = progress_values(before, current)
    report = {
        'schema': 2,
        'purpose': 'Superficial cleanup accounting only; no structural, semantic or runtime acceptance',
        'scope': source_root.as_posix() + ('/*.c; fixed legacy direct C scope' if args.direct_c else '/**/*.{c,cpp}; all game implementation files, including new modules'),
        'scope_mode': 'direct-c' if args.direct_c else 'recursive-implementations',
        'archive_prefix': archive_prefix.as_posix() if archive_prefix is not None else None,
        'exclusions': 'Headers, shared SDK/tooling, original exports and generated status evidence',
        'lexical_rules': 'UTF-8 C; join line splices; exclude comments and string/character literals; '
                         'count scalar identifier followed by (; include inactive branches; '
                         'count address-derived function definitions at file scope, excluding directives; '
                         'P counts psx_addr/xport_guest_ptr/xport_guest_cptr sites; S counts direct SCRATCHPAD base references, '
                         'excluding unevaluated operands/simple declarations; no alias tracking or address classification; '
                         'native geometry_workspace.scratch is not PS1 SCRATCHPAD',
        'formula': 'round(100 * (1 - (F + R + P + S) / (F0 + R0 + P0 + S0))); no clamping; null if denominator is zero',
        'count_categories': {'F': 'address-derived definitions', 'R': 'scalar access sites', 'P': 'psx_addr/xport_guest_ptr/xport_guest_cptr sites', 'S': 'direct PS1 SCRATCHPAD references'},
        'pointer_boundary_names': sorted(POINTER_NAMES),
        'baseline_format': archive_format,
        'baseline_archive': baseline.relative_to(root).as_posix(),
        'baseline_archive_sha256': hashlib.sha256(baseline.read_bytes()).hexdigest(),
        'baseline': before,
        'current': current,
        **progress,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes((json.dumps(report, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    print(json.dumps({**{key + '0': before[key] for key in COUNT_KEYS},
                      **{key: current[key] for key in COUNT_KEYS}, **progress}, ensure_ascii=False))


if __name__ == '__main__':
    main()
