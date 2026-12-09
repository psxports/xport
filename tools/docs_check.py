"""Check live agent contracts and read one bounded technical section"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re


def slug(text):
    text = re.sub(r'[`*]', '', text.lower())
    return re.sub(r'[^\w -]', '', text).replace(' ', '-')


def sections(text):
    result, seen = {}, defaultdict(int)
    rows = text.splitlines(True)
    headings = []
    fenced = False
    for index, line in enumerate(rows):
        if line.startswith('```'):
            fenced = not fenced
            continue
        if fenced:
            continue
        match = re.match(r'^(#{1,6})\s+(.+?)\s*#*\s*$', line)
        if match:
            base = slug(match[2])
            anchor = base + ('-' + str(seen[base]) if seen[base] else '')
            seen[base] += 1
            headings.append((index, len(match[1]), anchor))
    for position, (start, level, anchor) in enumerate(headings):
        end = next((i for i, depth, _ in headings[position + 1:] if depth <= level), len(rows))
        result[anchor] = (start + 1, end, ''.join(rows[start:end]))
    return result


def read_section(root, selection, maximum=12000):
    relative, separator, anchor = selection.partition('#')
    path = (root / relative).resolve()
    if not separator or not path.is_relative_to((root / 'docs').resolve()) or path.suffix != '.md':
        raise ValueError('Use docs/FILE.md#section inside this toolset')
    start, end, content = sections(path.read_text(encoding='utf-8'))[anchor]
    if len(content) > maximum:
        raise ValueError(f'Section has {len(content)} characters; select a subheading or explicitly increase --max-chars; never truncate a contract')
    return {'path': str(path), 'start': start, 'end': end, 'content': content}


def check(root):
    root = Path(root).resolve()
    registry = json.loads((root / 'docs/CONTRACTS.json').read_text(encoding='utf-8'))
    errors, sizes = [], {}
    files = [root / 'AGENTS.md', *sorted((root / 'docs').glob('*.md')),
             *sorted((root / '.cursor/rules').glob('*.mdc'))]
    texts = {path: path.read_text(encoding='utf-8') for path in files}
    builtins = {'doctor', 'decomp', 'refactor', 'enhance', 'stage_sources'}
    deprecated = re.compile(r'\b(?:psx_state_io|spu_state_io|pad_bind_replay|pad_publish_replay|pad_replay_is_bound)\b')
    command = re.compile(r'(?<![\w-])X[ \t]+([a-z_][a-z_0-9]*)')
    paragraphs = defaultdict(list)
    for path, text in texts.items():
        name = path.relative_to(root).as_posix()
        sizes[name] = len(text.encode('utf-8'))
        if deprecated.search(text):
            errors.append({'path': name, 'kind': 'retired_api'})
        for target in re.findall(r'\]\(([^)]+)\)', text):
            target = target.strip('<>')
            if '://' in target:
                continue
            relative, _, fragment = target.partition('#')
            destination = (path.parent / relative).resolve() if relative else path
            if not destination.is_file():
                errors.append({'path': name, 'kind': 'missing_link', 'target': target})
            elif fragment and destination.suffix == '.md' and fragment not in sections(destination.read_text(encoding='utf-8')):
                errors.append({'path': name, 'kind': 'missing_anchor', 'target': target})
            elif re.fullmatch(r'L\d+', fragment):
                if int(fragment[1:]) > len(destination.read_text(encoding='utf-8').splitlines()):
                    errors.append({'path': name, 'kind': 'source_line_out_of_range', 'target': target})
        code, fenced = [], False
        for line in text.splitlines():
            if line.startswith('```'):
                fenced = not fenced
            elif fenced:
                code.append(line)
            else:
                code.extend(re.findall(r'`([^`]+)`', line))
        for tool in [tool for snippet in code for tool in command.findall(snippet)]:
            if tool not in builtins and not (root / 'tools' / (tool + '.py')).is_file():
                errors.append({'path': name, 'kind': 'missing_command', 'command': tool})
        for script in re.findall(r'\btools/([\w./-]+\.py)', text):
            if not (root / 'tools' / script).is_file():
                errors.append({'path': name, 'kind': 'missing_script', 'script': script})
        for paragraph in re.split(r'\n\s*\n', text):
            normalized = ' '.join(paragraph.split())
            if len(normalized) >= 140 and re.search(r'\b(?:must|never|required)\b|do not', normalized, re.I):
                paragraphs[normalized].append(name)
    for paragraph, owners in paragraphs.items():
        if len(owners) > 1:
            errors.append({'kind': 'duplicate_normative_paragraph', 'paths': sorted(set(owners)), 'text': paragraph[:120]})
    for relative, maximum in registry['entrypoint_max_bytes'].items():
        if sizes.get(relative, maximum + 1) > maximum:
            errors.append({'path': relative, 'kind': 'entrypoint_budget', 'maximum': maximum})
    for name, binding in registry['agent_commands'].items():
        path = root / binding['document']
        if not path.is_file() or 'goal' not in path.read_text().lower():
            errors.append({'kind': 'missing_agent_contract', 'command': name})
    for owner in registry['rule_owners'].values():
        if not (root / owner).is_file():
            errors.append({'kind': 'missing_rule_owner', 'path': owner})
    for retired in registry.get('retired_tools', []):
        if (root / 'tools' / retired).exists():
            errors.append({'kind': 'retired_tool_present', 'path': retired})
    return {'status': 'PASS' if not errors else 'FAIL', 'documents': len(files),
            'bytes': sum(sizes.values()), 'entrypoints': {p: sizes.get(p) for p in registry['entrypoint_max_bytes']},
            'errors': errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--section')
    parser.add_argument('--max-chars', type=int, default=12000)
    args = parser.parse_args()
    if args.max_chars < 1:
        parser.error('--max-chars must be positive')
    if args.section:
        try:
            result = read_section(args.root.resolve(), args.section, args.max_chars)
        except (ValueError, KeyError, OSError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False))
        return
    result = check(args.root)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result['status'] == 'PASS' else 1)


if __name__ == '__main__':
    main()
