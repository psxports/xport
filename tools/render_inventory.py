"""Inventory current C render boundaries without assigning purity to unknown callees"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess

from refactor_c_integer import walk, unwrap, physical_span


def definition_span(node, source, data):
    span = physical_span(node, source)
    if span:
        return span
    # Windows export annotations expand before an otherwise direct function body
    loc = node.get('loc', {})
    if 'offset' not in loc or 'includedFrom' in loc or ('file' in loc and Path(loc['file']).resolve() != source.resolve()):
        return None
    name = node.get('name', '').encode()
    if data[loc['offset']:loc['offset'] + len(name)] != name:
        return None
    where = node.get('range', {})
    begin, end = where.get('begin', {}), where.get('end', {})
    begin = begin.get('expansionLoc', begin)
    if 'offset' not in begin or 'offset' not in end or 'expansionLoc' in end:
        return None
    if 'file' in begin and Path(begin['file']).resolve() != source.resolve():
        return None
    last = end['offset'] + end.get('tokLen', 0)
    return (begin['offset'], last) if data[last - 1:last] == b'}' else None


def inventory_source(project, source, command, profile):
    data = source.read_bytes()
    run = subprocess.run(command + ['-fsyntax-only', '-Xclang', '-ast-dump=json', str(source)],
                         capture_output=True, timeout=90)
    if run.returncode:
        raise RuntimeError(run.stderr.decode(errors='replace'))
    tree = json.loads(run.stdout)
    nodes = {n['id']: n for n, _ in walk(tree) if 'id' in n}
    relative = source.relative_to(project).as_posix()

    def key(decl):
        return relative + '::' + decl['name'] if decl.get('storageClass') == 'static' else decl['name']

    def spelling(node):
        span = physical_span(node, source)
        return data[span[0]:span[1]].decode() if span else None

    functions = []
    for fn, _ in walk(tree):
        if fn.get('kind') != 'FunctionDecl' or not any(n.get('kind') == 'CompoundStmt' for n in fn.get('inner', [])):
            continue
        span = definition_span(fn, source, data)
        if not span:
            continue
        calls, indirect, writes = [], [], []
        local = {n['id'] for n, _ in walk(fn) if n.get('kind') in ('ParmVarDecl', 'VarDecl')}
        for node, _ in walk(fn):
            children = node.get('inner', [])
            kind, op = node.get('kind'), node.get('opcode')
            if kind == 'CallExpr' and children:
                callee = unwrap(children[0]).get('referencedDecl', {})
                if callee.get('kind') == 'FunctionDecl':
                    calls.append(key(nodes.get(callee['id'], callee)))
                else:
                    indirect.append(spelling(node) or '<macro-expanded indirect call>')
            target = None
            if kind == 'BinaryOperator' and op == '=' or kind == 'CompoundAssignOperator':
                target = unwrap(children[0])
            elif kind == 'UnaryOperator' and op in ('++', '--'):
                target = unwrap(children[0])
            if target is not None:
                bare_local = target.get('kind') == 'DeclRefExpr' and target.get('referencedDecl', {}).get('id') in local
                if not bare_local:
                    writes.append({'target': spelling(target), 'operation': op,
                                   'kind': target.get('kind'), 'type': target.get('type')})
        functions.append({'key': key(fn), 'symbol': fn['name'], 'source': relative, 'profile': profile,
                          'body_sha256': hashlib.sha256(data[span[0]:span[1]]).hexdigest(),
                          'line': data[:span[0]].count(b'\n') + 1, 'calls': sorted(set(calls)),
                          'indirect_calls': sorted(set(indirect)), 'writes_outside_bare_locals': writes})
    return {'source': relative, 'sha256': hashlib.sha256(data).hexdigest(), 'profile': profile, 'functions': functions}


def summarize(units, roots):
    functions = {}
    for unit in units:
        for fn in unit['functions']:
            functions.setdefault(fn['key'], []).append(fn)
    reachable, external = set(), set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in reachable:
            continue
        if name not in functions:
            external.add(name)
            continue
        reachable.add(name)
        pending.extend(call for fn in functions[name] for call in fn['calls'])
    sinks = set(roots) | {'AddPrim', 'DrawOTag', 'LoadImagePSX', 'MoveImage', 'StoreImage', 'SetDrawEnv',
                         'psx_submit_prepared_model_ft3', 'psx_submit_prepared_model_ft4'}
    producers = {key: sorted({call for fn in variants for call in fn['calls'] if call in sinks})
                 for key, variants in functions.items()}
    producers = {key: calls for key, calls in producers.items() if calls}
    lifecycle = {key: variants for key, variants in functions.items()
                 if any(word in key for word in ('reset', 'release', 'load', 'free')) and
                 any(set(fn['calls']) & {'free', 'runtime_heap_release', 'resource_table_register', 'LoadImagePSX'} for fn in variants)}
    return {'roots': roots, 'reachable': sorted(reachable), 'external_or_missing': sorted(external),
            'upstream_producers': producers, 'resource_lifecycle': lifecycle,
            'functions': {key: functions[key] for key in sorted(reachable)},
            'limitations': 'Static direct-call closure only. Indirect callbacks,aliases,global publication through pointers and external callees require owner review. A missing write is not proof of purity.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--root', action='append', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    project = args.project.resolve()
    cfg = json.loads(args.config.read_text())
    sources = sorted((project / 'src').glob('*.c'))
    jobs = [(source, name, [cfg['compiler']] + cfg['arguments'] + flags)
            for source in sources for name, flags in cfg['configurations'].items()]
    with ThreadPoolExecutor(max_workers=4) as pool:
        units = list(pool.map(lambda job: inventory_source(project, job[0], job[2], job[1]), jobs))
    result = summarize(units, args.root)
    result.update(schema=1, state='STATIC_BOUNDARIES_REQUIRE_OWNER_CLASSIFICATION',
                  tool_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  configuration={'compiler': cfg['compiler'], 'arguments': cfg['arguments'], 'profiles': cfg['configurations']},
                  inputs=[{k: u[k] for k in ('source', 'sha256', 'profile')} for u in units])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'translation_units': len(units), 'reachable_functions': len(result['reachable']),
                      'external_or_missing': len(result['external_or_missing'])}))


if __name__ == '__main__':
    main()
