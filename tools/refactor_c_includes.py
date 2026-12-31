"""Remove repeated literal includes with complete configured preprocessor agreement"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time

from refactor import apply_edits
from refactor_source import TOKEN


def directive_mask(text):
    out = list(text)
    for token in TOKEN.finditer(text):
        if token.lastgroup in ('comment', 'literal'):
            out[token.start():token.end()] = ['\n' if c == '\n' else ' ' for c in token[0]]
    position = 0
    continued = False
    for line in text.splitlines(keepends=True):
        if continued:
            out[position:position + len(line)] = ['\n' if c == '\n' else ' ' for c in line]
        continued = line.rstrip('\r\n').endswith('\\')
        position += len(line)
    return ''.join(out)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def include_directories(project, config, flags):
    result = []
    args = [*config.get('arguments', []), *flags]
    i = 0
    while i < len(args):
        value = args[i]
        if value in ('-I', '-isystem', '-iquote'):
            i += 1
            result.append((project / args[i]).resolve())
        elif value.startswith('-I') and len(value) > 2:
            result.append((project / value[2:]).resolve())
        i += 1
    # Ask the actual driver for target resource/sysroot defaults instead of guessing host paths
    language = []
    if '-x' not in args and not any(a.startswith('-x') and len(a) > 2 for a in args):
        cpp = any('c++' in a for a in args) or any(Path(s).suffix in ('.cpp', '.cc', '.cxx') for s in config['sources'])
        language = ['-x', 'c++' if cpp else 'c']
    command = [config['compiler'], *config.get('arguments', []), *flags, *language, '-E', '-v', '-']
    run = subprocess.run(command, input=b'', cwd=project, capture_output=True,
                         timeout=config.get('timeout_seconds', 90))
    if run.returncode:
        raise RuntimeError(run.stderr.decode('utf-8', errors='replace')[-4000:])
    active = False
    for line in run.stderr.decode('utf-8', errors='replace').splitlines():
        if 'search starts here:' in line:
            active = True
        elif line.strip() == 'End of search list.':
            active = False
        elif active and line.startswith(' '):
            path = line.strip().removesuffix(' (framework directory)')
            result.append(Path(path).resolve())
    return list(dict.fromkeys(result))


def guarded(data):
    text = directive_mask(data.decode('utf-8-sig'))
    # Pragma once cannot be reset with undef
    if re.match(r'\s*#\s*pragma\s+once\b', text):
        return True
    match = re.match(r'\s*#\s*ifndef\s+(\w+)\s*\n\s*#\s*define\s+\1\b[^\n]*\n', text)
    if not match or re.search(r'^\s*#\s*undef\s+' + re.escape(match[1]) + r'\b', text, re.M):
        return False
    depth = 1
    for directive in re.finditer(r'^\s*#\s*(if|ifdef|ifndef|endif|else|elif)\b[^\n]*', text[match.end():], re.M):
        kind = directive[1]
        if kind in ('if', 'ifdef', 'ifndef'):
            depth += 1
        elif kind == 'endif':
            depth -= 1
            if not depth:
                return not text[match.end() + directive.end():].strip()
        elif depth == 1:
            return False
    return False


def plan_includes(project, sources, config):
    profiles = config.get('configurations', {})
    directories = [include_directories(project, config, flags) for flags in profiles.values()]
    cache, observed, requests, candidates, deferred = {}, {}, [], [], []
    for source in sources:
        raw = source.read_bytes()
        text = raw.decode('utf-8-sig').replace('\r\n', '\n')
        masked = directive_mask(text)
        seen, stack, edits, serial = {}, [], [], 0
        for directive in re.finditer(r'^[ \t]*#[ \t]*(\w+)([^\n]*)', masked, re.M):
            kind = directive[1]
            if kind in ('if', 'ifdef', 'ifndef'):
                serial += 1
                stack.append(serial)
            elif kind in ('else', 'elif'):
                serial += 1
                if stack:
                    stack[-1] = serial
            elif kind == 'endif':
                if stack:
                    stack.pop()
            elif kind in ('undef', 'define', 'pragma', 'line', 'include_next'):
                seen.clear()
            if kind != 'include':
                continue
            spelling = text[directive.start():directive.end()]
            literal = re.match(r'\s*#\s*include\s*([<"])([^>"\n]+)[>"]', spelling)
            if not literal or spelling.rstrip().endswith('\\'):
                seen.clear()
                continue
            key = tuple(stack), literal[1], literal[2]
            if key not in seen:
                seen[key] = directive.start()
                continue
            resolved = []
            for dirs in directories:
                search = ([source.parent] if literal[1] == '"' else []) + dirs
                path = next((base / literal[2] for base in search if (base / literal[2]).is_file()), None)
                resolved.append(path.resolve() if path else None)
            reason = None
            if not resolved or None in resolved:
                reason = 'Header resolution missing in a configured profile'
            else:
                for path in set(resolved):
                    if path not in cache:
                        data = path.read_bytes()
                        observed[str(path)] = sha(data)
                        cache[path] = guarded(data)
                if not all(cache[path] for path in resolved):
                    reason = 'Header has no complete immutable include guard or initial pragma once'
            row = dict(source=source.relative_to(project).as_posix(), header=literal[2],
                       line=text[:directive.start()].count('\n') + 1)
            if reason:
                deferred.append(dict(row, reason=reason))
                continue
            # Keep physical newlines, indentation and trailing comments
            begin = directive.start() + literal.start()
            end = directive.start() + literal.end()
            edits.append((begin, end))
            candidates.append(row)
        after = text
        for a, b in reversed(edits):
            after = after[:a] + ' ' * (b - a) + after[b:]
        if edits:
            requests.append(dict(source=source.relative_to(project).as_posix(), sha256=sha(raw),
                                 scopes=[dict(replacements=[dict(old=text, new=after, count=1)])]))
    return requests, candidates, deferred, observed


def run_includes(project, sources, config, apply=False):
    started = time.perf_counter()
    from refactor_c_cleanup import HeaderObserver
    observer = HeaderObserver(config)
    header_snapshot = observer(force=True)
    unit_snapshot = {str((project / s).resolve()): sha((project / s).read_bytes()) for s in config['sources']}
    requests, candidates, deferred, inputs = plan_includes(project, sources, config)
    report = dict(state='FIXED_POINT', rule='duplicate_includes', candidates=candidates,
                  deferred=deferred, manual_review=[], frontend_errors=[], frontend_parses=0,
                  preprocessor_runs=0, header_inputs=inputs, apply=apply)
    if requests:
        # Compile the actual translation units through one overlay for all proposed C/H edits
        def prove():
            with tempfile.TemporaryDirectory(prefix='xport-includes-') as tmp:
                entries = []
                for i, request in enumerate(requests):
                    path = Path(tmp) / (str(i) + '.txt')
                    path.write_text(request['scopes'][0]['replacements'][0]['new'], encoding='utf-8')
                    entries.append({'type': 'file', 'name': str((project / request['source']).resolve()),
                                    'external-contents': str(path)})
                overlay = Path(tmp) / 'overlay.json'
                overlay.write_text(json.dumps({'version': 0, 'use-external-names': False, 'roots': entries}), encoding='utf-8')
                units = [(project / s).resolve() for s in config['sources'] if Path(s).suffix in ('.c', '.cpp', '.cc', '.cxx')]
                if not units or not config.get('configurations'):
                    raise ValueError('Duplicate include proof requires real translation units and explicit profiles')
                def check(job):
                    source, name, flags = job
                    command = [config['compiler'], *config.get('arguments', []), *flags, '-E', '-dD', '-P']
                    outputs = []
                    for extra in ([], ['-ivfsoverlay', str(overlay)]):
                        run = subprocess.run([*command, *extra, str(source)], cwd=project, capture_output=True,
                                             timeout=config.get('timeout_seconds', 90))
                        if run.returncode:
                            return dict(source=source.relative_to(project).as_posix(), profile=name,
                                        error=run.stderr.decode('utf-8', errors='replace')[-4000:])
                        outputs.append(sha(run.stdout))
                    if outputs[0] != outputs[1]:
                        return dict(source=source.relative_to(project).as_posix(), profile=name,
                                    error='Preprocessed tokens or macro directive history differ; no edits applied')
                    return None
                jobs = [(s, name, flags) for s in units for name, flags in config['configurations'].items()]
                with ThreadPoolExecutor(max_workers=min(4, config.get('workers', 2))) as pool:
                    report['frontend_errors'] = [r for r in pool.map(check, jobs) if r]
                if observer(force=True) != header_snapshot or any(sha(Path(p).read_bytes()) != h for p, h in unit_snapshot.items()):
                    raise ValueError('Preprocessor inputs changed before proof caching')
                if any(sha(Path(p).read_bytes()) != h for p, h in inputs.items()):
                    raise ValueError('Resolved include header changed before proof caching')
                return dict(errors=report['frontend_errors'], runs=len(jobs) * 2)
        from analysis_summaries import cached_check
        contract = dict(scope='Duplicate include preprocessing for the complete configured translation-unit/profile matrix',
                        claims=['Identical preprocessed bytes and macro directive histories before/after all proposed include deletions'],
                        assumptions=dict(config=config, headers=header_snapshot,
                                         analyzer_sha256=sha(Path(__file__).read_bytes()),
                                         proposals=[dict(source=r['source'], before=r['sha256'],
                                                         after=sha(r['scopes'][0]['replacements'][0]['new'].encode())) for r in requests]),
                        limits='Configured preprocessing proof only; no AST, original semantics or future-profile acceptance')
        def validate(output):
            if not isinstance(output.get('errors'), list) or not isinstance(output.get('runs'), int):
                raise ValueError('Invalid include preprocessing cache')
        proof_inputs = {**unit_snapshot, **header_snapshot, **inputs}
        proof, observation = cached_check(project, 'c-cleanup-duplicate-includes',
                                          [dict(path=p) for p in sorted(proof_inputs)], contract, prove, validate)
        report['frontend_errors'] = proof['errors']
        report['preprocessor_runs'] = 0 if observation['hit'] else proof['runs']
        report['preprocessor_cache_hit'] = observation['hit']
        if report['frontend_errors']:
            report['state'] = 'PREPROCESSOR_REVIEW_REQUIRED'
        else:
            if observer(force=True) != header_snapshot or any(sha(Path(p).read_bytes()) != h for p, h in unit_snapshot.items()):
                raise ValueError('Preprocessor inputs changed during include proof')
            if sha(Path(config['compiler']).read_bytes()) != config['compiler_sha256']:
                raise ValueError('Compiler changed during duplicate include proof')
            if any(sha(Path(p).read_bytes()) != h for p, h in inputs.items()):
                raise ValueError('Include proof header changed')
            report['state'] = 'DRY_RUN'
            if apply:
                report['result'] = apply_edits(project, requests, apply=True)
                again, _, _, _ = plan_includes(project, sources, config)
                if again:
                    raise ValueError('Duplicate include removal did not reach a fixed point')
                report['state'] = 'FIXED_POINT'
    report['elapsed_seconds'] = round(time.perf_counter() - started, 3)
    report['limits'] = 'Configured preprocessing agreement only; conditional contexts remain separate; unguarded X-macro headers and unresolved includes stay manual. No AST or original equivalence claim.'
    return report


def run_include_spacing(project, sources, config, apply=False):
    """Normalize literal include runs without sorting or crossing comments/directives"""
    from project_context import editorial_equal
    from refactor_c_cleanup import HeaderObserver
    started = time.perf_counter()
    observer = HeaderObserver(config)
    snapshot = observer(force=True)
    headers = tuple(Path(p).read_bytes() for p in snapshot)
    requests, candidates, deferred = [], [], []
    for source in sources:
        raw = source.read_bytes()
        text = raw.decode('utf-8-sig').replace('\r\n', '\n')
        lines = text.splitlines(keepends=True)
        masked = directive_mask(text).splitlines(keepends=True)
        edits = [];i = 0
        def category(n):
            if not re.match(r'^\s*#\s*include\b', masked[n]):
                return None
            m = re.fullmatch(r'[ \t]*#[ \t]*include\s*([<"])[^>"\n]+[>"][ \t]*(?://[^\n]*)?\n?', lines[n])
            return m[1] if m else None
        while i < len(lines):
            if not category(i):
                i += 1
                continue
            begin = i;run = [];last = None
            while i < len(lines):
                kind = category(i)
                if kind:
                    run.append((kind, lines[i]));last = i;i += 1
                elif not lines[i].strip():
                    i += 1
                else:
                    break
            if len(run) < 2:
                continue
            output = [];previous = None
            for kind, line in run:
                if previous is not None and kind != previous:
                    output.append('\n')
                output.append(line.rstrip('\r\n') + '\n');previous = kind
            if i < len(lines):
                output.append('\n')
            new = ''.join(output);old = ''.join(lines[begin:i])
            if new != old:
                edits.append((sum(map(len, lines[:begin])), sum(map(len, lines[:i])), new))
        after = text
        for a,b,new in reversed(edits):
            after = after[:a] + new + after[b:]
        if after == text:
            continue
        relative = source.relative_to(project).as_posix()
        if not editorial_equal(raw, after.encode(), headers):
            deferred.append(dict(source=relative, reason='Source-location observer or spelling-sensitive input; manual review required'))
            continue
        candidates.append(dict(source=relative, blocks=len(edits)))
        requests.append(dict(source=relative, sha256=sha(raw), scopes=[dict(replacements=[dict(old=text,new=after,count=1)])]))
    if observer(force=True) != snapshot:
        raise ValueError('Headers changed during include spacing analysis')
    report = dict(state='DRY_RUN' if requests else 'FIXED_POINT', rule='include_block_spacing',
                  candidates=candidates, deferred=deferred, manual_review=deferred,
                  frontend_errors=[],frontend_parses=0,preprocessor_runs=0,apply=apply,
                  limits='Token/directive/spelling identity only; no include sorting or crossing comments/conditional directives; source-position observers stay manual')
    if requests and apply:
        report['result'] = apply_edits(project,requests,apply=True)
        report['state'] = 'FIXED_POINT'
    report['elapsed_seconds'] = round(time.perf_counter()-started,3)
    return report
