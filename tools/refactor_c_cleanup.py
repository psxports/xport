"""Plan typed C cleanup with Clang; apply only profile-consistent, bounded rules"""
import argparse
import base64
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import json
from pathlib import Path
import re
import subprocess
import time
import zlib
from threading import RLock

from refactor_c_integer import physical_span, walk, unwrap, integer, parse_source, Value, convert, bit_normal, load_ast
from refactor_c_integer import apply_edits as render_edits
from refactor import apply_edits, write_atomic
from refactor_source import TOKEN
import refactor_c_flow


# each rule owns its applicability proof; project facts belong in configuration
RULES = {
    'pointer_identities': 'pointer_identities',
    'discarded_comma_constant': 'discard_comma_constants',
    'bounded_magnitude': 'bounded_magnitudes',
    'word_magnitude': 'word_magnitudes',
    'discard_void_call': 'discard_calls',
    'discard_void_assignment': 'discard_assignments',
    'discarded_assignment_parentheses': 'discard_assignment_parentheses',
    'dead_local_values': 'dead_local_values',
    'typed_allocation_alias': 'typed_allocation',
    'adjacent_relay': 'relays',
    'return_relay': 'return_relays',
    'return_signedness': 'return_signedness_review',
    'unsigned_counter_mask': 'masked_counter',
    'equal_return_guards': 'guards',
    'repeated_terminal_guard': 'repeated_terminal_guards',
    'abort_to_xassert': 'abort_assertions',
    'identity_dispatch': 'identity_dispatch',
    'identical_assignment_arms': 'identical_assignment_arms',
    'local_value_forwarding': 'forward_values',
    'local_array_forwarding': 'forward_array_values',
    'local_signedness': 'local_signedness',
    'narrow_store_reuse': 'narrow_store_reuse',
    'condition_relay': 'condition_relays',
    'compound_update': 'compound_updates',
    'bounded_copy_chain': 'copy_chains',
    'vector_components': 'vector_components',
    'guarded_result_fold': 'guard_results',
    'integer_round_trip': 'integer_round_trips',
    'local_abbreviation': 'local_abbreviations',
    'numeric_casts': 'numeric_casts',
    'contextual_integer_casts': 'contextual_integer_casts',
    'signed_half': 'signed_halves',
    'narrow_sign_extension': 'narrow_sign_extensions',
    'isolated_word_capture': 'isolated_word_captures',
    'word_arithmetic_shift': 'word_arithmetic_shifts',
    'unary_negation': 'unary_negations',
    'integer_identities': 'integer_identities',
    'unsigned_promotion_cast': 'unsigned_promotion_casts',
    'promotion_cast': 'promotion_casts',
    'pointer_comparison_cast': 'pointer_comparison_casts',
    'integer_constant_cast': 'integer_constant_casts',
    'unsigned_range_test': 'unsigned_range_tests',
    'unsigned_literal_suffix': 'literal_suffixes',
    'precedence_parentheses': 'parentheses',
    'small_vector_copy': 'small_vector_copies',
    'vector_component_copy': 'component_copies',
    'vector_named_components': 'named_vector_components',
    'signed_vector_arithmetic': 'signed_vector_arithmetic',
    'loop_braces': 'loop_braces',
}

FILE_RULES = {'duplicate_includes': 'Configured preprocessor agreement; separate file/header pass without AST',
              'include_block_spacing': 'Compact literal include blocks, preserving order and token/directive identity'}

FRONTEND_SCHEMA = 'c-cleanup-compact-ast-v1'


class HeaderDrift(RuntimeError):
    pass


class HeaderObserver:
    """Reuse unchanged in-pass hashes; force complete bytes at edit boundaries"""

    def __init__(self, config):
        self.config, self.cache, self.lock = config, {}, RLock()
        self.stats = dict(reads=0, stat_hits=0, snapshots=0, full_snapshots=0)

    def __call__(self, force=False):
        with self.lock:
            paths = {Path(p).resolve() for p in self.config.get('header_paths', [])}
            paths.update(Path(p).resolve() for p in self.config.get('header_inputs', {}))
            for directory in self.config.get('header_roots', []):
                paths.update(p.resolve() for p in Path(directory).rglob('*')
                             if p.suffix.lower() in ('.h', '.hpp', '.inc') and p.is_file())
            self.stats['snapshots'] += 1
            self.stats['full_snapshots'] += bool(force)
            result = {}
            for path in sorted(paths):
                st = path.stat()
                identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                cached = self.cache.get(path)
                if not force and cached and cached[0] == identity:
                    value = cached[1]
                    self.stats['stat_hits'] += 1
                else:
                    value = digest(path.read_bytes())
                    self.stats['reads'] += 1
                    self.cache[path] = identity, value
                result[str(path)] = value
            return result


def compact_tree(tree, source):
    """Retain owned bodies and reachable metadata needed by supported rules"""
    functions, initializers, unsupported, by_id, by_name = [], [], [], {}, defaultdict(list)
    for node, parents in walk(tree):
        kind = node.get('kind')
        if 'id' in node:
            by_id[node['id']] = node
        if kind == 'TypedefDecl' or kind in ('RecordDecl', 'CXXRecordDecl') and node.get('completeDefinition'):
            by_name[node.get('name', '')].append(node)
        if (kind == 'VarDecl' and node.get('init') and physical_span(node, source)
                and parents and parents[-1].get('kind') == 'TranslationUnitDecl'):
            initializers.append(node)
        if physical_span(node, source) and any(n.get('kind') == 'CompoundStmt' for n in node.get('inner', [])):
            if kind == 'FunctionDecl':
                functions.append(node)
            elif kind in ('CXXMethodDecl', 'CXXConstructorDecl', 'CXXDestructorDecl', 'CXXConversionDecl'):
                unsupported.append({k: v for k, v in node.items() if k != 'inner'} | {'inner': [{'kind': 'CompoundStmt'}]})
    scalar_typedefs = [{k: v for k, v in n.items() if k != 'inner'} for n in tree.get('inner', [])
                       if n.get('kind') == 'TypedefDecl' and integer(n.get('type'))]
    items = list(functions) + initializers + unsupported + scalar_typedefs
    seen = {n['id'] for fn in functions + initializers + scalar_typedefs for n, _ in walk(fn) if 'id' in n}
    identifiers, types = [], []
    def dependencies(node):
        for n, _ in walk(node):
            identifiers.extend([n.get('referencedDecl', {}).get('id'), n.get('referencedMemberDecl')])
            for key in ('type', 'argType'):
                typ = n.get(key, {})
                for spelling in ('qualType', 'desugaredQualType'):
                    types.extend(re.findall(r'\b[A-Za-z_]\w*\b', typ.get(spelling, '')))
    for fn in functions + initializers:
        dependencies(fn)
    expanded_types = set()
    while identifiers or types:
        if types:
            name = types.pop()
            if name in expanded_types:
                continue
            expanded_types.add(name)
            identifiers.extend(n['id'] for n in by_name[name])
            continue
        identifier = identifiers.pop()
        if not identifier or identifier in seen or identifier not in by_id:
            continue
        seen.add(identifier);node = by_id[identifier];kind = node.get('kind')
        metadata = {k: v for k, v in node.items() if k != 'inner'}
        if kind == 'FunctionDecl':
            metadata['inner'] = [n for n in node.get('inner', []) if n.get('kind', '').endswith('Attr') or n.get('kind') == 'ParmVarDecl']
        elif kind in ('RecordDecl', 'CXXRecordDecl'):
            fields = [n for n in node.get('inner', []) if n.get('kind') == 'FieldDecl']
            metadata['inner'] = [{k: v for k, v in n.items() if k != 'inner'} for n in fields[:1]]
        elif kind == 'VarDecl':
            init = next((n for n in node.get('inner', []) if n.get('kind') == 'InitListExpr'), {})
            first = unwrap(init.get('inner', [{}])[0])
            if first.get('kind') == 'UnaryExprOrTypeTraitExpr' and first.get('name') == 'sizeof':
                metadata = node
        items.append(metadata);dependencies(metadata)
    return {'kind': 'TranslationUnitDecl', 'inner': items}


def cached_frontend(project, source, name, command, config, headers, observe_headers):
    """Cache frontend facts independently of evolving cleanup rules"""
    from analysis_summaries import cached_check
    from refactor_c_integer import load_ast
    def run():
        tree = compact_tree(load_ast(source, command, config), source)
        if observe_headers() != headers:
            raise HeaderDrift('Headers changed during frontend parsing')
        raw = json.dumps(tree, separators=(',', ':')).encode()
        return {'schema': FRONTEND_SCHEMA, 'zlib_json': base64.b64encode(zlib.compress(raw)).decode()}
    decoded = None
    def validate(output):
        nonlocal decoded
        if output.get('schema') != FRONTEND_SCHEMA:
            raise ValueError('Unsupported cached frontend schema')
        decoded = json.loads(zlib.decompress(base64.b64decode(output['zlib_json'])))
        if decoded.get('kind') != 'TranslationUnitDecl':
            raise ValueError('Invalid cached frontend tree')
    contract = {'scope': 'Clang frontend facts for ' + source.relative_to(project).as_posix() + '/' + name,
                'claims': ['Cached AST contains source bodies and required typed metadata for these exact inputs'],
                'assumptions': {'headers': headers, 'compiler_sha256': config['compiler_sha256'], 'command': command,
                                'schema': FRONTEND_SCHEMA,
                                'reader_sha256': FRONTEND_READER_SHA,
                                'compactor_sha256': FRONTEND_COMPACTOR_SHA},
                'limits': 'Frontend cache only; no rewrite/original equivalence or ownership claim'}
    output, observation = cached_check(project, 'c-cleanup-frontend:' + source.relative_to(project).as_posix() + ':' + name,
                                      [{'path': str(source)}], contract, run, validate)
    return decoded, observation['hit']


def terminal_guard_macro_facts(preprocessed):
    # retain every observed definition, including definitions later undefined
    definitions = defaultdict(set)
    unsafe = {'__COUNTER__', '_Pragma', '__pragma'}
    literal_unsafe=set(unsafe)|{'typeof','__typeof','__typeof__','typeof_unqual','__typeof_unqual','__typeof_unqual__','__auto_type','_Generic','__builtin_choose_expr'}
    position_unsafe={'__builtin_COLUMN','__builtin_source_location'}
    shapes=defaultdict(set);usage=defaultdict(list);int_widths=[];long_widths=set();assertions=defaultdict(list);assertion_undefined=False
    for line in preprocessed.decode('utf-8', errors='replace').splitlines():
        assertion_undefined |= bool(re.match(r'^\s*#\s*undef\s+XASSERT\b', line))
        match = re.match(r'^\s*#\s*define\s+([A-Za-z_]\w*)(.*)$', line)
        if not match:
            continue
        name, body = match.groups()
        parameters = set()
        shape=None
        if body.startswith('('):
            end = body.find(')')
            if end < 0:
                unsafe.add(name)
                continue
            parameters = set(re.findall(r'[A-Za-z_]\w*', body[1:end]))
            raw_parameters=body[1:end].strip()
            if not raw_parameters or re.fullmatch(r'[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*',raw_parameters):
                shape=tuple(p.strip() for p in raw_parameters.split(',')) if raw_parameters else ()
            body = body[end + 1:]
        shapes[name].add(shape)
        if name=='__INT_MAX__':int_widths.append(body.strip()=='2147483647')
        if name=='__SIZEOF_LONG__':long_widths.add(body.strip())
        tokens = list(TOKEN.finditer(body))
        if name == 'XASSERT':
            spellings = [t.group() for t in tokens if t.lastgroup != 'comment']
            parameter = shape[0] if shape and len(shape) == 1 else None
            prefix = ['do', '{', 'if', '(', '!', '(', parameter, ')', ')']
            tail = ['}', 'while', '(', '0', ')']
            call = ['abort', '(', ')', ';']
            debug = ['fprintf', '(', 'stderr', ',', '"%s:%d: Assertion failed: %s\\n"', ',',
                     '__FILE__', ',', '__LINE__', ',', '#', parameter, ')', ';']
            assertions[name].append(bool(parameter) and spellings in (
                prefix + call + tail, prefix + ['{'] + call + ['}'] + tail,
                prefix + ['{'] + debug + call + ['}'] + tail))
        if shape is not None:usage[name].append(tuple(sum(t.lastgroup=='identifier' and t.group()==p for t in tokens) for p in shape))
        definitions[name].update(t.group() for t in tokens if t.lastgroup == 'identifier' and t.group() not in parameters)
        if any(t.group() in ('##', '%:%:') for t in tokens):
            unsafe.add(name)
        stack=[];pairs={')':'(',']':'[','}':'{'};balanced=True
        for token in tokens:
            spelling=token.group()
            if spelling in ('(','[','{'):stack.append(spelling)
            elif spelling in pairs:
                if not stack or stack.pop()!=pairs[spelling]:balanced=False;break
        if stack or not balanced or any(t.group() in ('#','%:','##','%:%:') for t in tokens):literal_unsafe.add(name)
    while True:
        added = {name for name, dependencies in definitions.items() if dependencies & unsafe} - unsafe
        if not added:
            break
        unsafe.update(added)
    for rejected in (literal_unsafe,position_unsafe):
        rejected.update(unsafe)
        while True:
            added={name for name,dependencies in definitions.items() if dependencies & rejected}-rejected
            if not added:break
            rejected.update(added)
    return {'macros': sorted(definitions), 'unsafe': sorted(unsafe),
            'active_xassert':not assertion_undefined and bool(assertions['XASSERT']) and all(assertions['XASSERT']),
            'literal_unsafe':sorted(literal_unsafe|position_unsafe),'literal_position_unsafe':sorted(position_unsafe),
            'literal_int32':bool(int_widths) and all(int_widths),
            'literal_long_bits':int(next(iter(long_widths)))*8 if len(long_widths)==1 and long_widths<={'4','8'} else None,
            'literal_parameters':{name:list(next(iter(forms))) for name,forms in shapes.items() if len(forms)==1 and None not in forms},
            'literal_unused':{name:[i for i in range(len(next(iter(forms)))) if all(row[i]==0 for row in usage[name])]
                              for name,forms in shapes.items() if len(forms)==1 and None not in forms}}


def cached_macro_names(project, source, name, command, config, headers, observe_headers, guard_facts=False):
    from analysis_summaries import cached_check
    def run():
        result = subprocess.run([*command, '-E', '-dD', str(source)], capture_output=True,
                                timeout=config.get('timeout_seconds', 90))
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors='replace')[-2000:])
        if observe_headers() != headers:
            raise HeaderDrift('Headers changed during macro preprocessing')
        return terminal_guard_macro_facts(result.stdout)
    def validate(output):
        if not all(isinstance(output.get(key), list) and all(isinstance(m, str) and re.fullmatch(r'[A-Za-z_]\w*', m) for m in output[key]) for key in ('macros', 'unsafe')):
            raise ValueError('Invalid macro-name cache')
    contract = {'scope': 'Active macro definitions throughout ' + source.relative_to(project).as_posix() + '/' + name,
                'claims': ['Generated member names cannot collide with an observed macro, including definitions later undefined'],
                'assumptions': {'headers': headers, 'compiler_sha256': config['compiler_sha256'], 'command': command,
                                'reader_sha256': digest((inspect.getsource(cached_macro_names) + inspect.getsource(terminal_guard_macro_facts)).encode())},
                'limits': 'Macro names and conservative counter/pragma/token-pasting dependency closure; includes historical definitions; no runtime effect classification'}
    output, observation = cached_check(project, 'c-cleanup-macros:' + source.relative_to(project).as_posix() + ':' + name,
                                      [{'path': str(source)}], contract, run, validate)
    return (output if guard_facts else output['macros']), observation['hit']


def cached_analysis(project, source, name, command, config, headers, run):
    """Reuse rule findings without promoting them into accepted source edits"""
    from analysis_summaries import cached_check
    # external solver availability and binary checks remain owned by their runner
    if config.get('cbmc'):
        return run(), False
    def validate(output):
        if (not isinstance(output, dict) or not isinstance(output.get('groups'), list)
                or not isinstance(output.get('functions'), dict)
                or not isinstance(output.get('blocked'), dict)
                or not isinstance(output.get('manual_review'), list)
                or not isinstance(output.get('field_signs'), list)):
            raise ValueError('Invalid cached cleanup analysis')
        size = source.stat().st_size
        for group in output['groups']:
            if group.get('rule') not in RULES or group.get('function') not in cleanup_scope_map(output):
                raise ValueError('Invalid cached cleanup group')
            a, b = group['dependency_scope']
            if not 0 <= a <= b <= size or any(
                    type(start) is not int or type(end) is not int or not a <= start <= end <= b
                    or not isinstance(text, str) for start, end, text in group['edits']):
                raise ValueError('Invalid cached cleanup edit range')
    contract = {'scope': 'Cleanup rule findings for ' + source.relative_to(project).as_posix() + '/' + name,
                'claims': ['Cached analyzer output belongs to these exact frontend and rule inputs'],
                'assumptions': {'headers': headers, 'command': command, 'config': config,
                                'implementation': ANALYSIS_IMPLEMENTATION, 'schema': 'c-cleanup-analysis-v1'},
                'limits': 'Candidate cache only; current contracts, source/header checks and profile consensus still apply'}
    output, observation = cached_check(project, 'c-cleanup-analysis:' + source.relative_to(project).as_posix() + ':' + name,
                                      [{'path': str(source)}], contract, run, validate)
    return output, observation['hit']


def digest(data):
    return hashlib.sha256(data).hexdigest()


# pin the loaded frontend implementation, even if another agent edits tools later
FRONTEND_READER_SHA = digest(inspect.getsource(load_ast).encode())
FRONTEND_COMPACTOR_SHA = digest(inspect.getsource(compact_tree).encode())


def canonical(node):
    typ = node.get('type', {})
    return typ.get('desugaredQualType', typ.get('qualType', ''))


def ref(node):
    node = unwrap(node)
    return node.get('referencedDecl', {}).get('id') if node.get('kind') == 'DeclRefExpr' else None


def assignment(node):
    return node.get('inner', []) if node.get('kind') == 'BinaryOperator' and node.get('opcode') == '=' else []


def constant(node):
    node = unwrap(node)
    return int(node['value'], 0) if node.get('kind') == 'IntegerLiteral' else None


def valid_effect_conditions(conditions, arity):
    return (isinstance(conditions, list) and bool(conditions)
            and all(isinstance(clause, list) and bool(clause)
                    and all(isinstance(term, dict) and set(term) == {'argument', 'not_equal'}
                            and type(term['argument']) is int and 0 <= term['argument'] < arity
                            and type(term['not_equal']) is int for term in clause)
                    for clause in conditions))


from refactor_c_patterns import CleanupPatterns


class CleanupAnalyzer(CleanupPatterns):
    def __init__(self, tree, data, source, config):
        self.tree, self.data, self.source, self.config = tree, data, source, config
        self.nodes, self.parents, self.refs, self.functions = {}, {}, defaultdict(list), []
        # A frontend tree and source bytes stay fixed for one analyzer
        self._span_cache, self._editable_cache, self._syntax_identity_cache = {}, {}, {}
        self._source_location_observer = False
        self.aliases = {}
        self.blocked = Counter()
        self.relay_deferrals = defaultdict(set)
        self.literal_deferrals = defaultdict(set)
        unsupported_methods=set()
        for node, parents in walk(tree):
            self._source_location_observer |= node.get('kind') == 'SourceLocExpr'
            if (node.get('kind') in ('CXXMethodDecl', 'CXXConstructorDecl', 'CXXDestructorDecl', 'CXXConversionDecl')
                    and node.get('id') not in unsupported_methods
                    and physical_span(node, source) and any(n.get('kind') == 'CompoundStmt' for n in node.get('inner', []))):
                self.blocked['unsupported_cpp_method'] += 1
                unsupported_methods.add(node.get('id'))
            if 'id' in node:
                self.nodes[node['id']], self.parents[node['id']] = node, parents
            if node.get('kind') == 'DeclRefExpr':
                self.refs[ref(node)].append(node)
            if node.get('kind') == 'TypedefDecl':
                self.aliases[node.get('name')] = re.sub(r'\b(?:struct|union|enum)\s+', '', canonical(node))
            if (node.get('kind') == 'FunctionDecl' and self.span(node)
                    and any(n.get('kind') == 'CompoundStmt' for n in node.get('inner', []))):
                self.functions.append(node)

    def type_name(self, node):
        name = re.sub(r'\b(?:struct|union|enum)\s+', '', canonical(node))
        for _ in range(8):
            updated = re.sub(r'\b[A-Za-z_]\w*\b', lambda m: self.aliases.get(m[0], m[0]), name)
            if updated == name:
                break
            name = updated
        return name

    def span(self, node):
        key = id(node)
        if key not in self._span_cache:
            self._span_cache[key] = (node, self.uncached_span(node))
        return self._span_cache[key][1]

    def uncached_span(self, node):
        span = physical_span(node, self.source)
        return span if span and 0 <= span[0] <= span[1] <= len(self.data) else None

    def text(self, node):
        span = self.span(node)
        return self.data[slice(*span)].decode('utf-8') if span else None

    def editable(self, node):
        key = id(node)
        if key not in self._editable_cache:
            self._editable_cache[key] = (node, self.uncached_editable(node))
        return self._editable_cache[key][1]

    def uncached_editable(self, node):
        span = self.span(node)
        if not span:
            return False
        text = self.data[slice(*span)].decode('utf-8')
        return (not any(t.lastgroup == 'comment' or t.group() == '#' for t in TOKEN.finditer(text))
                and all(self.span(n) for n, _ in walk(node) if n.get('range')))

    def statement_span(self, node):
        span = self.span(node)
        if not span:
            return None
        end = span[1]
        while end < len(self.data) and self.data[end:end + 1] in (b' ', b'\t'):
            end += 1
        if self.data[end:end + 1] == b';':
            end += 1
        elif (node.get('kind') == 'ForStmt' and node.get('inner', [])
              and node['inner'][-1].get('kind') == 'CompoundStmt'
              and self.data[span[1] - 1:span[1]] == b'}'):
            return span
        elif self.data[span[1] - 1:span[1]] != b';':
            return None
        return span[0], end

    def declaration_edit(self, identifier, removed=None):
        decl = self.nodes.get(identifier, {})
        parents = self.parents.get(identifier, ())
        statement = parents[-1] if parents else {}
        siblings = statement.get('inner', [])
        if (decl.get('kind') != 'VarDecl' or statement.get('kind') != 'DeclStmt'
                or not self.editable(statement) or any(n.get('kind') != 'VarDecl'
                or n.get('storageClass') or n.get('inner') and not n.get('init')
                or any(c.get('kind','').endswith('Attr') for c in n.get('inner',[])) for n in siblings)):
            return None
        if any(re.search(r'\b(?:const|volatile|restrict|_Atomic)\b', canonical(n)) for n in siblings):
            return None
        span = self.statement_span(statement)
        if not span:
            return None
        raw = self.data[slice(*span)].decode('utf-8')
        first = siblings[0]['loc']['offset'] - span[0]
        prefix = raw[:first].rstrip()
        prefix = re.sub(r'(?:\s*\*)+\s*$', '', prefix).rstrip()
        removed = {identifier} if removed is None else removed
        if any(n['id'] in removed and n.get('init') for n in siblings):return None
        # Keep initialized siblings verbatim; commas inside initializers stay unsupported
        parts = raw[len(prefix):].rstrip().rstrip(';').split(',')
        names = [re.fullmatch(r'\s*\**\s*([A-Za-z_]\w*)\s*(?:\[\s*\d+\s*\])?\s*(?:=\s*[\s\S]+)?', p) for p in parts]
        if not all(names) or [m[1] for m in names] != [n['name'] for n in siblings]:
            return None
        kept = [p.strip() for p, n in zip(parts, siblings) if n['id'] not in removed]
        return [*span, prefix + ' ' + ', '.join(kept) + ';' if kept else '']

    def pure(self, node):
        if not self.editable(node) or re.search(r'\b(?:volatile|_Atomic)\b', canonical(node)):
            return False
        kind = node.get('kind')
        if kind in ('IntegerLiteral', 'DeclRefExpr'):
            return True
        if kind in ('ImplicitCastExpr', 'ParenExpr', 'MemberExpr'):
            return all(self.pure(n) for n in node.get('inner', []))
        if kind == 'ArraySubscriptExpr':
            return self.pure(node['inner'][0]) and constant(node['inner'][1]) is not None
        if kind == 'UnaryOperator' and node.get('opcode') == '&':
            return self.stable_lvalue(node['inner'][0])
        return False

    def stable_lvalue(self, node):
        node = unwrap(node)
        if not self.pure(node):
            return False
        if node.get('kind') == 'DeclRefExpr':
            return True
        if node.get('kind') == 'ArraySubscriptExpr':
            return constant(node['inner'][1]) is not None and self.stable_lvalue(node['inner'][0])
        while node.get('kind') == 'MemberExpr' and not node.get('isArrow'):
            node = unwrap(node['inner'][0])
        if node.get('kind') == 'DeclRefExpr':
            return True
        if node.get('kind') == 'MemberExpr' and node.get('isArrow'):
            base = unwrap(node['inner'][0])
            identifier = ref(base)
            return bool(identifier and not self.escapes(identifier))
        return False

    def escapes(self, identifier):
        for use in self.refs[identifier]:
            parents = list(self.parents[use['id']])
            read = False
            while parents and parents[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
                read |= parents[-1].get('castKind') == 'LValueToRValue'
                parents.pop()
            if parents and parents[-1].get('kind') == 'UnaryOperator' and parents[-1].get('opcode') == '&':
                return True
            decl = self.nodes.get(identifier, {})
            if not read and parents and (integer(decl.get('type')) or canonical(decl).endswith('*')):
                parent = parents[-1]
                write = (parent.get('kind') in ('BinaryOperator', 'CompoundAssignOperator')
                         and parent.get('opcode') in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>=')
                         and ref(parent['inner'][0]) == identifier)
                write |= parent.get('kind') == 'UnaryOperator' and parent.get('opcode') in ('++', '--')
                if not write and parent.get('kind') != 'UnaryExprOrTypeTraitExpr':
                    return True
        return False

    def writes(self, identifier):
        result = []
        for use in self.refs[identifier]:
            parents = list(self.parents[use['id']])
            while parents and parents[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
                parents.pop()
            if not parents:
                continue
            node = parents[-1]
            if (node.get('kind') == 'UnaryOperator' and node.get('opcode') in ('++', '--')
                    or node.get('kind') in ('BinaryOperator', 'CompoundAssignOperator')
                    and node.get('opcode') in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>=')
                    and ref(node['inner'][0]) == identifier):
                result.append(use)
        return result

    def same_conversion(self, source, temporary, destination):
        src, tmp, dst = (integer(n.get('type')) for n in (unwrap(source), temporary, destination))
        if not all((src, tmp, dst)):
            return canonical(unwrap(source)) == canonical(temporary) == canonical(destination)
        value = Value(src, src.bounds, ('relay_input',))
        before = convert(convert(value, tmp, self.config.get('twos_complement', False)), dst, self.config.get('twos_complement', False))
        after = convert(value, dst, self.config.get('twos_complement', False))
        return before.safe and after.safe and bit_normal(before.term, dst.bits) == bit_normal(after.term, dst.bits)

    def group(self, rule, fn, edits, proof):
        return {'rule': rule, 'function': fn['name'], 'edits': edits,
                'dependency_scope': list(self.span(fn)), 'proof': proof}

    def void_cast_prefix(self, node):
        begin=node.get('range',{}).get('begin',{})
        if 'offset'not in begin or 'expansionLoc'in begin or 'spellingLoc'in begin:return None
        if begin.get('file')and Path(begin['file']).resolve()!=self.source.resolve():return None
        start=begin['offset'];prefix=[]
        for token in TOKEN.finditer(self.data[start:].decode('utf-8')):
            prefix.append(token)
            if len(prefix)==3:break
        if [t.group()for t in prefix]!=['(','void',')']:return None
        return start,start+prefix[-1].end()

    def discard_calls(self, fn):
        edits = []
        for node, parents in walk(fn):
            if (node.get('kind') != 'CStyleCastExpr' or canonical(node) != 'void'
                    or not parents or not self.discard_context(node, parents[-1])):
                continue
            prefix=self.void_cast_prefix(node)
            if prefix is None:continue
            call = unwrap(node['inner'][0])
            if call.get('kind') != 'CallExpr':
                continue
            callee = self.nodes.get(ref(call['inner'][0]), {})
            spelling=self.type_name(call)
            scalar = (spelling.endswith('*')or re.search(r'\(\s*(?:__\w+\s+)*\*',spelling)
                      or re.fullmatch(r'(?:(?:signed|unsigned)\s+)?(?:char|short(?: int)?|int|long(?: int| long(?: int)?)?|__int64|__int128|float|double|long double|bool|_Bool|void)',spelling))
            if callee.get('kind')!='FunctionDecl' or not scalar or any(n.get('kind') in ('WarnUnusedResultAttr', 'NoDiscardAttr') for n in callee.get('inner', [])):
                self.blocked['discard_result_attribute_or_indirect_call'] += 1
                continue
            edits.append([*prefix,''])
        return [self.group('discard_void_call', fn, edits, 'Discarded direct scalar/function-pointer result; evaluation and sequencing unchanged; no nodiscard attribute or type observer')] if edits else []

    def relays(self, fn, nodes):
        groups = []
        for index, (first, second) in enumerate(zip(nodes, nodes[1:])):
            left, right = assignment(first), assignment(second)
            if len(left) != 2 or len(right) != 2 or not self.editable(first) or not self.editable(second):
                continue
            identifier = ref(left[0])
            declaration = self.declaration_edit(identifier)
            if (not identifier or not declaration or self.escapes(identifier)
                    or not (integer(self.nodes[identifier].get('type')) or canonical(self.nodes[identifier]).endswith('*'))
                    or ref(right[1]) != identifier or not self.pure(left[1]) or not self.stable_lvalue(right[0])
                    or not self.same_conversion(left[1], self.nodes[identifier], right[0])):
                continue
            if any(ref(n) == identifier for n, _ in walk(right[0])):
                continue
            single = len(self.refs[identifier]) == 2
            if not single:
                following = assignment(nodes[index + 2]) if index + 2 < len(nodes) else []
                if (len(following) != 2 or ref(following[0]) != identifier
                        or any(ref(n) == identifier for n, _ in walk(following[1]))):
                    continue
            one, two = self.statement_span(first), self.span(right[1])
            if one and two:
                groups.append(self.group('adjacent_relay', fn,
                    ([declaration] if single else []) + [[*one, ''], [*two, self.text(left[1])]],
                    'Adjacent pure transfer; existing integer-conversion normalizer proves destination value; local removed or next statement kills version'))
        return groups

    def return_relays(self, fn, nodes):
        groups = []
        for first, last in zip(nodes, nodes[1:]):
            pair = assignment(first)
            if len(pair) != 2 or last.get('kind') != 'ReturnStmt' or len(last.get('inner', [])) != 1:
                continue
            identifier = ref(pair[0]); declaration = self.declaration_edit(identifier)
            if (not declaration or len(self.refs[identifier]) != 2 or ref(last['inner'][0]) != identifier
                    or not self.editable(first) or not self.editable(last)
                    or any(n.get('castKind') == 'UserDefinedConversion' for n, _ in walk(pair[1]))
                    or not (integer(self.nodes[identifier].get('type')) or canonical(self.nodes[identifier]).endswith('*'))
                    or not self.same_conversion(pair[1], self.nodes[identifier], last['inner'][0])):
                continue
            expression = self.text(pair[1])
            groups.append(self.group('return_relay', fn,
                [declaration, [*self.statement_span(first), ''], [*self.statement_span(last), 'return ' + expression + ';']],
                'One assignment then return; nonescaping primitive/pointer local; exact final conversion proved over declared input domain'))
        return groups

    def abort_assertions(self, fn, nodes):
        body = next((child for child in fn.get('inner', []) if child.get('kind') == 'CompoundStmt'), {})
        if nodes is not body.get('inner'):
            return []
        if not self.config.get('cleanup_guard_macros', {}).get('active_xassert'):
            return []
        flags = self.config.get('arguments', []) + [a for p in self.config.get('configurations', {}).values() for a in p]
        if self.source.suffix.lower() in ('.cpp', '.cc', '.cxx') or any('c++' in flag or flag == '/TP' for flag in flags):
            return []
        groups = []
        for node, _ in walk(fn):
            if node.get('kind') != 'IfStmt' or len(node.get('inner', [])) != 2 or not self.editable(node):
                continue
            condition, failure = node['inner']
            statements = failure.get('inner', []) if failure.get('kind') == 'CompoundStmt' else [failure]
            if len(statements) != 1 or statements[0].get('kind') != 'CallExpr':
                continue
            call = statements[0]
            callee = self.nodes.get(ref(call.get('inner', [{}])[0]), {})
            if callee.get('name') != 'abort' or len(call.get('inner', [])) != 1:
                continue
            if not (any(n.get('kind') in ('NoReturnAttr', 'C11NoReturnAttr') for n in callee.get('inner', []))
                    or re.search(r'__attribute__\s*\(\(\s*noreturn\s*\)\)', canonical(callee))):
                continue
            span = self.statement_span(node)
            if not span and failure.get('kind') == 'CompoundStmt':
                span = self.span(node)
            condition_span = self.span(condition)
            if not span or not condition_span or not self.editable(condition):
                continue
            text = self.data[slice(*span)].decode('utf-8')
            facts = self.config['cleanup_guard_macros']
            spellings = list(TOKEN.finditer(text))
            if (any(t.lastgroup == 'comment' or t.group() == '#' for t in spellings)
                    or {t.group() for t in spellings if t.lastgroup == 'identifier'} & set(facts.get('unsafe', []))):
                continue
            expression = self.data[slice(*condition_span)].decode('utf-8')
            if re.search(r'\b(?:__LINE__|__FILE__|__builtin_LINE|__builtin_FILE|__builtin_COLUMN|__builtin_source_location)\b', expression):
                continue
            value = unwrap(condition)
            if value.get('kind') == 'UnaryOperator' and value.get('opcode') == '!':
                check = self.text(value['inner'][0])
            else:
                check = '!(' + expression + ')'
            replacement = 'XASSERT(' + check + ');'
            replacement += '\n' * (text.count('\n') - replacement.count('\n'))
            group = self.group('abort_to_xassert', fn, [[*span, replacement]],
                'Exact no-else abort guard; actual XASSERT expands to a single condition evaluation and terminal abort in every participating profile; Debug diagnostics are intentionally added')
            group['preserve_line_counts'] = True
            groups.append(group)
        if not groups:
            return []
        return [dict(groups[0], edits=[edit for group in groups for edit in group['edits']])]

    def repeated_terminal_guards(self, fn, nodes):
        # compare actual expanded semantics, never an assertion's name
        if self._source_location_observer:
            return []
        flags = self.config.get('arguments', []) + [a for p in self.config.get('configurations', {}).values() for a in p]
        if self.source.suffix.lower() in ('.cpp', '.cc', '.cxx') or any('c++' in flag or flag == '/TP' for flag in flags):
            return []

        def pure_key(node):
            kind = node.get('kind')
            typ = canonical(node)
            if re.search(r'\b(?:volatile|_Atomic|float|double|_Complex)\b', typ):
                return None
            allowed = {'IntegerLiteral', 'DeclRefExpr', 'MemberExpr', 'ImplicitCastExpr',
                       'CStyleCastExpr', 'ParenExpr', 'BinaryOperator', 'UnaryOperator',
                       'UnaryExprOrTypeTraitExpr', 'ArraySubscriptExpr'}
            if kind not in allowed:
                return None
            if kind == 'BinaryOperator' and node.get('opcode') not in ('+', '-', '*', '/', '%', '<<', '>>', '&', '|', '^', '==', '!=', '<', '>', '<=', '>=', '&&', '||'):
                return None
            if kind == 'UnaryOperator' and node.get('opcode') not in ('!', '~', '-', '+', '*', '&'):
                return None
            if kind == 'UnaryExprOrTypeTraitExpr' and node.get('name') != 'sizeof':
                return None
            if kind == 'DeclRefExpr':
                decl = self.nodes.get(ref(node), {})
                if decl.get('kind') not in ('VarDecl', 'ParmVarDecl', 'EnumConstantDecl'):
                    return None
                if re.search(r'\b(?:volatile|_Atomic)\b', canonical(decl)):
                    return None
            children = [pure_key(n) for n in node.get('inner', [])]
            if any(n is None for n in children):
                return None
            numeric = integer(node.get('type'))
            if kind == 'IntegerLiteral' and numeric:
                return ('integer_constant', numeric.bits, numeric.signed, int(node['value'], 0))
            if kind == 'ParenExpr' and len(children) == 1:
                return children[0]
            if kind in ('ImplicitCastExpr', 'CStyleCastExpr') and numeric and len(children) == 1:
                child = children[0]
                if child[0] == 'integer_constant' and numeric.bounds[0] <= child[3] <= numeric.bounds[1]:
                    return ('integer_constant', numeric.bits, numeric.signed, child[3])
            arg_type = canonical({'type': node.get('argType', {})})
            if kind == 'UnaryExprOrTypeTraitExpr' and any(not re.fullmatch(r'\s*\d+\s*', dimension) for dimension in re.findall(r'\[([^]]*)\]', arg_type)):
                return None
            return (kind, typ, node.get('opcode'), node.get('value'), ref(node),
                    node.get('referencedMemberDecl'), node.get('isArrow'), node.get('castKind'), node.get('name'), arg_type, tuple(children))

        def comparison_operand(node):
            while node.get('kind') == 'ParenExpr':
                node = node['inner'][0]
            numeric = integer(node.get('type'))
            if node.get('kind') == 'IntegerLiteral' and numeric:
                value = int(node['value'], 0)
                return ('comparison_constant', value), (value, value)
            if node.get('kind') in ('ImplicitCastExpr', 'CStyleCastExpr') and numeric:
                child = node.get('inner', [])
                if len(child) == 1 and integer(child[0].get('type')):
                    key, bounds = comparison_operand(child[0])
                    if bounds and numeric.bounds[0] <= bounds[0] and bounds[1] <= numeric.bounds[1]:
                        return key, bounds
            return pure_key(node), numeric.bounds if numeric else None

        def condition_key(node, negate=False):
            if pure_key(node) is None:
                return None
            while node.get('kind') == 'ParenExpr':
                node = node['inner'][0]
            children = node.get('inner', [])
            opcode = node.get('opcode')
            if node.get('kind') == 'UnaryOperator' and opcode == '!':
                return condition_key(children[0], not negate)
            if node.get('kind') == 'BinaryOperator':
                if opcode in ('&&', '||'):
                    logical = {'&&': '||', '||': '&&'}[opcode] if negate else opcode
                    return ('logical', logical, *(condition_key(child, negate) for child in children))
                if opcode in ('==', '!=', '<', '>', '<=', '>='):
                    # Float/atomic/volatile operands have already been rejected
                    comparison = {'==': '!=', '!=': '==', '<': '>=', '>': '<=', '<=': '>', '>=': '<'}[opcode] if negate else opcode
                    return ('comparison', comparison, *(comparison_operand(child)[0] for child in children))
            return ('truth', negate, pure_key(node))

        def guard(node):
            value = unwrap(node)
            if (value.get('kind') == 'CStyleCastExpr' and canonical(value) == 'void'
                    and len(value.get('inner', [])) == 1 and constant(value['inner'][0]) == 0):
                return ('noop',)
            # a do/while-zero wrapper must contain exactly one terminating guard
            if node.get('kind') == 'DoStmt':
                body, condition = node.get('inner', [{}, {}])
                if constant(condition) != 0 or body.get('kind') != 'CompoundStmt' or len(body.get('inner', [])) != 1:
                    return None
                node = body['inner'][0]
            if node.get('kind') != 'IfStmt' or len(node.get('inner', [])) != 2:
                return None
            condition, failure = node['inner']
            statements = failure.get('inner', []) if failure.get('kind') == 'CompoundStmt' else [failure]
            if not statements or any(n.get('kind') != 'CallExpr' for n in statements):
                return None
            terminal = statements[-1]
            callee = self.nodes.get(ref(terminal.get('inner', [{}])[0]), {})
            noreturn = any(n.get('kind') in ('NoReturnAttr', 'C11NoReturnAttr') for n in callee.get('inner', []))
            noreturn |= bool(re.search(r'__attribute__\s*\(\(\s*noreturn\s*\)\)', canonical(callee)))
            if not noreturn:
                return None
            return condition_key(condition)

        def extent(node):
            span = self.statement_span(node)
            if span:
                return span
            if node.get('kind') == 'IfStmt' and self.editable(node) and node.get('inner', [])[-1].get('kind') == 'CompoundStmt':
                return self.span(node)
            begin = node.get('range', {}).get('begin', {}).get('expansionLoc', {})
            end = node.get('range', {}).get('end', {}).get('expansionLoc', {})
            if ('offset' not in begin or begin.get('offset') != end.get('offset')
                    or begin.get('isMacroArgExpansion') or end.get('isMacroArgExpansion')
                    or begin.get('file') and Path(begin['file']).resolve() != self.source.resolve()):
                return None
            start = begin['offset']
            text = self.data[start:].decode('utf-8')
            stream = iter(TOKEN.finditer(text))
            first, opening = next(stream, None), next(stream, None)
            if first is None or opening is None or first.lastgroup != 'identifier' or opening.group() != '(':
                return None
            tokens = [first, opening]
            depth = 1
            for token in stream:
                tokens.append(token)
                if token.lastgroup == 'comment' or token.group() == '#':
                    return None
                if token.group() == '(':
                    depth += 1
                elif token.group() == ')':
                    depth -= 1
                    if depth == 0:
                        terminator = next(stream, None)
                        if terminator is not None and terminator.group() == ';':
                            facts = self.config.get('cleanup_guard_macros', {})
                            names = {t.group() for t in tokens if t.lastgroup == 'identifier'}
                            if tokens[0].group() not in facts.get('macros', []) or names & set(facts.get('unsafe', [])):
                                return None
                            # token positions are characters; edits use UTF-8 bytes
                            return start, start + len(text[:terminator.end()].encode('utf-8'))
                        return None
            return None

        groups = []
        for first, second in zip(nodes, nodes[1:]):
            # a label before the first check cannot bypass it; keep all labels
            while first.get('kind') in ('LabelStmt', 'CaseStmt', 'DefaultStmt') and first.get('inner'):
                first = first['inner'][-1]
            key = guard(first)
            if key is None or key != guard(second):
                continue
            a, b = extent(first), extent(second)
            if not a or not b or a[1] > b[0] or self.data[a[1]:b[0]].strip():
                continue
            spellings = [list(TOKEN.finditer(self.data[slice(*span)].decode('utf-8'))) for span in (a, b)]
            if (not all(spellings) or (spellings[0][0].group() != spellings[1][0].group()
                    and spellings[1][0].group() != 'if')
                    or any(t.lastgroup == 'comment' or t.group() == '#' for row in spellings for t in row)):
                continue
            preserve = not self.config.get('cleanup_layout', {}).get('allow_diagnostic_line_changes', False)
            replacement = '\n' * self.data[slice(*b)].count(b'\n') if preserve else ''
            group = self.group('repeated_terminal_guard', fn, [[*b, replacement]],
                'Equivalent adjacent terminal guards; identical pure conditions after exact constants and comparison-only value-preserving integer conversions proved over complete source ranges; no intervening effects; failure cannot reach the second guard')
            group['terminal_guard_proof'] = key != ('noop',)
            if preserve:
                group['preserve_line_counts'] = True
            groups.append(group)
        return groups

    def guards(self, fn, nodes):
        groups = []
        for first, second in zip(nodes, nodes[1:]):
            if first.get('kind') != 'IfStmt' or second.get('kind') != 'IfStmt':
                continue
            a, b = first.get('inner', []), second.get('inner', [])
            if len(a) != 2 or len(b) != 2 or not self.editable(first) or not self.editable(second):
                continue
            def result(body):
                if body.get('kind') == 'CompoundStmt' and len(body.get('inner', [])) == 1:
                    body = body['inner'][0]
                return constant(body['inner'][0]) if body.get('kind') == 'ReturnStmt' and len(body.get('inner', [])) == 1 else None
            value = result(a[1])
            if (value is None or value != result(b[1])
                    or any(n.get('castKind') == 'UserDefinedConversion' for c in (a[0], b[0]) for n, _ in walk(c))
                    or any(not integer(unwrap(c).get('type')) and canonical(unwrap(c)) != 'bool'
                           and not canonical(unwrap(c)).endswith('*') for c in (a[0], b[0]))):
                continue
            end = self.statement_span(second) or self.span(second)
            if self.span(first) and end:
                def condition(node):
                    node = unwrap(node)
                    text = self.text(node)
                    simple = node.get('kind') in ('DeclRefExpr', 'MemberExpr', 'CallExpr', 'IntegerLiteral', 'UnaryOperator', 'CStyleCastExpr')
                    simple |= node.get('kind') == 'BinaryOperator' and node.get('opcode') in ('==', '!=', '<', '>', '<=', '>=', '&&', '||')
                    return text if simple else '(' + text + ')'
                groups.append(self.group('equal_return_guards', fn,
                    [[self.span(first)[0], end[1], 'if (' + condition(a[0]) + ' || ' + condition(b[0]) + ')\n    return ' + str(value) + ';']],
                    'Same literal return; left-to-right short circuit retains condition order and effects'))
        return groups

    def masked_counter(self, fn, nodes):
        groups = []
        for first, second, check in zip(nodes, nodes[1:], nodes[2:]):
            a, b = assignment(first), assignment(second)
            conds = check.get('inner', [])
            if len(a) != 2 or len(b) != 2 or check.get('kind') != 'IfStmt' or not conds:
                continue
            identifier = ref(a[0]); declaration = self.declaration_edit(identifier)
            if not declaration or len(self.refs[identifier]) != 3 or ref(b[1]) != identifier:
                continue
            field, expr = unwrap(b[0]), unwrap(a[1])
            typ = integer(field.get('type')); tmp = integer(self.nodes[identifier].get('type'))
            if (not typ or typ.signed or typ.bits not in (8, 16) or not tmp or tmp.bits != 32
                    or self.nodes.get(field.get('referencedMemberDecl'), {}).get('isBitfield')
                    or not self.stable_lvalue(field) or expr.get('kind') != 'BinaryOperator'
                    or expr.get('opcode') not in ('+', '-') or constant(expr['inner'][1]) != 1
                    or self.text(unwrap(expr['inner'][0])) != self.text(field)):
                continue
            condition = unwrap(conds[0])
            while condition.get('kind') == 'BinaryOperator' and condition.get('opcode') in ('&&', '||'):
                condition = unwrap(condition['inner'][0])
            if (condition.get('kind') != 'BinaryOperator' or condition.get('opcode') not in ('==', '!=')
                    or constant(condition['inner'][1]) not in (0, (1 << typ.bits) - 1)):
                continue
            mask = unwrap(condition['inner'][0])
            if (mask.get('kind') != 'BinaryOperator' or mask.get('opcode') != '&'
                    or ref(mask['inner'][0]) != identifier or constant(mask['inner'][1]) != (1 << typ.bits) - 1
                    or not all(self.editable(n) for n in (first, second, condition))):
                continue
            one, two = self.statement_span(first), self.statement_span(second)
            if one and two:
                value = self.text(field)
                groups.append(self.group('unsigned_counter_mask', fn,
                    [declaration, [*one, ('++' if expr['opcode'] == '+' else '--') + value + ';'],
                     [*two, ''], [*self.span(condition), value + ' ' + condition['opcode'] + ' ' + self.text(condition['inner'][1])]],
                    'Unsigned8/16 stored low bits equal promoted +/-1; immediate full-width mask test; stable lvalue'))
        return groups

    def typed_allocation(self, fn, nodes):
        groups = []
        for first, second in zip(nodes, nodes[1:]):
            a, b = assignment(first), assignment(second)
            if len(a) != 2 or len(b) != 2:
                continue
            base, typed = ref(a[0]), ref(b[0])
            call, cast = unwrap(a[1]), unwrap(b[1])
            decl = self.declaration_edit(base)
            if (not decl or not typed or base == typed or cast.get('kind') != 'CStyleCastExpr'
                    or ref(cast['inner'][0]) != base or call.get('kind') != 'CallExpr'):
                continue
            callee = self.nodes.get(ref(call['inner'][0]), {})
            contract = self.config.get('allocation_contracts', {}).get(callee.get('name'))
            if not contract or not contract.get('fresh_nonnull'):
                self.blocked['allocation_contract_required'] += 1
                continue
            typed_decl = self.nodes[typed]
            if (callee.get('kind') != 'FunctionDecl' or typed_decl.get('kind') not in ('VarDecl', 'ParmVarDecl')
                    or typed_decl.get('storageClass') or not any(p.get('id') == fn['id'] for p in self.parents.get(typed, ()))
                    or any(n.get('kind') == 'AsmLabelAttr' for n in callee.get('inner', []))):
                continue
            symbol = callee.get('mangledName', callee['name'])
            if not re.fullmatch('_?' + re.escape(callee['name']) + r'(?:@[0-9]+)?', symbol):
                self.blocked['allocator_non_c_linkage'] += 1
                continue
            if callee.get('storageClass') == 'static' and (Path(self.config['project_root']) / contract['source']).resolve() != self.source.resolve():
                continue
            if (len(self.writes(base)) != 1 or len(self.writes(typed)) != 1 or self.escapes(base) or self.escapes(typed)
                    or any(n.get('kind') in ('GotoStmt', 'IndirectGotoStmt', 'LabelStmt') for n, _ in walk(fn))
                    or not all(self.editable(n) for n in (first, second))):
                continue
            if (self.type_name(call) != self.type_name(self.nodes[base])
                    or self.type_name(self.nodes[typed]) != self.type_name(cast)):
                continue
            target = self.type_name(cast).removesuffix(' *')
            records = [n for n in self.nodes.values() if n.get('kind') in ('RecordDecl', 'CXXRecordDecl')
                       and n.get('completeDefinition') and n.get('tagUsed') == 'struct' and target == n.get('name')
                       and (n['kind'] == 'RecordDecl' or n.get('definitionData', {}).get('isStandardLayout'))]
            if len(records) != 1:
                continue
            fields = [n for n in records[0].get('inner', []) if n.get('kind') == 'FieldDecl']
            if not fields or fields[0].get('isBitfield') or self.type_name(fields[0]) + ' *' != self.type_name(self.nodes[base]):
                continue
            # the allocation descriptor must explicitly size this exact derived record
            args = call.get('inner', [])[1:]
            index = contract.get('descriptor_argument', 0)
            if index >= len(args):
                continue
            arg = unwrap(args[index])
            descriptor = self.nodes.get(ref(arg['inner'][0]), {}) if arg.get('kind') == 'UnaryOperator' and arg.get('opcode') == '&' else {}
            if not re.search(r'\bconst\b', canonical(descriptor)) or re.search(r'\bvolatile\b', canonical(descriptor)):
                self.blocked['mutable_allocation_descriptor'] += 1
                continue
            descriptor_name = re.sub(r'\bconst\s+', '', self.type_name(descriptor))
            descriptor_records = [n for n in self.nodes.values() if n.get('kind') == 'CXXRecordDecl'
                                  and n.get('completeDefinition') and n.get('name') == descriptor_name]
            if any(next((f for f in n.get('inner', []) if f.get('kind') == 'FieldDecl'), {}).get('isMutable')
                   for n in descriptor_records):
                self.blocked['mutable_allocation_descriptor'] += 1
                continue
            init = next((n for n in descriptor.get('inner', []) if n.get('kind') == 'InitListExpr'), {})
            size = unwrap(init.get('inner', [{}])[0])
            size_type = size.get('argType', {})
            if (size.get('kind') != 'UnaryExprOrTypeTraitExpr' or size.get('name') != 'sizeof'
                    or self.type_name({'type': size_type}) != target):
                self.blocked['allocation_descriptor_type_not_proved'] += 1
                continue
            end = self.statement_span(second)
            if not end:
                continue
            replacement = self.text(cast)
            value = self.text(cast['inner'][0])
            if not value or replacement.count(value) != 1:
                continue
            replacement = replacement.replace(value, self.text(call))
            edits = [decl, [*self.statement_span(first), ''], [*self.span(cast), replacement]]
            valid = True
            name, member = self.nodes[typed]['name'], fields[0]['name']
            for use in self.refs[base]:
                if use['id'] in (unwrap(a[0]).get('id'), unwrap(cast['inner'][0]).get('id')):
                    continue
                span = self.span(use)
                if not span or span[0] < end[1] or not self.editable(use):
                    valid = False; break
                parents = self.parents[use['id']]
                parents = list(parents)
                while parents and parents[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
                    parents.pop()
                parent = parents[-1] if parents else {}
                while parent.get('kind') == 'MemberExpr' and not parent.get('name'):
                    parents.pop()
                    parent = parents[-1] if parents else {}
                spelled_member = parent.get('kind') == 'MemberExpr' and parent.get('name') and self.editable(parent)
                if spelled_member and re.search(r'->\s*' + re.escape(parent['name']) + r'\b', self.text(parent)):
                    edits.append([*self.span(parent), name + '->' + member + '.' + parent['name']])
                else:
                    expression = '&' + name + '->' + member
                    if parent.get('kind') not in ('CallExpr', 'ReturnStmt', 'BinaryOperator', 'CompoundAssignOperator'):
                        expression = '(' + expression + ')'
                    edits.append([*span, expression])
            if valid:
                groups.append(self.group('typed_allocation_alias', fn, edits,
                    'Pinned fresh nonnull descriptor allocator; sizeof exact derived record; first base member; stable local pointers'))
        return groups

    def identity_dispatch(self, fn, nodes):
        groups = []
        def readonly(use):
            for parent in reversed(self.parents[use['id']]):
                if parent.get('kind')=='ParenExpr':continue
                return parent.get('kind')=='ImplicitCastExpr'and parent.get('castKind')=='LValueToRValue'
            return False
        for guard, assign, switch in zip(nodes, nodes[1:], nodes[2:]):
            a = assignment(assign)
            if guard.get('kind') != 'IfStmt' or len(guard.get('inner', [])) != 2 or len(a) != 2:
                continue
            table_expr = unwrap(a[1])
            if table_expr.get('kind') != 'ArraySubscriptExpr':continue
            index=unwrap(table_expr['inner'][1]);input_expr=index;offset=0;index_edit=None
            index_id=ref(index);index_decl=self.nodes.get(index_id,{})
            if index_decl.get('kind')=='VarDecl' and index_decl.get('init'):
                input_expr=unwrap(index_decl['inner'][-1])
            if input_expr.get('kind')=='BinaryOperator' and input_expr.get('opcode')=='-':
                left,right=input_expr['inner'];base=constant(right)
                if base is None or base<0 or integer(left.get('type'))!=integer(input_expr.get('type')):continue
                offset=base;input_expr=unwrap(left)
            parameter = ref(input_expr); decl = self.nodes.get(parameter, {})
            destination=ref(a[0]);declaration_edits=[]
            if decl.get('kind') != 'ParmVarDecl' or integer(decl.get('type')) is None or integer(decl['type']).signed:
                continue
            if not self.pure(input_expr):continue
            if any(not readonly(use)for use in self.refs[parameter]if use.get('id')!=unwrap(a[0]).get('id')):continue
            if index_decl.get('kind')=='VarDecl':
                ip=self.parents.get(index_id,());statement=ip[-1]if ip else {}
                if (integer(index_decl.get('type'))!=integer(decl.get('type'))or statement.get('kind')!='DeclStmt'
                        or len(statement.get('inner',[]))!=1 or index_decl.get('storageClass')or not self.editable(statement)):continue
                ispan=self.statement_span(statement)
                if not ispan or any(self.span(u)and ispan[1]<=self.span(u)[0]<self.span(assign)[0]
                                    for u in self.refs[parameter]):continue
                allowed_index={unwrap(table_expr['inner'][1]).get('id'),unwrap(guard['inner'][0]['inner'][0]).get('id')}if guard['inner'][0].get('kind')=='BinaryOperator'else set()
                if any(u.get('id')not in allowed_index for u in self.refs[index_id]):continue
                index_edit=[*ispan,'']
            if destination!=parameter:
                dest_decl=self.nodes.get(destination,{})
                if dest_decl.get('kind')!='VarDecl' or integer(dest_decl.get('type'))is None:continue
                removed=self.declaration_edit(destination)
                if removed is None:continue
                declaration_edits.append(removed)
            cond, ret = guard['inner']; cond = unwrap(cond)
            if (cond.get('kind') != 'BinaryOperator' or cond.get('opcode') != '>='
                    or self.text(unwrap(cond['inner'][0]))!=self.text(index) or ret.get('kind') != 'ReturnStmt'
                    or len(ret.get('inner', [])) != 1 or constant(ret['inner'][0]) != 0):
                continue
            size = constant(cond['inner'][1])
            table = ref(table_expr['inner'][0]); table_decl = self.nodes.get(table, {})
            parents = self.parents.get(table, ())
            init = next((n for n in table_decl.get('inner', []) if n.get('kind') == 'InitListExpr'), {})
            values = [constant(n) for n in init.get('inner', [])]
            mode_type = integer(decl.get('type'))
            if offset and integer(index.get('type'))!=mode_type:continue
            element_type = integer(table_expr.get('type'))
            if (not size or len(values) != size or None in values or table_decl.get('storageClass') != 'static'
                    or 'const ' not in canonical(table_decl) or len(self.refs[table]) != 1
                    or not parents or parents[-1].get('kind') != 'DeclStmt' or len(parents[-1].get('inner', [])) != 1):
                continue
            if not element_type or any(not mode_type.bounds[0] <= v <= mode_type.bounds[1]
                                       or not element_type.bounds[0] <= v <= element_type.bounds[1] for v in values):
                continue
            if destination!=parameter and any(not integer(dest_decl['type']).bounds[0]<=v<=integer(dest_decl['type']).bounds[1]for v in values):continue
            if offset+size-1>mode_type.bounds[1]:continue
            prefix=[]
            for candidate in nodes[nodes.index(assign)+1:]:
                if candidate.get('kind')=='SwitchStmt':switch=candidate;break
                if candidate.get('kind')!='IfStmt':break
                prefix.append(candidate)
            else:prefix=[]
            if switch.get('kind')!='SwitchStmt':prefix=[]
            if prefix:
                if destination!=parameter:continue
                def comparison_invariant(use):
                    parents=list(self.parents[use['id']])
                    while parents and parents[-1].get('kind')in('ParenExpr','ImplicitCastExpr'):parents.pop()
                    parent=parents[-1]if parents else {};parts=parent.get('inner',[])
                    if parent.get('kind')!='BinaryOperator'or parent.get('opcode')not in('==','!=')or len(parts)!=2:return False
                    other=parts[1]if ref(parts[0])==parameter else parts[0];value=constant(other)
                    return value is not None and all((v==value)==(i+offset==value)for i,v in enumerate(values))
                ranges=[self.span(n)for n in prefix]
                if not all(ranges)or any(not comparison_invariant(u)for u in self.refs[destination]
                        if self.span(u)and any(a<=self.span(u)[0]<b for a,b in ranges)):continue
            if switch.get('kind') == 'IfStmt':
                tail = nodes[nodes.index(assign) + 1:]
                def returns_zero(n):
                    if n.get('kind')=='CompoundStmt' and len(n.get('inner',[]))==1:return returns_zero(n['inner'][0])
                    return n.get('kind') == 'ReturnStmt' and len(n.get('inner', [])) == 1 and constant(n['inner'][0]) == 0
                def terminates(n):
                    if n.get('kind') == 'ReturnStmt':
                        return True
                    return n.get('kind') == 'CompoundStmt' and bool(n.get('inner')) and terminates(n['inner'][-1])
                if any(not readonly(use)for use in self.refs[parameter]if use.get('id')!=unwrap(a[0]).get('id')):continue
                if destination!=parameter and any(not readonly(use)for use in self.refs[destination]if use.get('id')!=unwrap(a[0]).get('id')):continue
                conditions=[];bodies=[];constants=[];valid=bool(tail)and returns_zero(tail[-1])
                def predicate(node,value,seen):
                    node=unwrap(node);parts=node.get('inner',[]);op=node.get('opcode')
                    if node.get('kind')!='BinaryOperator'or len(parts)!=2:return None
                    if op in('&&','||'):
                        left=predicate(parts[0],value,seen);right=predicate(parts[1],value,seen)
                        return None if left is None or right is None else left and right if op=='&&'else left or right
                    if op!='==':return None
                    other=parts[1]if ref(parts[0])==destination else parts[0]if ref(parts[1])==destination else {}
                    literal=constant(other)
                    if literal is None:return None
                    seen.add(literal);return value==literal
                for branch in tail[:-1]:
                    items = branch.get('inner', [])
                    if branch.get('kind') != 'IfStmt' or len(items) != 2 or not terminates(items[1]):
                        valid = False; break
                    seen=set()
                    if predicate(items[0],0,seen)is None or not self.editable(items[0]):valid=False;break
                    conditions.append(items[0]);bodies.append(items[1]);constants.append(seen)
                if not valid:continue
                omitted={j for j,(cond,body)in enumerate(zip(conditions,bodies))if returns_zero(body)and not any(predicate(cond,i+offset,set())for i in range(size))}
                def choice(value,skip):
                    return next((j for j,cond in enumerate(conditions)if j not in skip and predicate(cond,value,set())),None)
                for i,value in enumerate(values):
                    before=choice(value,set());after=choice(i+offset,omitted)
                    if before==after and (before is None or value==i+offset):continue
                    if not ((before is None or returns_zero(bodies[before]))and(after is None or returns_zero(bodies[after]))):valid=False;break
                begin=self.span(tail[0]);end=self.span(tail[-1]);edits=[]
                if destination!=parameter:
                    for use in self.refs[destination]:
                        if use.get('id')==unwrap(a[0]).get('id'):continue
                        span=self.span(use)
                        if not span or not begin or not end or not begin[0]<=span[0]<end[1]:valid=False;break
                        if not any(self.span(tail[j])[0]<=span[0]<self.span(tail[j])[1]for j in omitted):edits.append([*span,self.text(input_expr)])
                drop_guard=all(offset<=v<offset+size for j,seen in enumerate(constants)if j not in omitted for v in seen)
                if valid and all(self.editable(n) for n in (guard, assign, parents[-1])):
                    groups.append(self.group('identity_dispatch', fn,
                        [[*self.statement_span(n),'']for n in (assign,parents[-1])]+([[*self.statement_span(guard),'']]if drop_guard else [])
                        +[[*(self.statement_span(tail[j])or self.span(tail[j])),'']for j in sorted(omitted)]+edits+declaration_edits+([index_edit]if index_edit and drop_guard else []),
                        'Complete finite table routes agree with terminal equality predicates; pure zero branches/fallback and read-only selectors; native input snapshot and all nonzero branch values preserved'))
                continue
            if switch.get('kind') != 'SwitchStmt':
                continue
            sw = switch.get('inner', [])
            if len(sw) != 2 or ref(sw[0]) != destination or sw[1].get('kind') != 'CompoundStmt':
                continue
            if destination!=parameter:
                allowed={unwrap(a[0]).get('id'),unwrap(sw[0]).get('id')}
                if any(use.get('id')not in allowed for use in self.refs[destination]):continue
                declaration_edits.append([*self.span(unwrap(sw[0])),self.text(input_expr)])
            tail=nodes[nodes.index(switch)+1:]
            zero_tail=len(tail)==1 and tail[0].get('kind')=='ReturnStmt' and len(tail[0].get('inner',[]))==1 and constant(tail[0]['inner'][0])==0
            labels = [n for n in sw[1].get('inner', []) if n.get('kind') in ('CaseStmt', 'DefaultStmt')]
            if not labels or any(not self.editable(n) for n in (guard, assign, parents[-1])):
                continue
            def label_start(label):
                begin=label.get('range',{}).get('begin',{})
                if 'offset'not in begin or 'spellingLoc'in begin or 'expansionLoc'in begin:return None
                if begin.get('file') and Path(begin['file']).resolve()!=self.source.resolve():return None
                start=begin['offset'];scope=self.span(fn)
                token='case'if label['kind']=='CaseStmt'else 'default'
                return (start,start+len(token))if scope and scope[0]<=start<scope[1] and self.data[start:start+len(token)]==token.encode()else None
            spans = [label_start(n) for n in labels]
            if not all(spans):
                continue
            sentinels = set(v for i, v in enumerate(values) if i+offset != v)
            if len(sentinels) > 1:
                continue
            sentinel = next(iter(sentinels),None); remove = []; valid = True; seen = set(); default = False
            default_edits = []
            def exits_switch(node):
                kind=node.get('kind');children=node.get('inner',[])
                if kind in ('ReturnStmt','BreakStmt'):return True
                if kind in ('CaseStmt','LabelStmt','CompoundStmt'):
                    return bool(children) and exits_switch(children[-1])
                return kind=='IfStmt' and len(children)==3 and all(exits_switch(n)for n in children[1:])
            for i, label in enumerate(labels):
                end = spans[i + 1][0] if i + 1 < len(spans) else self.span(sw[1])[1] - 1
                text = self.data[spans[i][0]:end].decode('utf-8')
                tokens = [t.group() for t in TOKEN.finditer(text)]
                if label['kind'] == 'DefaultStmt':
                    default = tokens == ['default', ':', 'return', '0', ';']
                    body=label.get('inner',[])
                    siblings=sw[1]['inner'];position=siblings.index(label)
                    if (not default and i==len(labels)-1 and position==len(siblings)-1 and position>0
                            and exits_switch(siblings[position-1]) and len(body)==1
                            and body[0].get('kind')=='CallExpr' and self.editable(label)
                            and not any(n.get('kind') in ('StmtExpr','LabelStmt','IndirectGotoStmt')for n,_ in walk(body[0]))
                            and [t.group()for t in TOKEN.finditer(self.data[self.span(label)[1]:end].decode('utf-8'))]==[';']):
                        default=True
                        default_edits.append([spans[i][0],end,'default: return 0;\n'])
                    valid &= default
                else:
                    value = constant(label.get('inner', [{}])[0])
                    if value == sentinel or value is not None and value not in values:
                        literal=(len(tokens)>=3 and tokens[0]=='case'and tokens[2]==':'and re.fullmatch(r'(?:0[xX][0-9a-fA-F]+|(?:0|[1-9][0-9]*))[uUlL]*',tokens[1]))
                        if not literal or tokens[3:]!=['return','0',';'] and not (zero_tail and tokens[3:]==['break',';']):
                            valid = False; break
                        remove.append([spans[i][0], end, ''])
                    elif value is None or not offset <= value < offset+size or values[value-offset] != value:
                        valid = False; break
                    else:
                        seen.add(value)
            if valid and default and all(v == sentinel or i+offset in seen for i, v in enumerate(values)):
                groups.append(self.group('identity_dispatch', fn,
                    [[*self.span(parents[-1]), ''], *([]if prefix else [[*self.statement_span(guard), '']]), [*self.statement_span(assign), ''], *remove, *default_edits, *declaration_edits, *([index_edit]if index_edit and not prefix else [])],
                    'Unsigned mode; literal private table; identity on every handled case; all other modes return zero; a replaced call-only default has no table preimage or preceding fallthrough'))
        return groups

    def analyze(self):
        groups = []; manual_review = []; field_signs = []; relay_review = []
        enabled = self.config.get('cleanup_rules', list(RULES))
        if set(enabled) - set(RULES):
            raise ValueError('Unknown cleanup rule: ' + ','.join(sorted(set(enabled) - set(RULES))))
        selected = self.config.get('cleanup_functions', {}).get(str(self.source), None)
        initializers = {}
        if 'unsigned_literal_suffix' in enabled and selected is None:
            declarations = [node for node,parents in walk(self.tree) if node.get('kind') == 'VarDecl'
                            and node.get('init') and self.span(node) and parents
                            and parents[-1].get('kind') == 'TranslationUnitDecl']
            counts = Counter(n.get('name') for n in declarations)
            for declaration in declarations:
                a,b = self.span(declaration)
                if (counts[declaration.get('name')] != 1 or any(n is not declaration and a < self.span(n)[1]
                        and self.span(n)[0] < b for n in declarations)):continue
                initializers[declaration['name']] = [a,b]
                groups += self.initializer_literal_suffixes(declaration)
        names = Counter(fn['name'] for fn in self.functions)
        for fn in self.functions:
            if 'return_signedness' in enabled:
                from refactor_c_returns import return_sign_observations
                manual_review.extend(return_sign_observations(self, fn))
            if self.config.get('field_signs'):
                field_signs.extend(self.field_sign_observations(fn))
            controls = [n['inner'][0] for n, _ in walk(fn) if n.get('kind') in ('IfStmt', 'SwitchStmt') and n.get('inner')]
            observed = {ref(v) for control in controls for v, _ in walk(control) if ref(v)}
            ranges = [self.span(control) for control in controls]
            for expression, parents in walk(fn):
                if expression.get('kind') != 'ArraySubscriptExpr':
                    continue
                table = self.nodes.get(ref(expression['inner'][0]), {})
                if table.get('kind') != 'VarDecl':
                    continue
                if '[' not in canonical(table):
                    continue
                if table.get('storageClass') != 'static' and any(p.get('kind') == 'FunctionDecl' for p in self.parents.get(table.get('id'), ())):
                    initial = next((n for n in table.get('inner', []) if n.get('kind') == 'InitListExpr'), {})
                    values = [constant(n) for n in initial.get('inner', [])]
                    if not values or None in values:
                        continue
                start = self.span(expression)
                direct = start and any(span and span[0] <= start[0] and start[1] <= span[1] for span in ranges)
                selectors = set()
                for parent in reversed(parents):
                    pair = assignment(parent)
                    if len(pair) == 2:
                        selectors.add(ref(pair[0])); break
                    if parent.get('kind') == 'VarDecl':
                        selectors.add(parent.get('id')); break
                    if parent.get('kind') in ('CompoundStmt', 'IfStmt', 'SwitchStmt'):
                        break
                if direct or selectors & observed:
                    manual_review.append({'function': fn['name'], 'table': table.get('name'),
                        'line': self.data[:start[0]].count(b'\n') + 1 if start else None,
                        'reason': 'table-derived value controls branches; automatic proof incomplete or rule disabled',
                        'action': 'model must review complete function, table mapping and all value observers'})
            if names[fn['name']] != 1:
                self.blocked['ambiguous_or_overloaded_function'] += 1
                continue
            if selected is not None and fn['name'] not in selected:
                continue
            if 'local_value_forwarding' in enabled:
                local_definitions = defaultdict(list)
                for node,_ in walk(fn):
                    pair = assignment(node)
                    if len(pair) == 2 and ref(pair[0]):local_definitions[ref(pair[0])].append(node)
                for decl, _ in walk(fn):
                    identifier = decl.get('id')
                    if (decl.get('kind') != 'VarDecl' or decl.get('storageClass')
                            or not integer(decl.get('type')) or not self.span(decl) or self.escapes(identifier)):continue
                    uses = self.refs[identifier]
                    if not 1 <= len(uses) <= 8:continue
                    definitions = list(local_definitions[identifier])
                    if decl.get('init'):definitions.append(decl)
                    if not definitions:continue
                    lhs = {unwrap(assignment(n)[0]).get('id') for n in definitions if len(assignment(n)) == 2}
                    reads = [u for u in uses if u['id'] not in lhs]
                    if not reads or len(reads) > 4:continue
                    relay_review.append({'function': fn['name'], 'variable': decl.get('name'),
                        '_identifier': identifier,
                        'line': self.data[:self.span(decl)[0]].count(b'\n')+1,
                        'definitions': len(definitions), 'reads': len(reads),
                        'producer_kinds': sorted({unwrap(assignment(n)[1] if len(assignment(n)) == 2 else n['inner'][-1]).get('kind', 'unknown') for n in definitions}),
                        'producers': [(self.text(n) or '<macro/nonphysical producer>')[:180] for n in definitions],
                        'action': 'Review remaining value versions/effects; candidate only, not a proven redundant variable'})
            if any(n.get('kind') in ('GCCAsmStmt', 'MSAsmStmt') for n, _ in walk(fn)):
                self.blocked['opaque_inline_assembly'] += 1
                continue
            contract = self.config.get('allocation_contracts', {}).get(fn['name'])
            if contract and (Path(self.config['project_root']) / contract['source']).resolve() == self.source.resolve():
                self.blocked['contract_producer_protected'] += 1
                continue
            protected = self.config.get('call_effect_contracts', {}).values()
            if any(fn['name'] == item.get('symbol') and self.source.resolve() == Path(item['resolved_source'])
                   for contract in protected for item in contract.get('checked_bodies', [])):
                self.blocked['contract_producer_protected'] += 1
                continue
            if 'discard_void_call' in enabled:
                groups += self.discard_calls(fn)
            for node, _ in walk(fn):
                if node.get('kind') == 'CompoundStmt':
                    nodes = node.get('inner', [])
                    for rule, method in RULES.items():
                        if rule != 'discard_void_call' and rule in enabled:
                            groups += getattr(self, method)(fn, nodes)
        for item in relay_review:
            identifier = item.pop('_identifier')
            item['reasons'] = sorted(self.relay_deferrals.get((item['function'], identifier), ()))
        terminal_groups = {}
        combined = []
        for group in groups:
            key = (group['rule'], group['function'])
            if group['rule'] != 'repeated_terminal_guard':
                combined.append(group)
            elif key not in terminal_groups:
                terminal_groups[key] = dict(group, edits=list(group['edits']))
                combined.append(terminal_groups[key])
            else:
                terminal_groups[key]['edits'].extend(group['edits'])
                terminal_groups[key]['terminal_guard_proof'] |= group['terminal_guard_proof']
        groups = combined
        from refactor_c_review import literal_observations
        return {'groups': groups, 'blocked': dict(self.blocked), 'manual_review': manual_review, 'field_signs': field_signs,
                'literal_review': literal_observations(self,groups) if 'unsigned_literal_suffix' in enabled else None,
                'initializers': initializers,
                'relay_review': relay_review,
                'functions': {fn['name']: list(self.span(fn)) for fn in self.functions}}


def cleanup_scope_map(result):
    return dict(result['functions'], **{'@initializer:'+name:span for name,span in result.get('initializers',{}).items()})


def cleanup_composite_scope(profiles, name, groups):
    scopes = {tuple(cleanup_scope_map(profile)[name]) for profile in profiles.values() if name in cleanup_scope_map(profile)}
    if len(scopes) == 1:
        return next(iter(scopes))
    common = max(a for a, _ in scopes), min(b for _, b in scopes)
    # Conditional declaration attributes may change the start, never the closing brace
    if (len({b for _, b in scopes}) != 1 or common[0] >= common[1]
            or any(not common[0] <= a <= b <= common[1] for group in groups for a, b, _ in group['edits'])):
        raise ValueError('Conflicting composite function scopes: ' + name)
    return min(a for a, _ in scopes), common[1]


def cast_consensus_units(group):
    if group['rule'] not in ('numeric_casts', 'promotion_cast', 'unsigned_promotion_cast', 'contextual_integer_casts'):
        return None
    units = group.get('consensus_units')
    if not isinstance(units, list) or not units:
        return None
    edits, previous_end = [], group['dependency_scope'][0]
    for unit in units:
        if not isinstance(unit, dict):return None
        span, changes = unit.get('observer_scope'), unit.get('edits')
        if (not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span)
                or not previous_end <= span[0] < span[1] <= group['dependency_scope'][1]
                or not isinstance(changes, list) or not changes):return None
        previous_end = span[1]
        for edit in changes:
            if (not isinstance(edit, list) or len(edit) != 3 or type(edit[0]) is not int
                    or type(edit[1]) is not int or not isinstance(edit[2], str)
                    or not span[0] <= edit[0] < edit[1] <= span[1]):return None
            edits.append(tuple(edit))
    if sorted(edits) != sorted(map(tuple, group['edits'])) or len(set(edits)) != len(edits):
        return None
    return units


def consensus(profiles, diagnostics=None, data=None):
    proposals = defaultdict(dict)
    for name, result in profiles.items():
        for group in result['groups']:
            units = cast_consensus_units(group)
            for unit in units or [None]:
                candidate = (dict(group, edits=unit['edits'], observer_scope=unit['observer_scope'])
                             if unit else group)
                proposals[json.dumps([group['rule'], group['function'], candidate['edits'],
                                      unit['observer_scope'] if unit else None], sort_keys=True)][name] = candidate
    result, occupied = [], []
    agreed, combined = [], {}
    for rows in proposals.values():
        group = next(iter(rows.values()))
        needed = {name for name, profile in profiles.items() if group['function'] in cleanup_scope_map(profile)}
        if set(rows) != needed:
            if diagnostics is not None:diagnostics['profile_disagreement'] += 1
            continue
        if 'observer_scope' not in group:
            agreed.append(rows)
            continue
        key = group['rule'], group['function']
        if key not in combined:
            combined[key] = {name: dict(row, edits=[], consensus_units=[]) for name, row in rows.items()}
            agreed.append(combined[key])
        for name, row in rows.items():
            combined[key][name]['edits'].extend(row['edits'])
            combined[key][name]['consensus_units'].append({'observer_scope': row['observer_scope'], 'edits': row['edits']})
    for rows in combined.values():
        for row in rows.values():
            row.pop('observer_scope', None)
            row['edits'].sort(key=lambda edit: (edit[0], edit[1], edit[2]))
            row['consensus_units'].sort(key=lambda unit: unit['observer_scope'])
    ordered=agreed
    if data is not None:ordered.sort(key=lambda rows:next(iter(rows.values())).get('neutral_syntax')is True)
    for rows in ordered:
        group = next(iter(rows.values()))
        needed = {name for name, profile in profiles.items() if group['function'] in cleanup_scope_map(profile)}
        if set(rows) != needed:
            if diagnostics is not None:
                diagnostics['profile_disagreement'] += 1
            continue
        if group['rule'] == 'repeated_terminal_guard':
            proved = sorted(name for name, row in rows.items() if row.get('terminal_guard_proof'))
            if not proved:
                if diagnostics is not None:
                    diagnostics['missing_terminal_guard_profile'] += 1
                continue
            group = dict(group, terminal_guard_proof=True, terminal_guard_profiles=proved)
        if group['rule'] == 'local_signedness':
            facts = [row.get('signedness_batch') for row in rows.values()]
            if all(isinstance(item, dict) and item.get('writes')
                   and all(isinstance(item.get(key), list)
                           and all(type(site) is int for site in item[key])
                           for key in ('writes', 'dependencies')) for item in facts):
                writes = set(facts[0]['writes'])
                if all(set(item['writes']) == writes for item in facts):
                    group = dict(group, signedness_batch={'writes': sorted(writes),
                        'dependencies': sorted({site for item in facts for site in item['dependencies']})})
                else:
                    group = dict(group)
                    group.pop('signedness_batch', None)
            else:
                group = dict(group)
                group.pop('signedness_batch', None)
        a, b = group['dependency_scope']
        if any(a < d and c < b for c, d in occupied):
            if group['rule'] == 'local_signedness' and group.get('signedness_batch'):
                prior = [selected for selected in result if selected['function'] == group['function']]
                if (len(prior) == 1 and prior[0]['rule'] == 'local_signedness'
                        and prior[0]['dependency_scope'] == group['dependency_scope']
                        and prior[0].get('signedness_batch')):
                    selected = prior[0]
                    old, new = selected['signedness_batch'], group['signedness_batch']
                    edits = sorted(selected['edits'] + group['edits'], key=lambda edit: (edit[0], edit[1], edit[2]))
                    if (not set(old['writes']) & (set(new['writes']) | set(new['dependencies']))
                            and not set(new['writes']) & set(old['dependencies'])
                            and not any(left[1] > right[0] for left, right in zip(edits, edits[1:]))):
                        selected['edits'] = edits
                        selected['signedness_batch'] = {
                            'writes': sorted(set(old['writes']) | set(new['writes'])),
                            'dependencies': sorted(set(old['dependencies']) | set(new['dependencies']))}
                        selected['batched_groups'] = selected.get('batched_groups', 1) + 1
                        selected['proof'] += '; independent declaration group joined after full profile agreement'
                        continue
            if data is not None and group.get('neutral_syntax')is True and group['rule']=='precedence_parentheses':
                existing=[edit for selected in result if selected['function']==group['function']for edit in selected['edits']]
                filtered=[edit for edit in group['edits']if not any(edit[0]<d and c<edit[1]for c,d,_ in existing)]
                combined=sorted(existing+filtered,key=lambda edit:(edit[0],edit[1]))
                if filtered and not any(x[1]>y[0]for x,y in zip(combined,combined[1:])):
                    from refactor_source import tokens
                    expected=[];cursor=a;parts=[]
                    for start,end,replacement in combined:
                        old=data[cursor:start].decode('utf-8');expected+=tokens(old)[0]+tokens(replacement)[0]
                        parts.extend((old,replacement));cursor=end
                    tail=data[cursor:b].decode('utf-8');parts.append(tail);expected+=tokens(tail)[0]
                    if tokens(''.join(parts))[0]==expected:
                        result.append(dict(group,edits=filtered,profiles=sorted(needed),combined_neutral_syntax=True))
                        continue
                    if diagnostics is not None:diagnostics['neutral_syntax_token_conflict']+=1
            if diagnostics is not None:
                diagnostics['same_function_dependency_deferred'] += 1
            continue
        edits = sorted(group['edits'],key=lambda edit:(edit[0],edit[1],edit[2]))
        if any(x[1] > y[0] for x, y in zip(edits, edits[1:])):
            continue
        result.append(dict(group, profiles=sorted(needed))); occupied.append((a, b))
    return result


def validate_contracts(project, config):
    from source_index import source_functions
    for name, contract in config.get('call_effect_contracts', {}).items():
        readers = contract.get('read_only_arguments', [])
        if (not isinstance(readers, list) or any(type(i) is not int or i < 0 for i in readers)
                or len(set(readers)) != len(readers)
                or readers and contract.get('effect') != 'pure'):
            raise ValueError('Read-only pointer arguments require a pure call and unique nonnegative indices: ' + name)
        if (contract.get('effect') not in ('pure', 'isolated', 'pointer_alias') or not contract.get('signature')
                or not contract.get('bodies') or not contract.get('evidence')
                or name not in {item.get('symbol') for item in contract['bodies']}):
            raise ValueError('Scalar call requires reviewed effects, signature and pinned closure: ' + name)
        if contract['effect']=='pointer_alias' and (not contract.get('result_arguments')
                or any(type(i) is not int or i<0 for i in contract['result_arguments'])):
            raise ValueError('Pointer result needs reviewed argument roots: '+name)
        if 'effect_conditions' in contract:
            signature = re.fullmatch(r'[^()]+\(([^()]*)\)', contract['signature'])
            parameters = signature[1].split(',') if signature and signature[1].strip() not in ('', 'void') else []
            if (contract['effect'] == 'pointer_alias' or not signature or any(p.strip() == '...' for p in parameters)
                    or not valid_effect_conditions(contract['effect_conditions'], len(parameters))):
                raise ValueError('Invalid scalar call effect conditions: ' + name)
        checked = []
        for item in contract['bodies']:
            relative = item['source']
            root = Path(__file__).resolve().parents[1] if relative.startswith('@xport/') else project
            relative = relative.removeprefix('@xport/')
            path = (root / relative).resolve()
            if not path.is_relative_to(root / 'src'):raise ValueError('Call body outside source: ' + name)
            rows = [f for f in source_functions(path.read_text(encoding='utf-8-sig'), relative)
                    if f['name'] == item['symbol']]
            if len(rows) != 1 or rows[0]['sha256'] != item['body_sha256']:
                raise ValueError('Call effect body changed: ' + item['symbol'])
            checked.append(dict(item, resolved_source=str(path)))
        for item in contract['evidence']:
            path = (project / item['path']).resolve()
            if not path.is_relative_to(project) or digest(path.read_bytes()) != item['sha256']:
                raise ValueError('Call effect evidence changed: ' + name)
        for storage in contract.get('private_storage', []):
            path = (project / storage['source']).resolve()
            if not path.is_relative_to(project / 'src'):raise ValueError('Private state outside project source')
            text = path.read_text(encoding='utf-8-sig'); declaration = storage['declaration']
            if not declaration.startswith('static ') or text.count(declaration) != 1:
                raise ValueError('Private call state declaration changed: ' + name)
            start = text.index(declaration); spans = [(start, start + len(declaration))]
            functions = source_functions(text, storage['source'])
            symbols = {item['symbol'] for item in checked if Path(item['resolved_source']) == path}
            spans.extend((f['start'], f['end']) for f in functions if f['name'] in symbols)
            from refactor_source import TOKEN
            for token in TOKEN.finditer(text):
                if token.group() == storage['name'] and not any(a <= token.start() < b for a,b in spans):
                    raise ValueError('Private call state has unreviewed consumer: ' + name)
        for storage in contract.get('storage_declarations', []):
            relative=storage['source'];root=Path(__file__).resolve().parents[1] if relative.startswith('@xport/') else project
            path=(root/relative.removeprefix('@xport/')).resolve();declaration=storage['declaration']
            if not path.is_relative_to(root/'src') or not declaration.startswith('static '):
                raise ValueError('Call result storage declaration changed: '+name)
            text=path.read_text(encoding='utf-8-sig')
            from source_index import mask_c
            if (text.count(declaration)!=1
                    or mask_c(text)[text.index(declaration):text.index(declaration)+len(declaration)] != mask_c(declaration)):
                raise ValueError('Call result storage declaration changed: '+name)
        contract['checked_bodies'] = checked
    for name, contract in config.get('allocation_contracts', {}).items():
        path = (project / contract['source']).resolve()
        if not path.is_relative_to(project / 'src') or not contract.get('evidence') or not (contract.get('fresh_nonnull') or contract.get('fresh_or_null')):
            raise ValueError('Allocator needs a project-local reviewed fresh/nonnull contract: ' + name)
        text = path.read_text(encoding='utf-8-sig')
        rows = [f for f in source_functions(text, contract['source']) if f['name'] == name]
        if len(rows) != 1 or rows[0]['sha256'] != contract['body_sha256']:
            raise ValueError('Allocator contract body changed: ' + name)
        for item in contract['evidence']:
            evidence = (project / item['path']).resolve()
            if not evidence.is_relative_to(project) or digest(evidence.read_bytes()) != item['sha256']:
                raise ValueError('Allocator review evidence changed: ' + name)
    for item in config.get('cleanup_layout', {}).get('evidence', []):
        path = (project / item['path']).resolve()
        if not path.is_relative_to(project) or digest(path.read_bytes()) != item['sha256']:
            raise ValueError('Cleanup layout evidence changed: ' + item['path'])
    if config.get('cleanup_layout') and not config['cleanup_layout'].get('evidence'):
        raise ValueError('Cleanup layout requires pinned project evidence')


def main(argv=None):
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    if '--list-rules' in argv:
        print(json.dumps({'rules': RULES, 'file_rules': FILE_RULES, 'scope': 'Shared rule registry; project contracts remain in configuration'}))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--review-report', type=Path, help='Read compact relay triage from a saved report without a frontend pass')
    parser.add_argument('--review-kind', choices=('relays','literals'),default='relays',help='Select saved candidate inventory')
    parser.add_argument('--source', action='append')
    parser.add_argument('--rule', action='append', choices=tuple(RULES) + tuple(FILE_RULES))
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--field-signs', action='store_true', help='Report field signedness evidence;review before same-width header migration')
    parser.add_argument('--spacing-only', action='store_true')
    parser.add_argument('--record-arrays-only', action='store_true', help='Format explicit aggregate-array rows with shared clang-format; no AST rewrite or game build')
    parser.add_argument('--max-passes', type=int, default=16)
    parser.add_argument('--limit', type=int, default=10)
    args = parser.parse_args(argv)
    started = time.perf_counter()
    from xport_project import load_project
    project = args.project.resolve() if args.project else load_project()[0]
    if args.review_kind != 'relays' and not args.review_report:parser.error('--review-kind requires --review-report')
    if args.review_report:
        if args.config or args.report or args.apply or args.rule or args.source or args.field_signs or args.spacing_only or args.record_arrays_only:
            parser.error('--review-report is a separate read-only report command')
        from refactor_c_review import relay_summary,literal_summary
        summarize=literal_summary if args.review_kind=='literals' else relay_summary
        print(json.dumps(summarize(json.loads(args.review_report.read_text(encoding='utf-8-sig')), project, args.limit)))
        return
    if not args.config or not args.report:
        parser.error('--config and --report are required for an analysis/formatting pass')
    config = json.loads(args.config.read_text(encoding='utf-8-sig'))
    if args.field_signs:
        if args.apply:parser.error('--field-signs is an evidence pass;apply reviewed same-width changes through refactor --edits-stdin')
        config=dict(config,field_signs=True,cleanup_rules=[])
    if args.rule:
        config['cleanup_rules'] = list(dict.fromkeys(args.rule))
    if set(config.get('cleanup_rules', ())) & set(FILE_RULES):
        if len(config['cleanup_rules']) != 1 or args.spacing_only or args.record_arrays_only or args.field_signs:
            parser.error('Select one file/header rule without typed or formatting modes')
        if digest(Path(config['compiler']).read_bytes()) != config['compiler_sha256']:
            raise ValueError('Compiler identity changed')
        from refactor_c_includes import run_includes, run_include_spacing
        selected = args.source or config['sources']
        sources = [(project / s).resolve() for s in selected]
        if not args.source:
            sources += [p.resolve() for base in config.get('header_roots', []) for p in Path(base).rglob('*')
                        if p.suffix.lower() in ('.h', '.hpp') and p.is_relative_to(project / 'src')]
        sources = list(dict.fromkeys(sources))
        if not sources or any(not p.is_relative_to(project / 'src') or p.suffix not in ('.c', '.h', '.cpp', '.hpp', '.cc', '.cxx') for p in sources):
            raise ValueError('Include target must be project source/header')
        runner = run_include_spacing if config['cleanup_rules'] == ['include_block_spacing'] else run_includes
        report = runner(project, sources, config, apply=args.apply)
        report.update(config=str(args.config.resolve()), config_sha256=digest(args.config.read_bytes()),
                      compiler_sha256=config['compiler_sha256'], profiles=list(config.get('configurations', {})),
                      tool_sha256=digest(Path(__file__).with_name('refactor_c_includes.py').read_bytes()))
        args.report.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(args.report, (json.dumps(report, indent=2) + '\n').encode())
        print(json.dumps({k: report[k] for k in ('state', 'rule', 'frontend_parses', 'preprocessor_runs', 'elapsed_seconds')}
                         | dict(candidates=len(report['candidates']), deferred=len(report['deferred']),
                                frontend_errors=len(report['frontend_errors']), report=str(args.report))))
        if report['frontend_errors'] and args.apply:
            raise RuntimeError('Duplicate include proof failed; no edits applied')
        return
    if args.record_arrays_only:
        if args.spacing_only or args.rule or args.field_signs:
            parser.error('--record-arrays-only is a separate formatting pass')
        from refactor_c_spacing import record_array_requests
        sources = [(project / s).resolve() for s in args.source or config['sources']]
        if len(set(sources)) != len(sources) or any(not s.is_relative_to(project / 'src') or s.suffix not in ('.c','.h','.cpp','.hpp','.cc','.cxx') for s in sources):
            raise ValueError('Select unique project source/header paths')
        headers = tuple(p.read_bytes() for base in config.get('header_roots', [])
                        for p in sorted(Path(base).rglob('*')) if p.suffix in ('.h','.hpp') and p.is_file())
        requests, details = record_array_requests(project, sources, headers)
        result = apply_edits(project, requests, apply=args.apply) if requests else {'applied': args.apply, 'files': 0}
        report = {'state': 'APPLIED_RECORD_ARRAYS' if args.apply else 'DRY_RUN_RECORD_ARRAYS',
                  **details, 'result': result, 'proof': 'Only aggregate-array initializer regions changed; row values/tokens and call spellings preserved; real clang-format is idempotent'}
        args.report.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(args.report, (json.dumps(report, indent=2) + '\n').encode())
        print(json.dumps({'state': report['state'], 'tables': len(details['tables']), 'files': len(requests),
                          'deferred': details['deferred'][:args.limit], 'report': str(args.report)}))
        return
    if args.spacing_only:
        from refactor_c_spacing import spacing_requests
        sources=[(project/s).resolve() for s in args.source or config['sources']]
        if any(not s.is_relative_to(project/'src') or s.suffix not in ('.c','.cpp','.cc','.cxx') for s in sources):
            raise ValueError('Spacing target must be project source')
        requests,counts=spacing_requests(project,sources,config.get('spacing_functions'))
        result=apply_edits(project,requests,apply=args.apply) if requests else {'applied':args.apply,'files':0}
        report={'state':'APPLIED_SPACING' if args.apply else 'DRY_RUN_SPACING',**counts,'result':result,
                'proof':'Identical complete C token/directive sequences; comments/literals and direct line observers protected'}
        args.report.parent.mkdir(parents=True,exist_ok=True)
        write_atomic(args.report,(json.dumps(report,indent=2)+'\n').encode())
        print(json.dumps({k:v for k,v in report.items() if k!='result'}))
        return
    if not 1 <= args.max_passes <= 100 or args.limit < 0:
        parser.error('Invalid pass/limit bound')
    compiler = Path(config['compiler'])
    if digest(compiler.read_bytes()) != config['compiler_sha256']:
        raise ValueError('Compiler identity changed')
    config = dict(config, project_root=str(project), enabled_rules=None, clang_tidy=None)
    sources = [(project / s).resolve() for s in args.source or config['sources']]
    if not sources or len(set(sources)) != len(sources) or any(not s.is_relative_to(project / 'src') or s.suffix not in ('.c', '.cpp', '.cc', '.cxx') for s in sources):
        raise ValueError('Select unique project src C/C++ translation units')
    if not config.get('configurations'):
        raise ValueError('Explicit frontend profiles required')
    def check_inputs():
        validate_contracts(project, config)
        for name, expected in config.get('header_inputs', {}).items():
            if digest(Path(name).read_bytes()) != expected:
                raise ValueError('Header changed: ' + name)
    check_inputs()
    observe_headers = HeaderObserver(config)
    header_snapshot = observe_headers(force=True)
    def header_drift():
        current = observe_headers(force=True)
        return [p for p in set(current) | set(header_snapshot) if current.get(p) != header_snapshot.get(p)]
    report = {'state': 'ANALYZING', 'apply': args.apply, 'passes': [], 'frontend_parses': 0, 'frontend_cache_hits': 0,
              'analysis_runs': 0, 'analysis_cache_hits': 0,
              'enabled_rules': config.get('cleanup_rules', list(RULES)),
              'tool_sha256': digest(Path(__file__).read_bytes()), 'config_sha256': digest(args.config.read_bytes()),
              'config': str(args.config.resolve()), 'compiler_sha256': config['compiler_sha256'],
              'frontend_sha256': digest(Path(__file__).with_name('refactor_c_integer.py').read_bytes()),
              'patterns_sha256': digest(Path(__file__).with_name('refactor_c_patterns.py').read_bytes()),
              'flow_sha256': digest(Path(__file__).with_name('refactor_c_flow.py').read_bytes()),
              'magnitude_sha256': digest(Path(__file__).with_name('refactor_c_magnitude.py').read_bytes()),
              'spacing_sha256': digest(Path(__file__).with_name('refactor_c_spacing.py').read_bytes()),
              'review_sha256': digest(Path(__file__).with_name('refactor_c_review.py').read_bytes()),
              'returns_sha256': digest(Path(__file__).with_name('refactor_c_returns.py').read_bytes()),
              'frontend_header_inputs': header_snapshot, 'header_drift': [],
              'frontend_header_retries': 0, 'frontend_errors': [],
              'limitations': 'Local typed C rules and pinned owner contracts only; no original-equivalence promotion, builds, runtime, staging or semantic binding refresh. Unproved alias/callback/signed domains remain unchanged.'}
    baseline = {s: s.read_bytes() for s in sources}; owned = {}; cache = {}
    try:
        for iteration in range(args.max_passes):
            check_inputs()
            for source in sources:
                if digest(source.read_bytes()) != owned.get(source, digest(baseline[source])):
                    raise ValueError('Concurrent source edit preserved: ' + str(source))
            jobs = [(s, name, [str(compiler), *config.get('arguments', []), *flags]) for s in sources for name, flags in config['configurations'].items()]
            missing = [(s, name, cmd) for s, name, cmd in jobs if (s, name, digest(s.read_bytes())) not in cache]
            def run(job):
                s, name, cmd = job
                before = digest(s.read_bytes())
                stats = dict(frontend_parses=0, frontend_cache_hits=0, analysis_runs=0, analysis_cache_hits=0)
                for retry in range(3):
                    headers = observe_headers()
                    try:
                        def compute():
                            tree, hit = cached_frontend(project, s, name, cmd, config, headers,
                                                        lambda: observe_headers(force=True))
                            stats['frontend_parses'] += not hit
                            stats['frontend_cache_hits'] += hit
                            job_config = config
                            layout = config.get('cleanup_layout', {})
                            enabled = config.get('cleanup_rules', list(RULES))
                            if (layout.get('vectors') and 'vector_named_components' in enabled or 'bounded_magnitude' in enabled or 'word_magnitude' in enabled
                                    or 'local_abbreviation' in enabled or 'signed_half' in enabled or 'narrow_sign_extension' in enabled or 'repeated_terminal_guard' in enabled or 'abort_to_xassert' in enabled or 'local_value_forwarding' in enabled or 'unsigned_literal_suffix' in enabled):
                                facts, _ = cached_macro_names(project, s, name, cmd, config, headers,
                                                              lambda: observe_headers(force=True), guard_facts=True)
                                job_config = dict(config, cleanup_macro_names=facts['macros'], cleanup_guard_macros=facts)
                            output = parse_source(s, cmd, job_config, analyzer_class=CleanupAnalyzer, tree=tree)
                            stats['analysis_runs'] += 1
                            if job_config is not config:
                                generated = {c for v in layout.get('vectors', {}).values() for c in v['components']}
                                generated.update(v['member'] for views in layout.get('array_views', {}).values() for v in views.values())
                                output['component_macro_collisions'] = sorted(generated & set(facts['macros']))
                            if observe_headers(force=True) != headers:
                                raise HeaderDrift('Headers changed during cleanup analysis')
                            if digest(s.read_bytes()) != before:
                                raise ValueError('Source changed during cleanup analysis: ' + str(s))
                            return output
                        output, hit = cached_analysis(project, s, name, cmd, config, headers, compute)
                        stats['analysis_cache_hits'] += hit
                        if observe_headers() != headers:
                            raise HeaderDrift('Headers changed during frontend lookup')
                        break
                    except HeaderDrift:
                        if retry == 2:
                            raise
                if digest(s.read_bytes()) != before:
                    raise ValueError('Source changed during frontend: ' + str(s))
                return (s, name, before), output, stats, retry
            def inspect(job):
                try:
                    return run(job)
                except RuntimeError as error:
                    if args.apply:
                        raise
                    s, name, _ = job
                    return (s, name, digest(s.read_bytes())), {'frontend_error': str(error)[-4000:]}, {}, 0
            with ThreadPoolExecutor(max_workers=min(4, config.get('workers', 2))) as pool:
                for completed, (key, output, stats, retry) in enumerate(pool.map(inspect, missing), 1):
                    cache[key] = output
                    if 'frontend_error' in output:
                        report['frontend_errors'].append({'source': key[0].relative_to(project).as_posix(),
                                                          'profile': key[1], 'error': output['frontend_error']})
                    for counter, value in stats.items():
                        report[counter] += value
                    report['frontend_header_retries'] += retry
                    if completed % 48 == 0:
                        print(json.dumps({'phase': 'frontend', 'completed': completed, 'total': len(missing),
                                          'cache_hits': report['frontend_cache_hits'],
                                          'analysis_cache_hits': report['analysis_cache_hits']}), file=sys.stderr, flush=True)
            report['analysis_cache_hits'] += len(jobs) - len(missing)
            check_inputs(); proposals = []; requests = []; details = []
            drift = header_drift()
            report['header_drift'] = drift
            if drift and args.apply:
                raise ValueError('Frontend headers changed before writing; no stale edits applied: ' + ', '.join(drift[:4]))
            for source in sources:
                raw = source.read_bytes(); profiles = {name: cache[source, name, digest(raw)] for name in config['configurations']}
                failed = [name for name, result in profiles.items() if 'frontend_error' in result]
                if failed:
                    details.append({'source': source.relative_to(project).as_posix(), 'source_sha256': digest(raw),
                                    'groups': [], 'deferred': {'incomplete_frontend_profiles': failed}})
                    continue
                deferred = Counter(); groups = consensus(profiles, deferred, data=raw); proposals += groups
                from refactor_c_spacing import expand_deleted_lines
                groups=[expand_deleted_lines(raw,g) for g in groups]
                candidates = {json.dumps([g['rule'], g['edits']], sort_keys=True): g['rule']
                              for r in profiles.values() for g in r['groups']}
                details.append({'source': source.relative_to(project).as_posix(), 'source_sha256': digest(raw), 'groups': groups,
                                'literal_review': [dict(item,profile=name) for name,profile in profiles.items() for item in profile['literal_review']]
                                    if all(isinstance(profile.get('literal_review'),list) for profile in profiles.values()) else None,
                                'field_signs': list({json.dumps(item, sort_keys=True): item for profile in profiles.values() for item in profile.get('field_signs', [])}.values()),
                                'relay_review': list({json.dumps(item, sort_keys=True): item for profile in profiles.values() for item in profile.get('relay_review', [])}.values()),
                                'manual_review': list({json.dumps(item, sort_keys=True): item for profile in profiles.values() for item in profile.get('manual_review', [])}.values()),
                                'functions_analyzed': len(next(iter(profiles.values()))['functions']),
                                'candidate_rules': dict(Counter(candidates.values())), 'deferred': dict(deferred),
                                'component_macro_collisions': {name: r.get('component_macro_collisions', []) for name, r in profiles.items()},
                                'blocked': {name: r['blocked'] for name, r in profiles.items()}})
                if groups:
                    after = render_edits(raw, groups); scopes = []
                    by_function={}
                    parts_by_function = defaultdict(list)
                    for part in groups:
                        parts_by_function[part['function']].append(part)
                    for part in groups:
                        name=part['function']
                        scope=cleanup_composite_scope(profiles, name, parts_by_function[name])
                        if not scope[0]<=part['dependency_scope'][0]<=part['dependency_scope'][1]<=scope[1]:
                            raise ValueError('Dependency scope outside function: '+name)
                        entry=by_function.setdefault(name,dict(part,dependency_scope=list(scope),edits=[]))
                        entry['edits'].extend(part['edits'])
                    for group in by_function.values():
                        a, b = group['dependency_scope']
                        local = dict(group, edits=[[x-a, y-a, t] for x, y, t in group['edits']])
                        scopes.append({**({'symbol': group['function']} if group.get('scope_kind') != 'initializer' else {}), 'replacements': [{'old': raw[a:b].decode('utf-8').replace('\r\n', '\n'),
                            'new': render_edits(raw[a:b], [local]).decode('utf-8').replace('\r\n', '\n'), 'count': 1}]})
                    requests.append({'source': source.relative_to(project).as_posix(), 'sha256': digest(raw), 'scopes': scopes})
            report['passes'].append({'pass': iteration + 1, 'sources': details, 'rules': dict(Counter(g['rule'] for g in proposals))})
            if not proposals or not args.apply:
                report['state'] = 'FIXED_POINT' if not proposals else 'DRY_RUN'
                if report['frontend_errors']:
                    report['state'] = 'PARTIAL_DRY_RUN'
                if drift:
                    report['state'] += '_HEADER_DRIFT_RECHECK_BEFORE_APPLY'
                break
            if iteration + 1 == args.max_passes:
                report['state'] = 'PASS_LIMIT_REQUIRES_CONTINUATION'
                break
            result = apply_edits(project, requests, apply=True)
            report['passes'][-1]['applied'] = result
            for r in result['results']:
                owned[project / r['source']] = r['source_sha256']
            report['state'] = 'RECHECK_PENDING'
            report['elapsed_seconds'] = round(time.perf_counter() - started, 3)
            args.report.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(args.report, (json.dumps(report, indent=2) + '\n').encode())
        else:
            report['state'] = 'PASS_LIMIT_REQUIRES_CONTINUATION'
    except Exception as error:
        report['state'] = 'ERROR'
        report['error'] = str(error)[-2000:]
        report['rolled_back'], report['concurrent_edits_preserved'] = [], []
        for path, expected in owned.items():
            if path.is_file() and digest(path.read_bytes()) == expected:
                write_atomic(path, baseline[path])
                report['rolled_back'].append(str(path.relative_to(project)))
            else:
                report['concurrent_edits_preserved'].append(str(path.relative_to(project)))
        raise
    finally:
        report['header_observations'] = dict(observe_headers.stats)
        report['elapsed_seconds'] = round(time.perf_counter() - started, 3)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(args.report, (json.dumps(report, indent=2) + '\n').encode())
    totals = Counter()
    functions = set(); initializers = set()
    for stage in report['passes']:
        totals.update(stage['rules'])
        functions.update((s['source'], g['function']) for s in stage['sources'] for g in s['groups'] if g.get('scope_kind') != 'initializer')
        initializers.update((s['source'],g['function'],g['initializer']) for s in stage['sources'] for g in s['groups'] if g.get('initializer'))
    report['manual_review'] = [dict(item, source=s['source']) for s in report['passes'][-1]['sources'] for item in s.get('manual_review', [])]
    report['field_signs'] = [dict(item, source=s['source']) for s in report['passes'][-1]['sources'] for item in s.get('field_signs', [])]
    report['relay_review'] = [dict(item, source=s['source']) for s in report['passes'][-1]['sources'] for item in s.get('relay_review', [])]
    from refactor_c_review import relay_summary,literal_summary
    report['relay_summary'] = relay_summary(report, project, args.limit)
    report['literal_summary'] = literal_summary(report, project, args.limit)
    write_atomic(args.report, (json.dumps(report, indent=2) + '\n').encode())
    print(json.dumps({'state': report['state'], 'rules': dict(totals), 'functions': len(functions), 'initializers':len(initializers),
                      'frontend_parses': report['frontend_parses'], 'frontend_cache_hits': report['frontend_cache_hits'],
                      'analysis_runs': report['analysis_runs'], 'analysis_cache_hits': report['analysis_cache_hits'],
                      'frontend_error_count': len(report['frontend_errors']),
                      'header_drift': report['header_drift'],
                      'elapsed_seconds': report['elapsed_seconds'],
                      'manual_review_count': len(report['manual_review']),
                      'field_sign_observations': len(report['field_signs']),
                      'relay_review_count': len(report['relay_review']),
                      'relay_summary': report['relay_summary'],
                      'literal_summary': report['literal_summary'],
                      'manual_review': report['manual_review'][:args.limit],
                      'examples': sorted(functions)[:args.limit], 'initializer_examples':sorted(initializers)[:args.limit],
                      'report': str(args.report)}, ensure_ascii=False))


# fingerprint loaded dependencies once; later processes observe updated rule versions
ANALYSIS_IMPLEMENTATION = {name: digest(Path(__file__).with_name(name).read_bytes()) for name in (
    'refactor_c_cleanup.py', 'refactor_c_integer.py', 'refactor_c_patterns.py',
    'refactor_c_flow.py', 'refactor_c_magnitude.py', 'refactor_c_spacing.py', 'refactor_c_review.py', 'refactor_c_returns.py', 'refactor_source.py', 'source_index.py')}


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError, KeyError, OSError) as error:
        raise SystemExit(json.dumps({'state': 'ERROR', 'error': str(error)[-2000:]})) from None
