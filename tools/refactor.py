"""Reviewed mechanical edits, bounded refactor checks and batch closure; no semantic acceptance"""

from collections import Counter
import hashlib
import os
from pathlib import Path
import re
import tempfile

from source_index import functions, mask_c, matching


def write_atomic(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def check_bindings(root, contract, limit=10):
    root = Path(root).resolve()
    rows = contract.get('current_bindings', contract.get('bindings', []))
    if not rows:
        raise ValueError('Selected contract has no explicit function bindings')
    issues = []
    cache = {}
    for row in rows:
        relative = row['source']
        path = (root / relative).resolve()
        if not path.is_relative_to(root / 'src'):
            raise ValueError('Binding escapes source tree: ' + relative)
        if relative not in cache:
            text = path.read_text(encoding='utf-8-sig') if path.is_file() else ''
            cache[relative] = functions(text, relative)
        matches = [f for f in cache[relative] if f['name'] == row['symbol']]
        if len(matches) != 1:
            issues.append({'source': relative, 'symbol': row['symbol'], 'matches': len(matches)})
        elif matches[0]['sha256'] != row['body_sha256']:
            issues.append({'source': relative, 'symbol': row['symbol'], 'reason': 'body_changed'})
    for relative, expected in contract.get('source_sha256', {}).items():
        path = (root / relative).resolve()
        if not path.is_relative_to(root / 'src'):
            raise ValueError('File binding escapes source tree: ' + relative)
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            issues.append({'source': relative, 'reason': 'file_changed_or_missing'})
    total = len(issues)
    arities = contract.get('checks', {}).get('signature_arities')
    calls = check_call_arities(root, arities, limit) if arities else None
    if calls:
        total += calls['issue_count']
        issues.extend(calls['issues'])
    return {'checked_functions': len(rows), 'checked_files': len(cache),
            'checked_references': calls['checked_references'] if calls else None,
            'issue_count': total, 'issues': issues[:limit],
            'truncated': total > limit,
            'limits': 'Body/file identities only; no ABI, semantic or runtime acceptance'}


def select_contract(plan, selector):
    families = plan['families']
    family = (families[plan['current_family']] if isinstance(families, dict)
              else next(f for f in families if f['id'] == plan['current_family']))
    value = family
    for key in selector.split('.'):
        if not key or not isinstance(value, dict) or key not in value:
            raise ValueError('Unknown contract selector: ' + selector)
        value = value[key]
    if not isinstance(value, dict):
        raise ValueError('Contract must be an object')
    return value


def check_call_arities(root, arities, limit=10):
    from index_access import arguments

    pattern = re.compile(r'\b(' + '|'.join(re.escape(n) for n in arities) + r')\b')
    issues = []
    checked = 0
    for path in (Path(root) / 'src').rglob('*'):
        if path.suffix not in ('.c', '.h', '.cpp', '.hpp'):
            continue
        text = path.read_text(encoding='utf-8-sig')
        masked = mask_c(text)
        records = {m.end() - 1 for m in re.finditer(
            r'\b(?:struct|union|class)\s*(?:[A-Za-z_]\w*\s*)?\{', masked)}
        cursor = 0
        braces = []
        for token in pattern.finditer(masked):
            while cursor < token.start():
                if masked[cursor] == '{':
                    braces.append(cursor)
                elif masked[cursor] == '}' and braces:
                    braces.pop()
                cursor += 1
            left = token.start() - 1
            while left >= 0 and masked[left].isspace():
                left -= 1
            if left >= 0 and (masked[left] == '.' or masked[max(0, left - 1):left + 1] == '->'):
                continue
            pos = token.end()
            while pos < len(masked) and masked[pos].isspace():
                pos += 1
            if braces and braces[-1] in records and (pos == len(masked) or masked[pos] != '('):
                begin = max(braces[-1], masked.rfind(';', braces[-1], token.start())) + 1
                prefix = re.sub(r'\b(?:public|protected|private)\s*:', '', masked[begin:token.start()])
                if not re.search(r'[=:]', prefix):
                    continue
            actual = None
            if pos < len(masked) and masked[pos] == '(':
                end = matching(masked, pos, '(', ')')
                args = arguments(text[pos:end + 1], 0, complete=True)
                actual = 0 if args in ([''], ['void']) else len(args)
            checked += 1
            if actual != arities[token.group()]:
                issues.append({'source': path.relative_to(root).as_posix(), 'symbol': token.group(),
                               'line': text.count('\n', 0, token.start()) + 1,
                               'expected': arities[token.group()], 'actual': actual})
    return {'checked_references': checked, 'issue_count': len(issues), 'issues': issues[:limit],
            'truncated': len(issues) > limit,
            'limits': 'Lexical argument counts and bare references only, not type/linkage/ABI acceptance'}


def compact_progress(report, previous=None):
    keys = ('F', 'R', 'P', 'S')
    counts = {key: report['current'][key] for key in keys}
    return {'progress': f"{report['percent']}% — " + ' / '.join(f'{k}{counts[k]}' for k in keys),
            'counts': counts, 'percent': report['percent'], 'chat_title': report['chat_title'],
            'delta': {k: counts[k] - previous['current'][k] for k in keys} if previous else None}


def apply_edits(root, requests, *, apply=False):
    """Apply reviewed literal edits in memory first; requests need exact raw file identities"""
    root = Path(root).resolve()
    prepared = {}
    for request in requests:
        path = (root / request['source']).resolve()
        if not path.is_relative_to(root / 'src') or path.suffix not in ('.c', '.h', '.cpp', '.hpp'):
            raise ValueError('Edit target must be a project source file')
        if path in prepared:
            raise ValueError('Use one request per source file')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != request['sha256']:
            raise ValueError('Source changed: ' + request['source'])
        normalization = request.get('normalize_newlines')
        if normalization not in (None, 'lf', 'crlf'):
            raise ValueError('normalize_newlines must be lf or crlf')
        if normalization is None and b'\r\n' in raw and b'\n' in raw.replace(b'\r\n', b''):
            raise ValueError('Mixed newlines need explicit normalization scope: ' + request['source'])
        text = raw.decode('utf-8').replace('\r\n', '\n')
        before = text
        substitutions = 0
        for scope in request['scopes']:
            start, end = 0, len(text)
            if scope.get('symbol'):
                matches = [f for f in functions(text, request['source']) if f['name'] == scope['symbol']]
                if len(matches) != 1:
                    raise ValueError('Ambiguous/missing scope: ' + scope['symbol'])
                start, end = matches[0]['start'], matches[0]['end']
            fragment = text[start:end]
            for edit in scope['replacements']:
                old, new, count = edit['old'], edit['new'], edit['count']
                if not old or old == new or type(count) is not int or count < 1:
                    raise ValueError('Replacement needs distinct text and positive exact count')
                if fragment.count(old) != count:
                    raise ValueError('Replacement count mismatch: ' + request['source'])
                positions = []
                cursor = 0
                for _ in range(count):
                    pos = fragment.index(old, cursor)
                    positions.append(pos)
                    cursor = pos + len(old)
                rewritten = fragment
                for pos in reversed(positions):
                    rewritten = rewritten[:pos] + new + rewritten[pos + len(old):]
                inverse = rewritten
                for ordinal, pos in reversed(list(enumerate(positions))):
                    current = pos + ordinal * (len(new) - len(old))
                    if inverse[current:current + len(new)] != new:
                        raise ValueError('Inverse projection failed')
                    inverse = inverse[:current] + old + inverse[current + len(new):]
                if inverse != fragment:
                    raise ValueError('Inverse projection changed source')
                fragment = rewritten
                substitutions += count
            text = text[:start] + fragment + text[end:]
        newline = ('\r\n' if normalization == 'crlf' else '\n') if normalization else ('\r\n' if b'\r\n' in raw else '\n')
        output = text.replace('\n', newline).encode('utf-8')
        prior = {}
        for f in functions(before, request['source']):
            prior.setdefault(f['name'], []).append(f)
        changed = []
        for f in functions(text, request['source']):
            candidates = prior.get(f['name'], [])
            unchanged = next((i for i, old in enumerate(candidates) if old['sha256'] == f['sha256']), None)
            if unchanged is not None:
                candidates.pop(unchanged)
            else:
                changed.append(f)
        remaining = Counter(f['name'] for f in changed)
        bindings = []
        for f in changed:
            candidates = prior.get(f['name'], [])
            previous = candidates[0] if len(candidates) == 1 and remaining[f['name']] == 1 else None
            binding = {'source': request['source'], 'symbol': f['name'],
                       'body_sha256': f['sha256'], 'markers': f['markers'],
                       'before_body_sha256': previous['sha256'] if previous else None}
            if candidates and previous is None:
                binding['ambiguous_predecessor'] = True
            bindings.append(binding)
        prepared[path] = (raw, output, {'source': request['source'],
                                      'before_source_sha256': request['sha256'],
                                      'source_sha256': hashlib.sha256(output).hexdigest(),
                                      'substitutions': substitutions, 'bindings': bindings})
    # validate the entire batch before writing any file
    for path, (raw, output, _) in prepared.items():
        if path.read_bytes() != raw:
            raise ValueError('Source changed during preparation: ' + str(path))
    written = []
    if apply:
        try:
            for path, (raw, output, _) in prepared.items():
                if path.read_bytes() != raw:
                    raise ValueError('Source changed before write: ' + str(path))
                written.append(path)
                write_atomic(path, output)
        except Exception:
            for path in reversed(written):
                raw, output, _ = prepared[path]
                # preserve any observed concurrent external edit during rollback
                if path.read_bytes() == output:
                    write_atomic(path, raw)
            raise
    rows = [row for _, _, row in prepared.values()]
    return {'applied': apply, 'files': len(rows),
            'substitutions': sum(row['substitutions'] for row in rows), 'results': rows,
            'limits': 'Exact text/count/identity projections only; semantic scope must be reviewed before apply'}


import argparse
from contextlib import closing
import json
import sqlite3
import subprocess
import sys
import time

from xport_project import load_project
from xport_process import normalized_environment


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def run_index(arguments):
    import index_access

    arguments = list(arguments)
    if not any(a == '--limit' or a.startswith('--limit=') for a in arguments):
        arguments.extend(['--limit', '10'])
    previous = sys.argv
    try:
        sys.argv = [str(Path(__file__)) + ' index', *arguments]
        return index_access.main()
    finally:
        sys.argv = previous


def run_checked(root, argv):
    result = subprocess.run(argv, cwd=root, capture_output=True, text=True,
                            encoding='utf-8', timeout=120, env=normalized_environment(),
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise SystemExit(json.dumps({'status': 'failed', 'command': argv[0:3],
                                     'details': (result.stderr or result.stdout)[-2000:]}, ensure_ascii=False))
    return result


def finish_batch(root, plan, contract, args, bindings, refresh):
    from project_context import put

    bindings = check_bindings(root, contract)
    if bindings['issue_count']:
        raise SystemExit(json.dumps({'status': 'changed_during_refresh', **bindings}))

    progress_path = root / 'status/refactoring/progress.json'
    previous = read_json(progress_path) if progress_path.exists() else None
    baseline = plan['baseline']
    if hashlib.sha256((root / baseline['path']).read_bytes()).hexdigest() != baseline['sha256']:
        raise SystemExit('Preserved baseline identity changed')
    command = [sys.executable, '-B', str(Path(args.sdk_tools) / 'xport.py'),
               '--project', str(root), 'refactor_progress', '--baseline', baseline['path'], '--source-root', 'src',
               '--output', 'status/refactoring/progress.json']
    if previous and previous.get('scope_mode') == 'direct-c':
        command.append('--direct-c')
    if previous and previous.get('archive_prefix'):
        command.extend(['--archive-prefix', previous['archive_prefix']])
    run_checked(root, command)
    progress = read_json(progress_path)
    compact = compact_progress(progress, previous)
    observed = dict(bindings=bindings, progress=compact, index=refresh,
                    limits='Mechanical identity/count checks only; semantic checks remain in contract; no builds/tests/runtime/staging')
    contract.setdefault('checks', {})['batch_automation'] = observed
    from index_access import write_report
    write_report(root / 'status/refactoring/plan.json', plan)
    evidence = ['status/refactoring/plan.json', 'status/refactoring/progress.json']
    evidence.extend(contract.get('source_files', [])[:14])
    context_key = getattr(args, 'context_key', None) or plan.get('reporting', {}).get('context_key') or 'refactor-native-owners'
    put(root, read_json(root / 'xport-project.json'), key=context_key, kind='task',
        stage='refactor', subsystem='native-state',
        summary=args.summary + '; ' + compact['progress'],
        scope=f"Current family={plan['current_family']}; contract={args.contract}. "
              f"Verified {bindings['checked_functions']} body identities; refreshed access index and fixed-baseline counts. "
              'No semantic/runtime acceptance inferred. Manual scope/checks/limitations remain in selected plan contract. '
              f"Compile policy={plan.get('compile_policy', 'static-only')}; "
              'This command runs no compiler/build/tests/runtime/fixtures/staging.',
        next_step=args.next_step, evidence=evidence)
    return compact


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['cleanup']:
        from refactor_c_cleanup import main as cleanup
        return cleanup(argv[1:])
    if len(argv) >= 3 and argv[0] == '--project' and argv[2] == 'cleanup':
        from refactor_c_cleanup import main as cleanup
        return cleanup(['--project', argv[1], *argv[3:]])
    if argv[:1] == ['index']:
        return run_index(argv[1:])
    if len(argv) >= 3 and argv[0] == '--project' and argv[2] == 'index':
        return run_index(['--project', argv[1], *argv[3:]])
    parser = argparse.ArgumentParser(description=__doc__,
                                     epilog='Index analysis: refactor.py [--project ROOT] index --help')
    parser.add_argument('--project', help='project root or xport-project.json; X supplies current project')
    parser.add_argument('--edits-stdin', action='store_true', help='read scoped hash-bound edit requests as JSON list from stdin; default dry-run')
    parser.add_argument('--apply', action='store_true', help='write --edits-stdin after complete preflight')
    parser.add_argument('--output', help='optional current edit-result JSON under status, with metadata only')
    parser.add_argument('--cached', action='store_true',
                        help='inspect the last cache snapshot without refreshing sources')
    parser.add_argument('--contract', help='dotted contract path within current plan family; fail on stale body/file bindings')
    parser.add_argument('--finish', action='store_true', help='check diff/bindings, refresh once, update progress and current SQL context')
    parser.add_argument('--summary', help='human-reviewed batch outcome for current context')
    parser.add_argument('--next-step', help='next action for current context')
    parser.add_argument('--context-key', help='existing project context key for batch closure; default reporting.context_key or refactor-native-owners')
    args = parser.parse_args(argv)
    if args.finish and (args.cached or not all((args.contract, args.summary, args.next_step))):
        parser.error('--finish requires --contract/--summary/--next-step and cannot use --cached')
    if args.apply and not args.edits_stdin:
        parser.error('--apply requires --edits-stdin')
    if args.output and not args.edits_stdin:
        parser.error('--output requires --edits-stdin')
    if args.edits_stdin and (args.finish or args.cached or args.contract or args.summary or args.next_step):
        parser.error('Edit mode cannot be combined with index/batch closure options')
    root, config = load_project(args.project)
    if args.edits_stdin:
        output = (root / args.output).resolve() if args.output else None
        if output and (not output.is_relative_to(root / 'status') or output.suffix != '.json'):
            parser.error('Edit report must be JSON under project status')
        requests = json.load(sys.stdin)
        if not isinstance(requests, list) or not all(isinstance(r, dict) for r in requests):
            parser.error('Edit input must be a JSON list of source requests')
        result = apply_edits(root, requests, apply=args.apply)
        if output:
            output.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(output, (json.dumps(result, ensure_ascii=True, indent=2) + '\n').encode('utf-8'))
        print(json.dumps({key: result[key] for key in ('applied', 'files', 'substitutions', 'limits')}
                         | {'bindings': sum(len(r['bindings']) for r in result['results']),
                            'details': str(output) if output else None}))
        return

    plan = read_json(root / 'status/refactoring/plan.json')
    tracking = plan.get('access_tracking', {})
    tracking = dict(ranges=[], retired_calls=[], baseline_sites={}, report='status/refactoring/access-tracking.json', limits='Lexical candidate inventory only') | tracking
    sdk_tools = Path(__file__).resolve().parent
    sys.path.insert(0, str(sdk_tools))
    from index_access import address_range, query, read_call_cache, write_report

    contract = select_contract(plan, args.contract) if args.contract else None
    bindings = check_bindings(root, contract) if contract is not None else None
    if bindings and bindings['issue_count']:
        raise SystemExit(json.dumps({'status': 'stale_bindings', **bindings}))
    if args.cached:
        report_path = root / tracking['report']
        saved = read_json(report_path) if report_path.exists() else None
        result = {'status': 'ok', 'cached_snapshot_only': True, 'source_freshness': 'not_rechecked',
                  'index_totals': saved['totals'] if saved else None,
                  'details': tracking['report'] if saved else 'status/refactoring/progress.json'}
        progress_path = root / 'status/refactoring/progress.json'
        if progress_path.exists():
            result.update(compact_progress(read_json(progress_path)))
        if bindings:
            result['bindings'] = bindings
        print(json.dumps(result, ensure_ascii=True))
        return
    if args.finish:
        run_checked(root, ['git', '-c', 'core.whitespace=cr-at-eol', 'diff', '--check'])

    started = time.perf_counter()
    refresh_path = root / 'status/refactoring/index-refresh.json'
    if not args.cached:
        result = subprocess.run(
            [sys.executable, '-B', str(sdk_tools / 'index_access.py'),
             '--project', str(root), '--refresh-only', '--output', str(refresh_path)],
            cwd=root, capture_output=True, text=True, encoding='utf-8', timeout=120,
            env=normalized_environment(),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            raise SystemExit(result.stderr or result.stdout or 'access refresh failed')
    refresh_seconds = time.perf_counter() - started
    refresh = read_json(refresh_path) if refresh_path.exists() else None
    cache = root / config.get('paths', {}).get('status', 'status') / 'refactoring/memory-access.sqlite'
    query_args = argparse.Namespace(
        reads=False, writes=False, unresolved=False, function=None,
        root=None, reads_before_write=False, dependencies=False, limit=0)
    residuals = []
    with closing(sqlite3.connect(cache.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        resolution = read_call_cache(db) if tracking['ranges'] else None
        operations = dict(db.execute('SELECT operation,COUNT(*) FROM sites GROUP BY operation'))
        for item in tracking['ranges']:
            lo, hi = address_range(int(item['address'], 0), item['size'])
            result = query(db, query_args, lo=lo, hi=hi, scope=None, resolution=resolution)
            residuals.append(dict(
                key=item['key'], address=item['address'], size=item['size'],
                direct_sites=result['exact_spans_count'],
                call_bound_sites=result['call_candidates_count'],
                literal_anchors=result['literal_anchors_count'],
                call_anchors=result['call_anchors_count'],
                call_search_truncated=result['call_search_truncated']))
        retired_calls = {
            name: [dict(source=row[0], symbol=row[1], line=row[2]) for row in db.execute(
                'SELECT source,caller,line FROM calls WHERE callee=? ORDER BY source,line', (name,))]
            for name in tracking['retired_calls']}
        unresolved = db.execute(
            "SELECT COUNT(*) FROM sites WHERE (operation GLOB 'r_*' OR operation GLOB 'w_*' "
            "OR operation='psx_addr') AND (lo IS NULL OR hi IS NULL)").fetchone()[0]
    totals = dict(
        reads=sum(n for op, n in operations.items() if op.startswith('r_')),
        writes=sum(n for op, n in operations.items() if op.startswith('w_')),
        psx_addr=operations.get('psx_addr', 0))
    report = dict(
        refreshed=not args.cached, cached_snapshot_only=args.cached,
        refresh=refresh, refresh_seconds=round(refresh_seconds, 3), totals=totals,
        removed_since_baseline={key: tracking['baseline_sites'][key] - value
                                for key, value in totals.items() if key in tracking['baseline_sites']},
        unresolved_address_sites=unresolved, tracked_ranges=residuals,
        retired_calls=retired_calls, elapsed_seconds=round(time.perf_counter() - started, 3),
        limits=tracking['limits'])
    write_report(root / tracking['report'], report)
    if args.finish:
        args.sdk_tools = str(sdk_tools)
        compact = finish_batch(root, plan, contract, args, bindings, refresh)
        print(json.dumps({'status': 'ok', **compact, 'bindings': bindings['checked_functions'],
                          'indexed': refresh.get('indexed_files'), 'reused': refresh.get('reused_files'),
                          'details': tracking['report']}, ensure_ascii=True))
        return
    compact = {'status': 'ok', 'cached_snapshot_only': args.cached, 'index_totals': totals,
               'indexed': refresh.get('indexed_files') if refresh and not args.cached else None,
               'reused': refresh.get('reused_files') if refresh and not args.cached else None,
               'residual_ranges': [r['key'] for r in residuals
                                   if r['direct_sites'] or r['call_bound_sites'] or r['call_anchors']],
               'retired_call_sites': sum(len(sites) for sites in retired_calls.values()),
               'elapsed_seconds': report['elapsed_seconds']}
    progress_path = root / 'status/refactoring/progress.json'
    if args.cached and progress_path.exists():
        compact.update(compact_progress(read_json(progress_path)))
    print(json.dumps(compact, ensure_ascii=True))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, StopIteration, sqlite3.Error) as error:
        raise SystemExit(json.dumps({'status': 'invalid_batch', 'details': str(error)}, ensure_ascii=False)) from None
