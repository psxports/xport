"""Check loop-free integer rewrite candidates with the external CBMC tool."""

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile


def solver_identity(options):
    solver = options.get('solver')
    if not solver:
        return None
    if solver.get('kind') != 'z3':
        raise ValueError('Unsupported CBMC SMT solver')
    return solver['executable'], solver['sha256']


@lru_cache(maxsize=4096)
def verify(executable, binary_hash, timeout, declarations, before, after, observer, solver=None):
    if hashlib.sha256(Path(executable).read_bytes()).hexdigest() != binary_hash:
        raise RuntimeError('CBMC binary hash changed')
    parameters = ', '.join('%s %s' % (typ, name) for name, typ in declarations) or 'void'
    harness = ('void __CPROVER_assert(_Bool, const char *);\n'
               'void rewrite_check(%s) {\n'
               '  %s before = (%s);\n'
               '  %s after = (%s);\n'
               '  __CPROVER_assert(before == after, "rewrite preserves observer");\n'
               '}\n') % (parameters, observer, before, observer, after)
    result = {'state': 'UNKNOWN', 'harness_sha256': hashlib.sha256(harness.encode()).hexdigest(),
              'binary_sha256': binary_hash, 'harness': harness,
              'scope': 'All values of declared scalar inputs; no added range assumptions; loop-free expression only'}
    environment = None
    if solver:
        solver_path, solver_hash = solver
        solver_path = Path(solver_path).resolve()
        if solver_path.name.lower() not in ('z3', 'z3.exe'):
            raise ValueError('Z3 executable must be named z3 or z3.exe')
        if hashlib.sha256(solver_path.read_bytes()).hexdigest() != solver_hash:
            raise RuntimeError('Z3 binary hash changed')
        environment = dict(os.environ, PATH=str(solver_path.parent) + os.pathsep + os.environ.get('PATH', ''))
        result['solver'] = {'kind': 'z3', 'executable': str(solver_path), 'sha256': solver_hash}
    with tempfile.TemporaryDirectory(prefix='cbmc-integer-') as folder:
        path = Path(folder) / 'candidate.i'
        path.write_text(harness, encoding='utf-8')
        command = [executable, str(path), '--function', 'rewrite_check', '--win32', '--no-standard-checks',
                   '--signed-overflow-check', '--div-by-zero-check', '--undefined-shift-check', '--json-ui', '--trace']
        if solver:
            command += ['--smt2', '--z3']
        try:
            run = subprocess.run(command, capture_output=True, timeout=timeout, env=environment)
            output = json.loads(run.stdout)
        except subprocess.TimeoutExpired:
            return {**result, 'state': 'TIMEOUT'}
        except (OSError, json.JSONDecodeError) as error:
            return {**result, 'error': str(error)}
    properties = [p for part in output for p in part.get('result', [])
                  if p.get('property', '').startswith('rewrite_check.')]
    result['exit_code'] = run.returncode
    result['properties'] = [{'property': p['property'], 'status': p['status']} for p in properties]
    equality = [p for p in properties if p['property'].startswith('rewrite_check.assertion.')]
    if run.returncode == 0 and equality and all(p['status'] == 'SUCCESS' for p in properties):
        result['state'] = 'PROVED'
    elif run.returncode == 10 and any(p['status'] == 'FAILURE' for p in properties):
        result['state'] = 'REJECTED'
        trace = next((p.get('trace', []) for p in properties if p['status'] == 'FAILURE'), [])
        result['counterexample'] = [{'lhs': step.get('lhs'), 'value': step.get('value')}
                                    for step in trace if step.get('stepType') == 'assignment'
                                    and (step.get('lhs', '').startswith('input_') or step.get('lhs') in ('before', 'after'))]
    return result
