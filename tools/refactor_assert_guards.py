"""Replace exact fatal-error/abort invariant guards using Clang source ranges."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import difflib
import hashlib
import json
from pathlib import Path
import subprocess

from refactor_c_integer import audit_functions, integer, physical_span, unwrap, walk


def sha(data):
    return hashlib.sha256(data).hexdigest()


def condition_is_check(node):
    """Accept only known non-operational expression forms"""
    allowed = {'ParenExpr', 'ImplicitCastExpr', 'DeclRefExpr', 'IntegerLiteral',
               'FloatingLiteral', 'CharacterLiteral', 'StringLiteral', 'CXXBoolLiteralExpr',
               'CXXNullPtrLiteralExpr', 'GNUNullExpr', 'UnaryOperator', 'BinaryOperator',
               'ConditionalOperator', 'BinaryConditionalOperator', 'ArraySubscriptExpr',
               'MemberExpr', 'CStyleCastExpr', 'CXXStaticCastExpr', 'CXXConstCastExpr',
               'CXXReinterpretCastExpr', 'UnaryExprOrTypeTraitExpr', 'ConstantExpr',
               'CXXThisExpr', 'OpaqueValueExpr'}
    for child, _ in walk(node):
        kind = child.get('kind')
        if kind not in allowed:
            return False
        if kind == 'UnaryOperator' and child.get('opcode') in ('++', '--'):
            return False
        if kind == 'BinaryOperator' and child.get('opcode') == '=':
            return False
        if any(x in child.get('type', {}).get('qualType', '') for x in ('volatile', '_Atomic')):
            return False
    return True


def require_diagnostic_review(rows, reviews):
    """A matching syntax pattern cannot authorize removing Release validation"""
    for row in rows:
        review = reviews.get(row['id'], {})
        if (review.get('before_sha256') != sha(row['before'].encode()) or
                review.get('diagnostic_only') is not True or
                not str(review.get('reason', '')).strip()):
            raise ValueError('Guard needs exact diagnostic-only review: ' + row['id'])


def candidates(project, config, relative, profile):
    source = project / relative
    data = source.read_bytes()
    command = [config['compiler'], *config['arguments'], *config['configurations'][profile],
               '-fsyntax-only', '-Xclang', '-ast-dump=json', str(source)]
    run = subprocess.run(command, capture_output=True, timeout=120)
    if run.returncode:
        raise RuntimeError(run.stderr.decode(errors='replace')[-4000:])
    tree = json.loads(run.stdout)
    result = []
    for node, parents in walk(tree):
        if node.get('kind') != 'IfStmt' or node.get('hasElse') or node.get('hasInit'):
            continue
        children = node.get('inner', [])
        if len(children) != 2 or children[1].get('kind') != 'CompoundStmt':
            continue
        cond, body = children
        if not condition_is_check(cond):
            continue
        statements = body.get('inner', [])
        if len(statements) != 2:
            continue
        names = []
        for statement in statements:
            if statement.get('kind') != 'CallExpr':
                break
            target = unwrap(statement['inner'][0])
            names.append(target.get('referencedDecl', {}).get('name'))
        if names != ['fatal_error', 'abort']:
            continue
        args = statements[0].get('inner', [])[1:]
        if len(args) != 1 or unwrap(args[0]).get('kind') != 'StringLiteral':
            continue
        span = physical_span(node, source)
        condition = physical_span(cond, source)
        if not span or not condition:
            continue
        original = data[span[0]:span[1]].decode()
        if '/*' in original or '//' in original or '#' in original:
            continue
        fn = next((p for p in reversed(parents) if p.get('kind') == 'FunctionDecl'), None)
        if not fn or not physical_span(fn, source):
            continue
        expression = unwrap(cond)
        text = data[condition[0]:condition[1]].decode()
        replacement = '!(%s)' % text
        op = expression.get('opcode')
        if expression.get('kind') == 'BinaryOperator' and op in ('==', '!=', '<', '>', '<=', '>='):
            operands = expression.get('inner', [])
            ranges = [physical_span(x, source) for x in operands]
            # Relational complements require non-floating operands because of NaN
            if len(operands) == 2 and all(ranges) and all(integer(x.get('type')) for x in operands):
                inverse = {'==': '!=', '!=': '==', '<': '>=', '>': '<=', '<=': '>', '>=': '<'}[op]
                left, right = [data[a:b].decode() for a, b in ranges]
                replacement = '%s %s %s' % (left, inverse, right)
        elif expression.get('kind') == 'UnaryOperator' and op == '!':
            operand = physical_span(expression['inner'][0], source)
            if operand:
                replacement = data[operand[0]:operand[1]].decode()
        identity = sha((relative + ':' + str(span[0]) + ':' + original).encode())
        result.append({'id': identity, 'function': fn['name'], 'offset': span[0], 'end': span[1],
                       'before': original, 'after': 'XASSERT(%s);' % replacement})
    return relative, profile, data, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True, type=Path)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--report', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    project = args.project.resolve()
    config = json.loads(args.config.read_text(encoding='utf-8'))
    report = {'state': 'PREVIEW', 'rules': 'Exact no-else guard with literal fatal_error then abort; no comments or other statements',
              'failure_behavior': 'Debug checks once and aborts; Release omits condition evaluation. Required runtime validation must remain ordinary guards',
              'sources': [], 'queries': [], 'native_functions_without_original_identity': []}
    profiles = list(config['configurations'])
    tasks = [(relative, profile) for relative in config['sources'] for profile in profiles]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda task: candidates(project, config, *task), tasks))
    groups = {}
    for relative, profile, data, rows in results:
        groups.setdefault(relative, {})[profile] = (data, rows)
    cache = {}
    for relative, by_profile in groups.items():
        data, rows = by_profile[profiles[0]]
        if not rows or any(by_profile[p] != (data, rows) for p in profiles[1:]):
            continue
        if args.apply:
            require_diagnostic_review(rows, config.get('diagnostic_guards', {}))
            permitted = audit_functions(project, project / relative, rows, cache)
            report['native_functions_without_original_identity'].extend(
                {'source': relative, 'function': name, 'scope': 'Exact invariant diagnostic migration only; no MIPS completeness claim'}
                for name in sorted({r['function'] for r in rows} - permitted))
        updated = data
        for row in sorted(rows, key=lambda r: r['offset'], reverse=True):
            updated = updated[:row['offset']] + row['after'].encode() + updated[row['end']:]
        report['sources'].append({'source': relative, 'before_sha256': sha(data),
                                  'current_sha256': sha(updated), 'groups': rows,
                                  'exact_edits': [[r['before'], r['after']] for r in reversed(rows)],
                                  'diff': ''.join(difflib.unified_diff(data.decode().splitlines(True), updated.decode().splitlines(True),
                                                                   fromfile='before/' + relative, tofile=relative))})
    report['queries'] = list(cache.values())
    if args.apply:
        for row in report['sources']:
            path = project / row['source']
            data = path.read_bytes()
            if sha(data) != row['before_sha256']:
                raise RuntimeError('Source changed: ' + str(path))
            for group in sorted(row['groups'], key=lambda g: g['offset'], reverse=True):
                data = data[:group['offset']] + group['after'].encode() + data[group['end']:]
            path.write_bytes(data)
        report['state'] = 'APPLIED_STATIC_VERIFICATION_PENDING'
    args.report.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'state': report['state'], 'sources': len(report['sources']),
                      'guards': sum(len(r['groups']) for r in report['sources'])}))


if __name__ == '__main__':
    main()
