"""Apply local integer rewrites justified by C conversions and typed AST dataflow.

Consumes explicit Clang frontend configurations, never invokes a game build, and
leaves declarations with escaping addresses or observable signed uses unchanged.
"""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import difflib
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from refactor_source import TOKEN


@dataclass(frozen=True)
class Integer:
    bits: int
    signed: bool

    @property
    def bounds(self):
        return (-(1 << (self.bits - 1)), (1 << (self.bits - 1)) - 1) if self.signed else (0, (1 << self.bits) - 1)


I32 = Integer(32, True)
U32 = Integer(32, False)
TYPES = {
    'signed char': Integer(8, True), 'unsigned char': Integer(8, False),
    'short': Integer(16, True), 'short int': Integer(16, True),
    'unsigned short': Integer(16, False), 'unsigned short int': Integer(16, False),
    'int': I32, 'signed int': I32, 'unsigned int': U32,
    'long long': Integer(64, True), 'long long int': Integer(64, True),
    'unsigned long long': Integer(64, False), 'unsigned long long int': Integer(64, False),
}
HOST_TYPES = re.compile(r'\b(?:size_t|ptrdiff_t|u?intptr(?:_t)?|__size_t)\b')
TRANSPARENT = {'ParenExpr', 'ImplicitCastExpr', 'ConstantExpr'}
RING = {'+', '-', '*', '&', '|', '^'}
COMPARE = {'==', '!=', '<', '<=', '>', '>='}
C_INTEGER_NAMES = {(8, True): 'signed char', (8, False): 'unsigned char',
                   (16, True): 'short', (16, False): 'unsigned short',
                   (32, True): 'int', (32, False): 'unsigned int',
                   (64, True): 'long long', (64, False): 'unsigned long long'}
LOW_WORD_MULTIPLY_DEFINITION = '#define mul_lo(left, right) ((sint32)((uint32)(left) * (uint32)(right)))'
SIGNED_POW2_DIVISION_BODY = '''sint32 mips_div_pow2_trunc(sint32 val, uint32 shift)
{
    if (val < 0)
        val += ((1u << shift) - 1u);
    return val >> shift;
}'''


def printf_conversions(text):
    """Parse simple sequential formats without guessing dynamic argument positions"""
    if any(c in text for c in ('\0', '*', '$')):
        return None
    pattern = re.compile(r"%[-+ #0']*[0-9]*(?:\.[0-9]*)?(?P<length>hh|ll|I64|I32|h|l|j|z|t|I)?(?P<specifier>[diouxXfFeEgGaAcspn%])")
    result, position = [], 0
    while True:
        start = text.find('%', position)
        if start < 0:
            return result
        match = pattern.match(text, start)
        if not match:
            return None
        position = match.end()
        if match['specifier'] == '%':
            if match.group() != '%%':
                return None
            continue
        result.append({'conversion': match.group(), 'length': match['length'] or '',
                       'specifier': match['specifier']})


def c_integer_name(typ):
    return C_INTEGER_NAMES[(typ.bits, typ.signed)]


def integer(typ):
    if not typ:
        return None
    spelling = typ.get('qualType', '')
    if HOST_TYPES.search(spelling) or re.search(r'\b(?:volatile|_Atomic)\b', spelling):
        return None
    name = typ.get('desugaredQualType', spelling)
    name = re.sub(r'\b(?:const|restrict)\b', '', name)
    return TYPES.get(' '.join(name.split()))


def promote(typ):
    return I32 if typ and typ.bits < 32 else typ


def usual(a, b):
    a, b = promote(a), promote(b)
    if not a or not b:
        return None
    if a.signed == b.signed:
        return a if a.bits >= b.bits else b
    unsigned, signed = (b, a) if a.signed else (a, b)
    return unsigned if unsigned.bits >= signed.bits else signed


def unwrap(node):
    while node.get('kind') in TRANSPARENT and len(node.get('inner', [])) == 1:
        node = node['inner'][0]
    return node


def physical_span(node, source):
    loc = node.get('loc', {})
    if 'includedFrom' in loc or ('file' in loc and Path(loc['file']).resolve() != source.resolve()):
        return None
    where = node.get('range', {})
    first, last = where.get('begin', {}), where.get('end', {})
    # Expanded macros need agreement among every expansion, not token guessing
    if 'expansionLoc' in first or 'expansionLoc' in last:
        return None
    for loc in (first, last):
        if 'offset' not in loc or ('file' in loc and Path(loc['file']).resolve() != source.resolve()):
            return None
    return first['offset'], last['offset'] + last.get('tokLen', 0)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def walk(node, parents=()):
    yield node, parents
    for child in node.get('inner', []):
        yield from walk(child, parents + (node,))


def in_bounds(bounds, typ):
    lo, hi = typ.bounds
    return lo <= bounds[0] <= bounds[1] <= hi


def bit_normal(term, bits):
    """Canonicalize congruences only through operations that preserve them"""
    tag = term[0]
    if tag == 'constant':
        return ('constant', term[1] % (1 << bits))
    if tag in ('unsigned', 'signed') and term[1] >= bits:
        return bit_normal(term[2], bits)
    if tag in RING:
        return (tag, bit_normal(term[1], bits), bit_normal(term[2], bits))
    if tag in ('negate', 'complement'):
        return (tag, bit_normal(term[1], bits))
    # Division, comparisons, right shifts and narrower casts are barriers
    return term


@dataclass
class Value:
    typ: Integer
    bounds: tuple
    term: tuple
    safe: bool = True
    warnings: frozenset = frozenset()
    signed_bounds: tuple | None = None


def signed_word_bounds(bounds, bits=32):
    """Hull of a mathematical interval interpreted as a signed low word"""
    lo, hi = bounds
    size, half = 1 << bits, 1 << (bits - 1)
    first, last = (lo + half) // size, (hi + half) // size
    return (lo - first * size, hi - first * size) if first == last else (-half, half - 1)


def signed_view(value):
    return value.signed_bounds if value.signed_bounds is not None else signed_word_bounds(value.bounds)


def convert(value, typ, twos):
    if not typ:
        return None
    if value.typ == typ or in_bounds(value.bounds, typ):
        return Value(typ, value.bounds, value.term, value.safe, value.warnings,
                     signed_view(value) if value.typ.bits <= 32 and typ.bits == 32 else None)
    if typ == I32 and value.typ == U32 and twos:
        return Value(typ, signed_view(value), ('signed', 32, value.term), value.safe, value.warnings, signed_view(value))
    if value.bounds[0] == value.bounds[1]:
        n = value.bounds[0] % (1 << typ.bits)
        if typ.signed and n >= 1 << (typ.bits - 1):
            n -= 1 << typ.bits
        return Value(typ, (n, n), ('constant', n), value.safe and (not typ.signed or twos), value.warnings)
    return Value(typ, typ.bounds, ('signed' if typ.signed else 'unsigned', typ.bits, value.term),
                 value.safe and (not typ.signed or twos), value.warnings,
                 signed_view(value) if value.typ.bits <= 32 and typ.bits == 32 else None)


class Analyzer:
    def __init__(self, tree, data, source, config):
        self.tree, self.data, self.source, self.config = tree, data, source, config
        self.twos = bool(config.get('twos_complement', False))
        self.nodes = {}
        self.parents = {}
        self.declarations = {}
        self.references = defaultdict(list)
        self.functions = []
        self.aliases = {}
        self.known = set()
        self.blocked = Counter()
        for node, parents in walk(tree):
            if 'id' in node:
                self.nodes[node['id']] = node
                self.parents[node['id']] = parents
            if node.get('kind') in ('VarDecl', 'ParmVarDecl', 'FunctionDecl', 'FieldDecl'):
                self.declarations[node['id']] = node
            if node.get('kind') == 'TypedefDecl':
                self.aliases[node.get('name')] = node.get('type', {})
            if node.get('kind') == 'DeclRefExpr':
                self.references[node.get('referencedDecl', {}).get('id')].append(node)
            if (node.get('kind') == 'FunctionDecl' and 'includedFrom' not in node.get('loc', {})
                    and any(n.get('kind') == 'CompoundStmt' for n in node.get('inner', []))
                    and physical_span(node, source)):
                self.functions.append(node)
        self.local_ranges = {}
        self.loop_read_ranges = {}
        self.signed_pow2_division = False
        option = config.get('signed_pow2_division')
        if option and self.twos:
            from source_index import functions
            path = Path(option['source'])
            data = path.read_bytes()
            if digest(data) != option['sha256']:
                raise RuntimeError('Signed power-of-two division source changed')
            text = data.decode('utf-8')
            definitions = [f for f in functions(text, str(path)) if f['name'] == 'mips_div_pow2_trunc']
            tokens = lambda s: tuple(t.group() for t in TOKEN.finditer(s) if t.lastgroup != 'comment')
            if len(definitions) != 1 or tokens(text[definitions[0]['start']:definitions[0]['end']]) != tokens(SIGNED_POW2_DIVISION_BODY):
                raise ValueError('Unrecognized signed power-of-two division body')
            self.signed_pow2_division = True
        for fn in self.functions:
            bounds = config.get('inferred_parameter_ranges', {}).get(self.function_key(fn), [])
            params = [n for n in fn.get('inner', []) if n.get('kind') == 'ParmVarDecl']
            for idx, param in enumerate(params):
                if idx < len(bounds) and bounds[idx] is not None and not self.mutated(param):
                    self.local_ranges[param['id']] = tuple(bounds[idx])
        self.unsigned_literals = set()
        self._ranges()
        if config.get('counted_loop_ranges', False) or config.get('bounded_mutable_ranges', False):
            for _ in range(4):
                if config.get('bounded_mutable_ranges', False):
                    self._mutable_ranges()
                if config.get('counted_loop_ranges', False):
                    self._loop_ranges()
                self._ranges()

    def function_key(self, fn):
        if fn.get('storageClass') != 'static':
            return fn['name']
        root = self.config.get('project_root')
        prefix = self.source.relative_to(Path(root)).as_posix() if root else self.source.as_posix()
        return prefix + '::' + fn['name']

    def mutated(self, decl):
        for ref in self.references.get(decl['id'], []):
            chain = list(self.parents.get(ref['id'], ()))
            while chain and chain[-1].get('kind') in TRANSPARENT:
                chain.pop()
            parent = chain[-1] if chain else {}
            if parent.get('kind') == 'UnaryOperator' and parent.get('opcode') in ('&', '++', '--'):
                return True
            if parent.get('kind') in ('BinaryOperator', 'CompoundAssignOperator') and parent.get('opcode') in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>='):
                if unwrap(parent['inner'][0]).get('id') == ref.get('id'):
                    return True
        return False

    def _ranges(self):
        # Immutable, nonescaping automatic scalars can reuse initializer ranges
        for _ in range(4):
            changed = False
            for node in self.declarations.values():
                if node.get('kind') != 'VarDecl' or node.get('storageClass') in ('static', 'extern'):
                    continue
                typ = integer(node.get('type'))
                loc = node.get('loc', {})
                offset = loc.get('offset')
                name = node.get('name', '').encode()
                # A macro initializer may lack an editable span but retain a direct local name
                direct = (offset is not None and 'includedFrom' not in loc and 'expansionLoc' not in loc and
                          ('file' not in loc or Path(loc['file']).resolve() == self.source.resolve()) and
                          name and self.data[offset:offset + len(name)] == name)
                if not typ or not node.get('inner') or not direct:
                    continue
                parents = self.parents.get(node['id'], ())
                if not any(p.get('kind') == 'FunctionDecl' for p in parents):
                    continue
                bad = False
                for ref in self.references.get(node['id'], []):
                    chain = list(self.parents.get(ref['id'], ()))
                    while chain and chain[-1].get('kind') in TRANSPARENT:
                        chain.pop()
                    parent = chain[-1] if chain else {}
                    if parent.get('kind') == 'UnaryOperator' and parent.get('opcode') in ('&', '++', '--'):
                        bad = True
                    if parent.get('kind') in ('BinaryOperator', 'CompoundAssignOperator') and parent.get('opcode') in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>='):
                        if unwrap(parent['inner'][0]).get('id') == ref.get('id'):
                            bad = True
                if bad:
                    continue
                value = self.value(node['inner'][-1])
                if value:
                    value = convert(value, typ, self.twos)
                    if value.safe and self.local_ranges.get(node['id']) != value.bounds:
                        self.local_ranges[node['id']] = value.bounds
                        changed = True
            if not changed:
                break

    def _mutable_ranges(self):
        """Infer all-write hulls and unit steps guarded toward bounded targets"""
        forbidden = {'GotoStmt', 'IndirectGotoStmt', 'LabelStmt', 'CaseStmt', 'DefaultStmt', 'GCCAsmStmt', 'MSAsmStmt'}
        allowed = {fn['id'] for fn in self.functions if not any(n.get('kind') in forbidden for n, _ in walk(fn))}
        for decl in self.declarations.values():
            if decl.get('kind') != 'VarDecl' or integer(decl.get('type')) != I32 or not decl.get('inner') or decl.get('storageClass') in ('static', 'extern'):
                continue
            fn = next((p for p in reversed(self.parents.get(decl['id'], ())) if p.get('kind') == 'FunctionDecl'), None)
            if not fn or fn['id'] not in allowed:
                continue
            values = [decl['inner'][-1]]
            changed, valid = False, True
            for ref in self.references.get(decl['id'], []):
                context, _ = self.context(ref)
                if not context:
                    continue
                kind, op = context.get('kind'), context.get('opcode')
                if kind == 'UnaryOperator' and op == '&':
                    valid = False
                elif kind == 'BinaryOperator' and op == '=' and unwrap(context['inner'][0]).get('id') == ref['id']:
                    changed = True
                    values.append(context['inner'][1])
                elif kind == 'CompoundAssignOperator' and unwrap(context['inner'][0]).get('id') == ref['id']:
                    valid = False
                elif kind == 'UnaryOperator' and op in ('++', '--'):
                    changed = True
                    parent, selected = self.context(context)
                    if parent and parent.get('kind') == 'CompoundStmt' and len(parent.get('inner', [])) == 1:
                        selected = parent
                        parent = self.parents[parent['id']][-1]
                    if not parent or parent.get('kind') != 'IfStmt' or len(parent.get('inner', [])) != 2 or parent['inner'][1].get('id') != selected.get('id'):
                        valid = False
                        continue
                    condition = unwrap(parent['inner'][0])
                    if condition.get('kind') != 'BinaryOperator' or condition.get('opcode') not in ('<', '>') or any(integer(n.get('type')) != I32 for n in condition['inner']):
                        valid = False
                        continue
                    a, b = map(unwrap, condition['inner'])
                    if condition['opcode'] == '>':
                        a, b = b, a
                    counter, target = (a, b) if op == '++' else (b, a)
                    if counter.get('kind') != 'DeclRefExpr' or counter.get('referencedDecl', {}).get('id') != decl['id']:
                        valid = False
                        continue
                    values.append(target)
            if not valid or not changed:
                continue
            bounds = []
            for expression in values:
                value = self.value(expression)
                if not value or not value.safe:
                    break
                value = convert(value, I32, self.twos)
                if not value.safe:
                    break
                bounds.append(value.bounds)
            else:
                self.local_ranges[decl['id']] = (min(v[0] for v in bounds), max(v[1] for v in bounds))

    def _loop_ranges(self):
        """Bound plain counted induction reads only within their loop body"""
        def comma_parts(node):
            node = unwrap(node)
            if node.get('kind') == 'BinaryOperator' and node.get('opcode') == ',':
                return sum((comma_parts(n) for n in node['inner']), [])
            return [node]

        for fn in self.functions:
            if any(n.get('kind') in ('GotoStmt', 'IndirectGotoStmt', 'LabelStmt') for n, _ in walk(fn)):
                continue
            for loop, _ in walk(fn):
                children = loop.get('inner', [])
                if loop.get('kind') != 'ForStmt' or len(children) != 5 or children[1]:
                    continue
                init, _, condition, increment, body = children
                condition = unwrap(condition)
                if condition.get('kind') != 'BinaryOperator' or condition.get('opcode') != '<':
                    continue
                counter, limit = map(unwrap, condition['inner'])
                if counter.get('kind') != 'DeclRefExpr' or integer(counter.get('type')) != I32 or any(integer(n.get('type')) != I32 for n in condition['inner']):
                    continue
                counter_id = counter['referencedDecl']['id']
                # Bounds must stay invariant across iterations and opaque calls
                stable = True
                for node, _ in walk(limit):
                    if node.get('kind') in ('MemberExpr', 'ArraySubscriptExpr', 'CallExpr'):
                        stable = False
                    if node.get('kind') == 'DeclRefExpr':
                        decl = self.declarations.get(node.get('referencedDecl', {}).get('id'), {})
                        if decl.get('kind') not in ('VarDecl', 'ParmVarDecl') or self.mutated(decl):
                            stable = False
                        if decl.get('storageClass') in ('static', 'extern'):
                            stable = False
                        if not any(p.get('kind') == 'FunctionDecl' for p in self.parents.get(decl.get('id'), ())):
                            stable = False
                bound = self.value(limit)
                if not stable or not bound or not bound.safe or bound.bounds[1] <= 0:
                    continue
                starts, updates = {}, {}
                for node in comma_parts(init):
                    if node.get('kind') != 'BinaryOperator' or node.get('opcode') != '=':
                        continue
                    lhs, rhs = node['inner']
                    lhs = unwrap(lhs)
                    if lhs.get('kind') == 'DeclRefExpr':
                        starts[lhs['referencedDecl']['id']] = (lhs, rhs)
                for node in comma_parts(increment):
                    if node.get('kind') == 'UnaryOperator' and node.get('opcode') == '++':
                        ref = unwrap(node['inner'][0])
                        if ref.get('kind') == 'DeclRefExpr':
                            updates[ref['referencedDecl']['id']] = ref
                if counter_id not in starts or counter_id not in updates:
                    continue
                initial = self.value(starts[counter_id][1])
                if not initial or not initial.safe or initial.bounds != (0, 0):
                    continue
                for identity, (assigned, expression) in starts.items():
                    decl = self.declarations.get(identity, {})
                    typ = integer(decl.get('type'))
                    if identity not in updates or not typ or decl.get('storageClass') in ('static', 'extern'):
                        continue
                    if not any(p.get('kind') == 'FunctionDecl' for p in self.parents.get(identity, ())):
                        continue
                    allowed = {assigned['id'], updates[identity]['id']}
                    valid = True
                    for ref in self.references.get(identity, []):
                        context, _ = self.context(ref)
                        if context and (context.get('kind') == 'UnaryOperator' and context.get('opcode') in ('&', '++', '--') or
                                        context.get('kind') in ('BinaryOperator', 'CompoundAssignOperator') and
                                        context.get('opcode') in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>=') and
                                        unwrap(context['inner'][0]).get('id') == ref['id']):
                            in_loop = any(p.get('id') == loop.get('id') for p in self.parents.get(ref['id'], ()))
                            address = context.get('kind') == 'UnaryOperator' and context.get('opcode') == '&'
                            if ref['id'] not in allowed and (in_loop or address):
                                valid = False
                    start = self.value(expression)
                    if not valid or not start or not start.safe:
                        continue
                    start = convert(start, typ, self.twos)
                    # Include the final increment before the failed loop test
                    complete = (start.bounds[0], start.bounds[1] + bound.bounds[1])
                    if not in_bounds(complete, typ):
                        continue
                    bounds = (start.bounds[0], complete[1] - 1)
                    for ref in self.references.get(identity, []):
                        if any(p.get('id') == body.get('id') for p in self.parents.get(ref['id'], ())):
                            self.loop_read_ranges[ref['id']] = bounds

    def value(self, node, removed=frozenset(), unchanged_conditions=frozenset()):
        def evaluate(child):
            # retain the existing override signature for ordinary callers
            return self.value(child,removed,unchanged_conditions) if unchanged_conditions else self.value(child,removed)
        kind = node.get('kind')
        children = node.get('inner', [])
        typ = integer(node.get('type'))
        if kind in TRANSPARENT and len(children) == 1:
            return evaluate(children[0])
        if kind == 'CStyleCastExpr' and len(children) == 1:
            value = evaluate(children[0])
            if not value:
                return None
            return value if node['id'] in removed else convert(value, typ, self.twos)
        if not typ:
            return None
        if kind in ('IntegerLiteral', 'CharacterLiteral'):
            n = int(node['value'])
            if node.get('id') in self.unsigned_literals:
                typ = U32
            return Value(typ, (n, n), ('constant', n))
        if kind == 'DeclRefExpr':
            bounds = self.loop_read_ranges.get(node['id'], self.local_ranges.get(node.get('referencedDecl', {}).get('id'), typ.bounds))
            # Physical read identity avoids treating two global reads as one
            return Value(typ, bounds, ('read', physical_span(node, self.source), typ.bits, typ.signed))
        if kind == 'MemberExpr':
            decl = self.declarations.get(node.get('referencedMemberDecl'), {})
            if decl.get('isBitfield'):
                return None
            bounds = self.config.get('validated_global_field_ranges', {}).get(self.global_field_key(node), typ.bounds)
            return Value(typ, tuple(bounds), ('read', physical_span(node, self.source), typ.bits, typ.signed))
        if kind == 'CallExpr' and self.signed_pow2_division and len(children) == 3:
            callee = unwrap(children[0]).get('referencedDecl', {})
            decl = self.declarations.get(callee.get('id'), {})
            params = [n for n in decl.get('inner', []) if n.get('kind') == 'ParmVarDecl']
            if (callee.get('kind') == 'FunctionDecl' and callee.get('name') == 'mips_div_pow2_trunc' and
                    decl.get('storageClass') != 'static' and typ == I32 and
                    [integer(p.get('type')) for p in params] == [I32, U32]):
                val, shift = evaluate(children[1]), evaluate(children[2])
                if val and shift:
                    val, shift = convert(val, I32, self.twos), convert(shift, U32, self.twos)
                    if val.safe and shift.safe and 0 <= shift.bounds[0] <= shift.bounds[1] < 32:
                        def quotient(v, s):
                            return (1 if v >= 0 else -1) * (abs(v) // (1 << s))
                        ends = [quotient(v, s) for v in val.bounds for s in shift.bounds]
                        return Value(I32, (min(ends), max(ends)), ('opaque_read', physical_span(node, self.source), 32, True))
        if kind in ('CallExpr', 'ArraySubscriptExpr'):
            return Value(typ, typ.bounds, ('opaque_read', physical_span(node, self.source), typ.bits, typ.signed))
        if kind == 'ConditionalOperator' and len(children) == 3:
            # callers may compare unchanged condition evaluations without classifying their effects
            condition = (Value(I32,(0,1),('unchanged_condition',children[0].get('id')))
                         if children[0].get('id') in unchanged_conditions
                         else evaluate(children[0]))
            a,b = (evaluate(child) for child in children[1:])
            if not condition or not a or not b:
                return None
            domain = usual(a.typ, b.typ)
            a, b = convert(a, domain, self.twos), convert(b, domain, self.twos)
            result = Value(domain, (min(a.bounds[0], b.bounds[0]), max(a.bounds[1], b.bounds[1])),
                           ('conditional', condition.term, a.term, b.term), condition.safe and a.safe and b.safe,
                           condition.warnings | a.warnings | b.warnings)
            if domain == U32 and self.twos:
                sa, sb = signed_view(a), signed_view(b)
                result.signed_bounds = (min(sa[0], sb[0]), max(sa[1], sb[1]))
            return result
        if kind == 'UnaryOperator' and len(children) == 1:
            value = evaluate(children[0])
            if not value or node.get('opcode') not in ('+', '-', '~', '!'):
                return None
            value = convert(value, promote(value.typ), self.twos)
            op = node['opcode']
            if op == '+':
                return value
            if op == '!':
                return Value(I32, (0, 1), ('not', value.term), value.safe, value.warnings)
            bounds = (-value.bounds[1], -value.bounds[0]) if op == '-' else value.typ.bounds
            result = Value(value.typ, bounds, ('negate' if op == '-' else 'complement', value.term), value.safe, value.warnings)
            if value.typ.signed and not in_bounds(bounds, value.typ):
                result.safe = False
            return self.finish(result)
        if kind == 'BinaryOperator' and len(children) == 2:
            op = node.get('opcode')
            if op not in RING | COMPARE | {'/', '%', '<<', '>>'}:
                return None
            a, b = (evaluate(c) for c in children)
            if not a or not b:
                return None
            warnings = a.warnings | b.warnings
            if op in COMPARE and promote(a.typ).signed != promote(b.typ).signed:
                warnings |= frozenset({physical_span(node, self.source)})
            domain = promote(a.typ) if op in ('<<', '>>') else usual(a.typ, b.typ)
            a = convert(a, domain, self.twos)
            b = convert(b, promote(b.typ) if op in ('<<', '>>') else domain, self.twos)
            safe = a.safe and b.safe
            if op == '+':
                bounds = (a.bounds[0] + b.bounds[0], a.bounds[1] + b.bounds[1])
            elif op == '-':
                bounds = (a.bounds[0] - b.bounds[1], a.bounds[1] - b.bounds[0])
            elif op == '*':
                endpoints = [x * y for x in a.bounds for y in b.bounds]
                bounds = (min(endpoints), max(endpoints))
            elif op in ('&', '|', '^'):
                bounds = domain.bounds
                if op == '&' and b.bounds[0] == b.bounds[1] and b.bounds[0] >= 0:
                    bounds = (0, min(b.bounds[0], domain.bounds[1]))
                if op == '&' and a.bounds[0] == a.bounds[1] and a.bounds[0] >= 0:
                    bounds = (0, min(a.bounds[0], domain.bounds[1]))
            elif op in COMPARE:
                return Value(I32, (0, 1), (op, a.term, b.term), safe, warnings)
            elif op in ('<<', '>>'):
                safe &= 0 <= b.bounds[0] <= b.bounds[1] < domain.bits
                if b.bounds[0] != b.bounds[1] or not safe:
                    return None
                shift = b.bounds[0]
                if op == '<<':
                    bounds = (a.bounds[0] << shift, a.bounds[1] << shift)
                    safe &= not domain.signed or a.bounds[0] >= 0
                    op, b = '*', Value(domain, (1 << shift, 1 << shift), ('constant', 1 << shift))
                else:
                    bounds = (a.bounds[0] >> shift, a.bounds[1] >> shift)
                    return Value(domain, bounds, ('arithmetic_shift' if domain.signed else 'logical_shift', a.term, b.term), safe, warnings)
            else:
                safe &= not (b.bounds[0] <= 0 <= b.bounds[1])
                safe &= not (domain.signed and a.bounds[0] == domain.bounds[0] and b.bounds[0] <= -1 <= b.bounds[1])
                if b.bounds[0] != b.bounds[1] or b.bounds[0] == 0:
                    return None
                divisor = b.bounds[0]
                trunc = lambda n: (abs(n) // abs(divisor)) * (-1 if (n < 0) != (divisor < 0) else 1)
                bounds = (min(trunc(n) for n in a.bounds), max(trunc(n) for n in a.bounds)) if op == '/' else (-(abs(divisor) - 1), abs(divisor) - 1)
                if not domain.signed and op == '%':
                    bounds = (0, abs(divisor) - 1)
                category = 'nonnegative_division' if a.bounds[0] >= 0 and b.bounds[0] > 0 else 'signed_division' if domain.signed else 'unsigned_division'
                return Value(domain, bounds, (category, op, a.term, b.term), safe, warnings)
            result = Value(domain, bounds, (op, a.term, b.term), safe, warnings)
            if domain == U32 and self.twos and op in ('+', '-', '*'):
                sa, sb = signed_view(a), signed_view(b)
                if op == '+':
                    lift = (sa[0] + sb[0], sa[1] + sb[1])
                elif op == '-':
                    lift = (sa[0] - sb[1], sa[1] - sb[0])
                else:
                    products = [x * y for x in sa for y in sb]
                    lift = (min(products), max(products))
                result.signed_bounds = signed_word_bounds(lift)
            if domain.signed and not in_bounds(bounds, domain):
                result.safe = False
            return self.finish(result)
        return None

    def finish(self, value):
        if not value.typ.signed and not in_bounds(value.bounds, value.typ):
            return Value(value.typ, value.typ.bounds, ('unsigned', value.typ.bits, value.term), value.safe, value.warnings, value.signed_bounds)
        return value

    def replacement(self, cast):
        span = physical_span(cast, self.source)
        if not span or len(cast.get('inner', [])) != 1:
            return None
        if re.search(rb'^\s*#', self.data[span[0]:span[1]], re.MULTILINE):
            return None
        for node, _ in walk(cast):
            if re.search(r'\b(?:volatile|_Atomic)\b', node.get('type', {}).get('qualType', '')):
                return None
            if node.get('kind') == 'MemberExpr' and self.declarations.get(node.get('referencedMemberDecl'), {}).get('isBitfield'):
                return None
        operand = cast['inner'][0]
        inner_span = physical_span(operand, self.source)
        if not inner_span or not span[0] < inner_span[0] < inner_span[1] <= span[1]:
            return None
        prefix = self.data[span[0]:inner_span[0]]
        if not re.fullmatch(rb'\(\s*[A-Za-z_][A-Za-z_0-9\s]*\)\s*', prefix):
            return None
        text = self.data[inner_span[0]:inner_span[1]]
        if unwrap(operand).get('kind') not in ('DeclRefExpr', 'MemberExpr', 'IntegerLiteral', 'CharacterLiteral', 'CallExpr', 'ArraySubscriptExpr') and operand.get('kind') != 'ParenExpr':
            text = b'(' + text + b')'
        return span[0], span[1], text.decode('utf-8')

    def context(self, node):
        current = node
        chain = list(self.parents.get(node['id'], ()))
        while chain and chain[-1].get('kind') in TRANSPARENT:
            current = chain.pop()
        return (chain[-1] if chain else None), current

    def sink_type(self, node):
        context, selected = self.context(node)
        if not context:
            return None
        children = context.get('inner', [])
        if context.get('kind') == 'VarDecl' and children and children[-1].get('id') == selected.get('id'):
            return integer(context.get('type'))
        if context.get('kind') == 'BinaryOperator' and context.get('opcode') == '=' and children[-1].get('id') == selected.get('id'):
            return integer(children[0].get('type'))
        if context.get('kind') == 'ReturnStmt':
            fn = next((p for p in reversed(self.parents[node['id']]) if p.get('kind') == 'FunctionDecl'), None)
            if fn:
                spelling = fn['type']['qualType'].split(' (', 1)[0]
                return integer(self.aliases.get(spelling, {'qualType': spelling}))
        if context.get('kind') == 'CallExpr' and children:
            callee = unwrap(children[0])
            decl = self.declarations.get(callee.get('referencedDecl', {}).get('id'), {})
            params = [n for n in decl.get('inner', []) if n.get('kind') == 'ParmVarDecl']
            for idx, child in enumerate(children[1:]):
                if child.get('id') == selected.get('id') and idx < len(params):
                    return integer(params[idx].get('type'))
        return None

    def printf_context(self, node):
        context, selected = self.context(node)
        if not context or context.get('kind') != 'CallExpr':
            return None
        children = context.get('inner', [])
        if not children:
            return None
        target = unwrap(children[0]).get('referencedDecl', {})
        decl = self.declarations.get(target.get('id'), {})
        positions = {'printf': 0, 'fprintf': 1, 'sprintf': 1, 'snprintf': 2}
        name = target.get('name')
        if name not in positions or not decl.get('variadic'):
            return None
        args = children[1:]
        format_index = positions[name]
        if len(args) <= format_index:
            return None
        literal = unwrap(args[format_index])
        if literal.get('kind') != 'StringLiteral':
            return None
        try:
            text = json.loads(literal['value'])
        except (ValueError, KeyError):
            return None
        conversions = printf_conversions(text)
        if conversions is None or len(args) - format_index - 1 != len(conversions):
            return None
        argument = next((i for i, arg in enumerate(args) if arg.get('id') == selected.get('id')), None)
        if argument is None or argument <= format_index:
            return None
        return {'callee': name, 'argument_index': argument, 'format': text,
                **conversions[argument - format_index - 1]}

    def group(self, rule, edits, function, **extra):
        return {'rule': rule, 'function': function['name'], 'edits': [list(e) for e in edits], **extra}

    def common_word_groups(self):
        """Cache repeated stable operands in their actual observed word domain"""
        if not self.config.get('common_word_subexpressions', True):
            return []
        groups = []
        for fn in self.functions:
            if any(n.get('kind') in ('GotoStmt', 'IndirectGotoStmt', 'LabelStmt') for n, _ in walk(fn)):
                continue
            body = next(n for n in fn['inner'] if n.get('kind') == 'CompoundStmt')
            buckets = defaultdict(list)
            reserved = {t.group() for t in TOKEN.finditer(self.data[slice(*physical_span(fn, self.source))].decode('latin1')) if t.lastgroup == 'identifier'}
            for cast, _ in walk(fn):
                target = integer(cast.get('type'))
                if cast.get('kind') != 'CStyleCastExpr' or target not in (I32, U32):
                    continue
                source_type = integer(cast.get('inner', [{}])[0].get('type'))
                edit = self.replacement(cast)
                parent, selected = self.context(cast)
                if not source_type or source_type.bits > 32 or not edit or not parent:
                    continue
                signed = target == I32
                allowed_context = COMPARE | {'/', '%', '>>'} if signed else RING | {'/', '%'}
                if parent.get('kind') != 'BinaryOperator' or parent.get('opcode') not in allowed_context:
                    continue
                children = parent['inner']
                index = next((i for i, n in enumerate(children) if n.get('id') == selected.get('id')), None)
                if index is None:
                    continue
                if signed and (not self.twos or source_type != U32
                               or promote(integer(children[1 - index].get('type'))) != I32):
                    continue
                other = cast['inner'][0] if signed else children[1 - index]
                while other.get('kind') in ('ImplicitCastExpr', 'ConstantExpr') and len(other.get('inner', [])) == 1:
                    other = other['inner'][0]
                expr = unwrap(other)
                typ = integer(expr.get('type'))
                where = physical_span(other, self.source)
                if not typ or typ.bits > 32 or (not signed and promote(typ) == U32) or not where:
                    continue
                refs = [n for n, _ in walk(expr) if n.get('kind') == 'DeclRefExpr']
                if not refs:
                    continue
                allowed = {'DeclRefExpr', 'IntegerLiteral', 'CharacterLiteral', 'BinaryOperator', 'UnaryOperator', 'CStyleCastExpr'} | TRANSPARENT
                if any(n.get('kind') not in allowed or n.get('opcode') in ('++', '--', '&', '*=') for n, _ in walk(expr)):
                    continue
                valid = True
                for ref in refs:
                    decl = self.declarations.get(ref.get('referencedDecl', {}).get('id'), {})
                    if (decl.get('kind') not in ('ParmVarDecl', 'VarDecl') or not integer(decl.get('type'))
                            or decl.get('storageClass') in ('static', 'extern') or self.mutated(decl)
                            or decl.get('kind') == 'VarDecl' and 'init' not in decl):
                        valid = False
                if not valid:
                    continue
                # Totality must hold for declared types, without caller assumptions
                previous = self.local_ranges
                self.local_ranges = {}
                value = self.value(expr)
                self.local_ranges = previous
                if not value or not value.safe:
                    continue
                def key(node):
                    if node.get('kind') in TRANSPARENT:
                        return key(node['inner'][0])
                    if node.get('kind') == 'DeclRefExpr':
                        return ('ref', node['referencedDecl']['id'])
                    return (node.get('kind'), node.get('opcode'), node.get('value'),
                            tuple(integer(node.get('type')).__dict__.values()) if integer(node.get('type')) else None,
                            tuple(key(n) for n in node.get('inner', [])))
                buckets[(signed, key(expr))].append((cast, edit, other, expr, refs))
            for occurrences in buckets.values():
                if len(occurrences) < 2:
                    continue
                first = min(item[1][0] for item in occurrences)
                statement = next((n for n in body['inner'] if physical_span(n, self.source)
                                  and physical_span(n, self.source)[0] <= first < physical_span(n, self.source)[1]), None)
                if not statement:
                    continue
                insertion = physical_span(statement, self.source)[0]
                expr, refs = occurrences[0][3:]
                signed = integer(occurrences[0][0].get('type')) == I32
                if any(self.declarations[r['referencedDecl']['id']].get('kind') == 'VarDecl'
                       and (not physical_span(self.declarations[r['referencedDecl']['id']], self.source)
                            or physical_span(self.declarations[r['referencedDecl']['id']], self.source)[1] >= insertion
                            or not any(p.get('id') == body['id'] for p in self.parents.get(self.declarations[r['referencedDecl']['id']]['id'], ())))
                       for r in refs):
                    continue
                expr_span = physical_span(expr, self.source)
                if not expr_span:
                    continue
                base = refs[0]['referencedDecl']['name'] + ('_signed' if signed else '_word') if expr.get('kind') == 'DeclRefExpr' else ('signed_expr' if signed else 'word_expr')
                if expr.get('kind') == 'BinaryOperator' and expr.get('opcode') == '/':
                    left, right = (unwrap(n) for n in expr['inner'])
                    if left.get('kind') == 'DeclRefExpr' and right.get('kind') == 'IntegerLiteral':
                        base = ('half_' + left['referencedDecl']['name']) if int(right['value']) == 2 else left['referencedDecl']['name'] + '_div_' + right['value']
                if signed and expr.get('kind') == 'BinaryOperator' and expr.get('opcode') in ('+', '-'):
                    left, right = (unwrap(n) for n in expr['inner'])
                    if left.get('kind') == 'DeclRefExpr' and right.get('kind') == 'IntegerLiteral':
                        base = left['referencedDecl']['name'] + ('_plus_' if expr['opcode'] == '+' else '_minus_') + right['value']
                name, suffix = base, 0
                while name in reserved:
                    name = base + str(suffix)
                    suffix += 1
                reserved.add(name)
                line = self.data.rfind(b'\n', 0, insertion) + 1
                indent = self.data[line:insertion]
                if indent.strip():
                    continue
                eol = '\r\n' if b'\r\n' in self.data else '\n'
                spelling = self.config.get('type_spellings', {}).get('signed32' if signed else 'unsigned32', 'int' if signed else 'unsigned int')
                initializer = self.data[expr_span[0]:expr_span[1]].decode('utf-8')
                edits = [(insertion, insertion, 'const ' + spelling + ' ' + name + ' = ' + initializer + ';' + eol + indent.decode())]
                for cast, edit, other, _, _ in occurrences:
                    if not signed:
                        edits.append(edit)
                    a, b = physical_span(cast if signed else other, self.source)
                    edits.append((a, b, name))
                if any(a < d and c < b for i, (a, b, _) in enumerate(edits) for c, d, _ in edits[i + 1:]):
                    continue
                contract = ('Repeated stable total unsigned32 expression is converted once at signed32 initialization;the same signed word is observed by every use on the established twos-complement target' if signed else
                            'Repeated stable total expression evaluated with original signed division,then converted once at uint32 initialization;unsigned arithmetic domain unchanged for every declared input,including negative extents')
                groups.append(self.group('signed_common_subexpression' if signed else 'unsigned_common_subexpression', edits, fn, variables=[name],
                                         cast_sites=[list(physical_span(item[0], self.source)) for item in occurrences],
                                         declaration_sites=sorted({self.declarations[r['referencedDecl']['id']]['loc']['offset'] for r in refs}),
                                         identifier_sites=self.identifier_sites(fn, {r['referencedDecl']['name'] for r in refs}),
                                         contract=contract))
        return groups

    def low_word_multiply_groups(self):
        """Reuse an existing unsigned product boundary without changing its domain"""
        option = self.config.get('low_word_multiply')
        if not option or not self.twos or not self.config.get('visible_low_word_multiply', False):
            return []
        header = Path(option['header'])
        contents = header.read_bytes()
        if hashlib.sha256(contents).hexdigest() != option['sha256']:
            raise RuntimeError('Low-word multiplication header changed')
        definition = LOW_WORD_MULTIPLY_DEFINITION
        if definition not in contents.decode('utf-8').splitlines():
            raise ValueError('Unrecognized low-word multiplication definition')
        if not any(d.get('name') == 'mips_div_pow2_trunc' for d in self.declarations.values()):
            return []
        if re.search(rb'^\s*#\s*(?:define|undef)\s+mul_lo\b', self.data, re.MULTILINE):
            return []
        groups = []
        for fn in self.functions:
            for cast, _ in walk(fn):
                if (cast.get('kind') != 'CStyleCastExpr' or integer(cast.get('type')) != I32
                        or cast.get('castKind') != 'IntegralCast' or len(cast.get('inner', [])) != 1):
                    continue
                product = unwrap(cast['inner'][0])
                if product.get('kind') != 'BinaryOperator' or product.get('opcode') != '*' or integer(product.get('type')) != U32:
                    continue
                span = physical_span(cast, self.source)
                if not span or any(token in self.data[span[0]:span[1]] for token in (b'/*', b'//', b'#')):
                    continue
                args, removed = [], [span]
                for child in product['inner']:
                    node = unwrap(child)
                    typ = integer(node.get('type'))
                    if not typ or typ.bits > 32:
                        break
                    if node.get('kind') == 'CStyleCastExpr' and typ == U32:
                        edit = self.replacement(node)
                        if not edit:
                            break
                        removed.append(physical_span(node, self.source))
                        node = unwrap(node['inner'][0])
                        if not integer(node.get('type')) or integer(node.get('type')).bits > 32:
                            break
                    location = physical_span(node, self.source)
                    if not location:
                        break
                    text = self.data[location[0]:location[1]].decode('utf-8')
                    if node.get('kind') not in ('DeclRefExpr', 'MemberExpr', 'IntegerLiteral'):
                        text = '(' + text + ')'
                    args.append(text)
                if len(args) != 2:
                    continue
                groups.append(self.group('existing_low_word_multiply_boundary',
                    [(span[0], span[1], 'mul_lo(' + ', '.join(args) + ')')], fn,
                    cast_sites=[list(x) for x in removed], dependency_scope=span,
                    contract='Original unsigned32 multiplication followed by signed32 interpretation;the existing macro performs exactly these conversions and evaluates each operand once'))
        return groups

    def cast_groups(self):
        groups = []
        for fn in self.functions:
            for node, _ in walk(fn):
                if node.get('kind') != 'CStyleCastExpr' or integer(node.get('type')) is None:
                    continue
                span = physical_span(node, self.source)
                if not span:
                    self.blocked['macro_expansion'] += 1
                    continue
                self.known.add(span)
                edit = self.replacement(node)
                if not edit:
                    self.blocked['nonphysical_or_commented_prefix'] += 1
                    continue
                operand = node['inner'][0]
                source, target = integer(operand.get('type')), integer(node.get('type'))
                if not source:
                    self.blocked['host_pointer_enum_or_noninteger_operand'] += 1
                    continue
                context, selected = self.context(node)
                if context and context.get('kind') in ('UnaryExprOrTypeTraitExpr', 'GenericSelectionExpr', 'ChooseExpr', 'TypeTraitExpr'):
                    self.blocked['type_observer'] += 1
                    continue
                if unwrap(operand).get('kind') == 'MemberExpr' and self.declarations.get(unwrap(operand).get('referencedMemberDecl'), {}).get('isBitfield'):
                    self.blocked['bitfield'] += 1
                    continue
                rule = None
                if source == target:
                    rule = 'same_integer_type'
                elif self.sink_type(node) == target:
                    # Preserve native narrowing diagnostics and negative constants
                    val = self.value(operand)
                    constant_boundary = val and val.bounds[0] == val.bounds[1] and not in_bounds(val.bounds, target)
                    if source.bits <= target.bits and not constant_boundary:
                        rule = 'destination_conversion'
                if not rule and context and context.get('kind') == 'CStyleCastExpr':
                    outer = integer(context.get('type'))
                    if outer and not outer.signed and not target.signed and outer.bits <= target.bits:
                        rule = 'nested_unsigned_modulo'
                if not rule and self.twos and target == U32 and source.signed and source.bits <= 32:
                    original = self.value(node)
                    for literal, parents in walk(operand):
                        where = physical_span(literal, self.source)
                        if (literal.get('kind') != 'IntegerLiteral' or integer(literal.get('type')) != I32
                                or not where or any(p.get('kind') in ('CallExpr', 'ArraySubscriptExpr', 'MemberExpr') for p in parents)):
                            continue
                        token = self.data[where[0]:where[1]].decode('utf-8')
                        if not re.fullmatch(r'(?:0[xX][0-9a-fA-F]+|[0-9]+)', token):
                            continue
                        self.unsigned_literals = {literal['id']}
                        changed = self.value(node, frozenset({node['id']}))
                        self.unsigned_literals = set()
                        if (original and changed and original.safe and changed.safe and changed.typ == U32
                                and not changed.warnings - original.warnings
                                and bit_normal(original.term, 32) == bit_normal(changed.term, 32)):
                            inner = physical_span(operand, self.source)
                            replacement = self.data[inner[0]:where[1]] + b'u' + self.data[where[1]:inner[1]]
                            if unwrap(operand).get('kind') not in ('DeclRefExpr', 'MemberExpr', 'IntegerLiteral', 'CharacterLiteral', 'CallExpr', 'ArraySubscriptExpr') and operand.get('kind') != 'ParenExpr':
                                replacement = b'(' + replacement + b')'
                            groups.append(self.group('unsigned_operand_literal_anchor',
                                                     [(span[0], span[1], replacement.decode('utf-8'))], fn,
                                                     cast_sites=[list(span)], dependency_scope=span))
                            rule = 'emitted'
                            break
                    if rule == 'emitted':
                        continue
                if not rule and context and context.get('kind') == 'BinaryOperator':
                    op = context.get('opcode')
                    children = context.get('inner', [])
                    if op in RING | COMPARE | {'/', '%'} and len(children) == 2:
                        index = next((i for i, c in enumerate(children) if c.get('id') == selected.get('id')), None)
                        if index is not None:
                            other = integer(unwrap(children[1 - index]).get('type'))
                            if target.bits >= 32 and usual(source, other) == target:
                                if op in COMPARE and promote(source).signed != promote(other).signed:
                                    self.blocked['explicit_sign_comparison_boundary'] += 1
                                else:
                                    rule = 'usual_arithmetic_conversion'
                            if not rule and target == U32 and source.bits <= 32:
                                sibling = unwrap(children[1 - index])
                                where = physical_span(sibling, self.source)
                                if op in RING | {'/', '%'} and sibling.get('kind') == 'IntegerLiteral' and where:
                                    token = self.data[where[0]:where[1]].decode('utf-8')
                                    if integer(sibling.get('type')) == I32 and re.fullmatch(r'(?:0[xX][0-9a-fA-F]+|[0-9]+)', token):
                                        groups.append(self.group('unsigned_literal_anchor',
                                                                 [edit, (where[0], where[1], token + 'u')], fn,
                                                                 cast_sites=[list(span)]))
                                        continue
                                # Let a bounded nonnegative quotient supply the unsigned domain
                                if op in RING | {'/', '%'}:
                                    original = self.value(context)
                                    for literal, _ in walk(sibling):
                                        where = physical_span(literal, self.source)
                                        if literal.get('kind') != 'IntegerLiteral' or integer(literal.get('type')) != I32 or not where:
                                            continue
                                        token = self.data[where[0]:where[1]].decode('utf-8')
                                        if not re.fullmatch(r'(?:0[xX][0-9a-fA-F]+|[0-9]+)', token):
                                            continue
                                        self.unsigned_literals = {literal['id']}
                                        changed = self.value(context, frozenset({node['id']}))
                                        self.unsigned_literals = set()
                                        if (original and changed and original.safe and changed.safe
                                                and changed.typ == U32 and not changed.warnings - original.warnings
                                                and bit_normal(original.term, 32) == bit_normal(changed.term, 32)):
                                            groups.append(self.group('bounded_subexpression_unsigned_anchor',
                                                                     [edit, (where[0], where[1], token + 'u')], fn,
                                                                     cast_sites=[list(span)], dependency_scope=physical_span(context, self.source)))
                                            rule = 'emitted'
                                            break
                                    if rule == 'emitted':
                                        continue
                if not rule and target == I32 and source.bits < 32 and context:
                    if (context.get('kind') == 'BinaryOperator' and context.get('opcode') != '='
                            or context.get('kind') in ('UnaryOperator', 'ArraySubscriptExpr')):
                        rule = 'integer_promotion'
                if rule:
                    groups.append(self.group(rule, [edit], fn, cast_sites=[list(span)],
                                             dependency_scope=physical_span(context, self.source) if context else None))
                else:
                    self.blocked['numeric_or_consumer_contract'] += 1
        return groups

    def bounded_groups(self):
        if not self.twos:
            return []
        groups = []
        for fn in self.functions:
            for root, _ in walk(fn):
                if root.get('kind') not in ('VarDecl', 'BinaryOperator', 'ReturnStmt'):
                    continue
                if root.get('kind') == 'VarDecl':
                    if not root.get('inner'):
                        continue
                    expr, target = root['inner'][-1], integer(root.get('type'))
                elif root.get('opcode') == '=':
                    expr, target = root['inner'][-1], integer(root['inner'][0].get('type'))
                elif root.get('kind') == 'ReturnStmt' and root.get('inner'):
                    expr = root['inner'][0]
                    spelling = fn['type']['qualType'].split(' (', 1)[0]
                    target = integer(self.aliases.get(spelling, {'qualType': spelling}))
                else:
                    continue
                if not target or target.bits > 32:
                    continue
                casts = [n for n, _ in walk(expr) if n.get('kind') == 'CStyleCastExpr' and integer(n.get('type'))]
                if not casts:
                    continue
                # Never erase intermediate narrowings or host-width boundaries
                candidates = [c for c in casts if integer(c['type']).bits == 32
                              and integer(c['inner'][0].get('type'))
                              and integer(c['inner'][0].get('type')).bits <= 32]
                # Opaque call results and loads do not hide observable arguments
                if any(any(p.get('kind') in ('CallExpr', 'ArraySubscriptExpr', 'MemberExpr')
                           for p in self.parents.get(c['id'], ())
                           if physical_span(p, self.source) and physical_span(expr, self.source)
                           and physical_span(expr, self.source)[0] <= physical_span(p, self.source)[0]
                           and physical_span(p, self.source)[1] <= physical_span(expr, self.source)[1])
                       for c in candidates):
                    continue
                edits = [self.replacement(c) for c in candidates]
                if not candidates or any(e is None for e in edits):
                    continue
                if any(a[0] < b[1] and b[0] < a[1] for i, a in enumerate(edits) for b in edits[i + 1:]):
                    continue
                before = self.value(expr)
                after = self.value(expr, frozenset(c['id'] for c in candidates))
                if not before or not after or not before.safe or not after.safe or after.warnings - before.warnings:
                    continue
                if bit_normal(before.term, target.bits) != bit_normal(after.term, target.bits):
                    continue
                groups.append(self.group('bounded_word_expression', edits, fn,
                                         cast_sites=[list(physical_span(c, self.source)) for c in candidates],
                                         destination_bits=target.bits, result_range=list(after.bounds)))
        return groups

    def retag_statement(self, statement, retags, names):
        """Render a plain declaration without reordering its initializers"""
        declarations = statement.get('inner', [])
        span = physical_span(statement, self.source)
        if not span or not declarations:
            return None
        first_loc = declarations[0].get('loc', {}).get('offset')
        if first_loc is None:
            return None
        prefix = self.data[span[0]:first_loc].decode('utf-8')
        match = re.fullmatch(r'(?P<qual>(?:const\s+|register\s+)*)(?P<type>\w+(?:\s+\w+)*?)(?P<space>\s+)', prefix)
        if not match:
            return None
        qualifiers = ' '.join(re.findall(r'\b(?:const|register|auto)\b', prefix))
        qualifiers = qualifiers + ' ' if qualifiers else ''
        chunks, previous_end = [], None
        for decl in declarations:
            part = physical_span(decl, self.source)
            loc = decl.get('loc', {}).get('offset')
            typ = retags.get(decl.get('id'), integer(decl.get('type')))
            if (decl.get('kind') != 'VarDecl' or not part or loc is None
                    or not typ or typ.bits not in (8, 16, 32)):
                return None
            if previous_end is not None and not re.fullmatch(rb'\s*,\s*', self.data[previous_end:loc]):
                return None
            spelling = names.get(('signed' if typ.signed else 'unsigned') + str(typ.bits), c_integer_name(typ))
            declarator = self.data[loc:part[1]].decode('utf-8')
            if decl['id'] in retags and decl.get('inner'):
                init = decl['inner'][-1]
                value = self.value(init)
                init_span = physical_span(init, self.source)
                if value and value.bounds[0] == value.bounds[1] and not in_bounds(value.bounds, typ):
                    if not init_span:
                        return None
                    relative, stop = init_span[0] - loc, init_span[1] - loc
                    declarator = declarator[:relative] + '(' + spelling + ')(' + declarator[relative:stop] + ')' + declarator[stop:]
            chunks.append(qualifiers + spelling + match['space'] + declarator)
            previous_end = part[1]
        return span[0], span[1], '; '.join(chunks) + ';'

    def assignment_value_discarded(self, node):
        chain = list(self.parents.get(node.get('id'), ()))
        if any(parent.get('kind') == 'StmtExpr' for parent in chain):
            return False
        while chain and chain[-1].get('kind') == 'ParenExpr':
            node = chain.pop()
        if not chain:
            return False
        parent = chain[-1]; kind = parent.get('kind')
        if kind == 'CompoundStmt':
            return True
        children = parent.get('inner', [])
        if kind == 'IfStmt':
            bodies = children[-2:] if parent.get('hasElse') else children[-1:]
        elif kind == 'ForStmt' and len(children) == 5:
            bodies = [children[0], children[3], children[4]]
        elif kind in ('WhileStmt', 'SwitchStmt', 'LabelStmt', 'CaseStmt', 'DefaultStmt'):
            bodies = children[-1:]
        elif kind == 'DoStmt':
            bodies = children[:1]
        else:
            return False
        return any(child.get('id') == node.get('id') for child in bodies)

    def signed_producer_view(self, fn, declaration, *, check_signed=False):
        """Move the signed word view to storage while preserving unsigned ring observers"""
        typ = integer(declaration.get('type'))
        if (typ != U32 and not (check_signed and typ == I32)) or self.source.suffix.lower() not in ('.c', '.h'):
            return None
        if re.search(r'\b(?:volatile|_Atomic)\b', declaration['type']['qualType']):
            return None
        identifier = declaration['id']; definitions = []
        if declaration.get('init'):
            definitions.append(declaration['inner'][-1])
        reads = []; compounds = []; seed = False
        for use in self.references.get(identifier, []):
            chain = list(self.parents[use['id']])
            while chain and (chain[-1].get('kind') == 'ParenExpr' or chain[-1].get('kind') == 'ImplicitCastExpr'
                    and chain[-1].get('castKind') == 'LValueToRValue'):chain.pop()
            parent = chain[-1] if chain else {}
            if (parent.get('kind') == 'BinaryOperator' and parent.get('opcode') == '='
                    and unwrap(parent['inner'][0]).get('id') == use['id']):
                if not self.assignment_value_discarded(parent):return None
                definitions.append(parent['inner'][1]);continue
            if (parent.get('kind') == 'CompoundAssignOperator'
                    and parent.get('opcode') in ('+=', '-=', '*=', '&=', '|=', '^=', '<<=', '>>=')
                    and unwrap(parent['inner'][0]).get('id') == use['id']):
                rhs = parent['inner'][1]; rhs_type = integer(rhs.get('type'))
                if (not self.assignment_value_discarded(parent) or not rhs_type or rhs_type.bits > 32
                        or any(n.get('referencedDecl', {}).get('id') == identifier for n, _ in walk(rhs))
                        or any(n.get('kind') not in {'DeclRefExpr','MemberExpr','ArraySubscriptExpr','IntegerLiteral',
                            'CharacterLiteral','ParenExpr','ImplicitCastExpr','CStyleCastExpr'} for n, _ in walk(rhs))):
                    return None
                compounds.append(parent);continue
            reads.append((use, chain))
        for expression in definitions:
            typ_value = integer(unwrap(expression).get('type'))
            recursive = any(n.get('referencedDecl', {}).get('id') == identifier for n, _ in walk(expression))
            if recursive:
                if typ_value != U32:return None
            elif typ_value == I32:seed = True
            else:return None
        if not definitions or not seed:return None
        edits = []; signed_observer = False
        spelling = re.sub(r'\b(?:const|volatile|restrict)\b', '', declaration['type']['qualType']).strip()
        unsigned_spelling = self.config.get('type_spellings', {}).get('unsigned32', 'unsigned int')
        for compound in compounds:
            span = physical_span(compound, self.source); lhs = physical_span(compound['inner'][0], self.source)
            rhs = physical_span(compound['inner'][1], self.source)
            if not span or not lhs or not rhs:return None
            name = self.data[slice(*lhs)].decode(); value = self.data[slice(*rhs)].decode()
            edits.append((compound, [*span, name + ' = (' + unsigned_spelling + ')' + name
                + ' ' + compound['opcode'][:-1] + ' (' + value + ')']))
        for use, chain in reads:
            operations = False; protected = False; endpoint = False
            while chain:
                parent = chain.pop(); kind = parent.get('kind')
                if kind == 'ParenExpr' or kind == 'ImplicitCastExpr' and parent.get('castKind') == 'LValueToRValue':
                    continue
                if kind in ('CStyleCastExpr', 'ImplicitCastExpr') and integer(parent.get('type')) == I32:
                    signed_observer = True; endpoint = True
                    if not operations and not protected and kind == 'CStyleCastExpr':
                        edit = self.replacement(parent)
                        if not edit:return None
                        edits.append((parent, edit))
                    break
                if kind in ('CStyleCastExpr', 'ImplicitCastExpr') and integer(parent.get('type')) == U32:
                    protected |= not operations
                    continue
                if (kind == 'BinaryOperator' and parent.get('opcode') in ('+', '-', '*', '&', '|', '^', '<<')
                        and integer(parent.get('type')) == U32):
                    if parent['opcode'] == '<<' and any(n.get('id') == use['id'] for n, _ in walk(parent['inner'][1])):
                        return None
                    operations = True;continue
                if kind == 'UnaryOperator' and parent.get('opcode') == '-' and integer(parent.get('type')) == U32:
                    operations = True;continue
                if (kind == 'BinaryOperator' and parent.get('opcode') == '=' and operations
                        and unwrap(parent['inner'][0]).get('referencedDecl', {}).get('id') == identifier
                        and self.assignment_value_discarded(parent)):
                    endpoint = True;break
                if kind == 'BinaryOperator' and parent.get('opcode') in ('==', '!=') and any(
                        unwrap(n).get('kind') == 'IntegerLiteral' and unwrap(n).get('value') == '0'
                        for n in parent.get('inner', [])):
                    endpoint = True;break
                return None
            if not endpoint:return None
            if operations and not protected:
                span = physical_span(use, self.source)
                if not span:return None
                text = self.data[slice(*span)].decode()
                edits.append((use, [*span, '(' + spelling + ')' + text]))
        return edits if signed_observer else None

    def type_groups(self):
        if not self.twos:
            return []
        groups = []
        names = self.config.get('type_spellings', {'signed32': 'int', 'unsigned32': 'unsigned int'})
        for fn in self.functions:
            for statement, parents in walk(fn):
                if statement.get('kind') != 'DeclStmt':
                    continue
                declarations = statement.get('inner', [])
                if not declarations or any(d.get('kind') != 'VarDecl' for d in declarations):
                    continue
                eligible = {}
                for decl in declarations:
                    typ = integer(decl.get('type'))
                    if (not typ or typ.bits not in (8, 16, 32)
                            or typ.bits != 32 and not self.config.get('narrow_local_signedness', False)
                            or decl.get('storageClass') in ('static', 'extern')):
                        continue
                    if decl.get('inner') and not integer(unwrap(decl['inner'][-1]).get('type')):
                        continue
                    target = Integer(typ.bits, not typ.signed)
                    casts, ok, reads = [], True, 0
                    for ref in self.references.get(decl['id'], []):
                        chain = list(self.parents[ref['id']])
                        parent = chain.pop() if chain else {}
                        while (parent.get('kind') == 'ParenExpr'
                               or parent.get('kind') == 'ImplicitCastExpr' and
                               (parent.get('castKind') == 'LValueToRValue'
                                or typ.bits < 32 and parent.get('castKind') == 'IntegralCast'
                                and integer(parent.get('type')) == I32)):
                            parent = chain.pop() if chain else {}
                        if parent.get('kind') == 'BinaryOperator' and parent.get('opcode') == '=' and unwrap(parent['inner'][0]).get('id') == ref['id']:
                            if (not integer(unwrap(parent['inner'][1]).get('type'))
                                    or typ.bits == 32 and not self.assignment_value_discarded(parent)
                                    or typ.bits < 32 and (not chain or chain[-1].get('kind') != 'CompoundStmt')):
                                ok = False
                                break
                            continue
                        if parent.get('kind') == 'BinaryOperator' and parent.get('opcode') in ('==', '!='):
                            operands = parent.get('inner', [])
                            if len(operands) == 2 and any(unwrap(n).get('kind') == 'IntegerLiteral'
                                    and unwrap(n).get('value') == '0' for n in operands):
                                continue
                        if parent.get('kind') in ('CStyleCastExpr', 'ImplicitCastExpr') and parent.get('castKind') == 'IntegralCast' and integer(parent.get('type')) == target:
                            reads += 1
                            if parent['kind'] == 'CStyleCastExpr':
                                edit = self.replacement(parent)
                                if not edit:
                                    ok = False
                                    break
                                casts.append((parent, edit))
                        else:
                            ok = False
                            break
                    if (ok and reads and casts and typ == I32
                            and self.signed_producer_view(fn, decl, check_signed=True) is not None):
                        continue
                    if not (ok and reads and casts):
                        if typ != U32:
                            continue
                        producer_edits = self.signed_producer_view(fn, decl)
                        if producer_edits is None:
                            continue
                        target = I32;casts = producer_edits
                    if physical_span(decl, self.source):
                        eligible[decl['id']] = (target, casts)
                if not eligible:
                    continue
                span = physical_span(statement, self.source)
                if not span:
                    continue
                if parents and parents[-1].get('kind') == 'ForStmt':
                    self.blocked['for_declaration_signedness'] += 1
                    continue
                declaration_edit = self.retag_statement(statement, {key: value[0] for key, value in eligible.items()}, names)
                if not declaration_edit:
                    continue
                edits = [declaration_edit] + [edit for _, casts in eligible.values() for _, edit in casts]
                if any(a[0] < b[1] and b[0] < a[1] for i, a in enumerate(edits) for b in edits[i + 1:]):
                    continue
                groups.append(self.group('narrow_local_signedness_from_all_reads' if any(integer(d.get('type')).bits < 32 for d in declarations if d['id'] in eligible) else 'local_signedness_from_all_reads', edits, fn,
                                         variables=[d['name'] for d in declarations if d['id'] in eligible],
                                         declaration_sites=[d['loc']['offset'] for d in declarations if d['id'] in eligible],
                                         identifier_sites=self.identifier_sites(fn, {d['name'] for d in declarations if d['id'] in eligible}),
                                         cast_sites=[list(physical_span(c, self.source)) for _, cs in eligible.values() for c, _ in cs]))
        return groups

    def identifier_sites(self, fn, names):
        span = physical_span(fn, self.source)
        previous, offsets = None, []
        for token in TOKEN.finditer(self.data[span[0]:span[1]].decode('latin1')):
            if token.lastgroup == 'comment':
                continue
            if token.lastgroup == 'identifier' and token.group() in names and previous not in ('.', '->'):
                offsets.append(span[0] + token.start())
            previous = token.group()
        return offsets

    def cbmc_emit(self, node, removed, variables, overrides=None, independent_reads=None):
        """Rebuild explicit C operations and recompute promoted types after an edit"""
        overrides = overrides or {}
        if independent_reads is None:
            descendants = [n for n, _ in walk(node)]
            independent_reads = any(n.get('kind') == 'CallExpr' for n in descendants)
            if independent_reads:
                if not (self.config.get('cbmc') or {}).get('opaque_straightline_calls', False):
                    raise ValueError('Calls require the explicit straight-line leaf contract')
                if any(n.get('kind') == 'ConditionalOperator' or
                       n.get('kind') == 'BinaryOperator' and n.get('opcode') in ('&&', '||')
                       for n in descendants):
                    raise ValueError('Call execution may depend on conditional evaluation')
        kind = node.get('kind')
        children = node.get('inner', [])
        if kind in TRANSPARENT and len(children) == 1:
            return self.cbmc_emit(children[0], removed, variables, overrides, independent_reads)
        typ = integer(node.get('type'))
        if not typ:
            raise ValueError('Noninteger or host-width expression')
        def emit(child):
            return self.cbmc_emit(child, removed, variables, overrides, independent_reads)
        if kind == 'CallExpr' and independent_reads:
            if any(child.get('id') in removed or
                   child.get('kind') == 'DeclRefExpr' and child.get('referencedDecl', {}).get('id') in overrides
                   for child, _ in walk(node)):
                raise ValueError('Changed call arguments require a separate callee contract')
            identity = ('call_result', node['id'])
            if identity not in variables:
                variables[identity] = ('input_%d' % len(variables), c_integer_name(typ))
            return variables[identity][0], typ, set()
        if kind == 'CStyleCastExpr' and len(children) == 1:
            value, source, warnings = emit(children[0])
            return (value, source, warnings) if node['id'] in removed else ('((%s)(%s))' % (c_integer_name(typ), value), typ, warnings)
        if kind in ('IntegerLiteral', 'CharacterLiteral'):
            return '((%s)%sULL)' % (c_integer_name(typ), node['value']), typ, set()
        if kind in ('DeclRefExpr', 'MemberExpr', 'ArraySubscriptExpr'):
            for child, _ in walk(node):
                if (child.get('kind') in ('CallExpr', 'CompoundAssignOperator', 'AtomicExpr')
                        or child.get('kind') == 'BinaryOperator' and child.get('opcode') == '='
                        or child.get('kind') == 'UnaryOperator' and child.get('opcode') in ('++', '--')
                        or re.search(r'\b(?:volatile|_Atomic)\b', child.get('type', {}).get('qualType', ''))
                        or child.get('kind') == 'MemberExpr' and self.declarations.get(child.get('referencedMemberDecl'), {}).get('isBitfield')):
                    raise ValueError('Side effect, volatile or bitfield input')
            decl_id = node.get('referencedDecl', {}).get('id')
            identity = ('declaration', decl_id) if kind == 'DeclRefExpr' and not independent_reads else ('read', node['id'])
            if identity not in variables:
                variables[identity] = ('input_%d' % len(variables), c_integer_name(typ))
            value = variables[identity][0]
            changed = overrides.get(decl_id) if kind == 'DeclRefExpr' else None
            if changed:
                return '((%s)(%s))' % (c_integer_name(changed), value), changed, set()
            return value, typ, set()
        if kind == 'UnaryOperator' and node.get('opcode') in ('+', '-', '~', '!'):
            value, operand, warnings = emit(children[0])
            return '(%s(%s))' % (node['opcode'], value), I32 if node['opcode'] == '!' else promote(operand), warnings
        if kind == 'BinaryOperator' and node.get('opcode') in RING | COMPARE | {'/', '%', '<<', '>>', '&&', '||'}:
            left, a, aw = emit(children[0])
            right, b, bw = emit(children[1])
            op = node['opcode']
            warnings = aw | bw
            if op in COMPARE and promote(a).signed != promote(b).signed:
                warnings.add(node['id'])
            result = I32 if op in COMPARE | {'&&', '||'} else promote(a) if op in ('<<', '>>') else usual(a, b)
            return '((%s) %s (%s))' % (left, op, right), result, warnings
        if kind == 'ConditionalOperator' and len(children) == 3:
            values = [emit(c) for c in children]
            return ('((%s) ? (%s) : (%s))' % tuple(v[0] for v in values), usual(values[1][1], values[2][1]),
                    set().union(*(v[2] for v in values)))
        raise ValueError('Unsupported expression ' + kind)

    def cbmc_root(self, node):
        root = node
        while True:
            parent, _ = self.context(root)
            if parent and (parent.get('kind') == 'CStyleCastExpr'
                           or parent.get('kind') == 'BinaryOperator' and parent.get('opcode') in RING | COMPARE | {'/', '%', '<<', '>>', '&&', '||'}
                           or parent.get('kind') == 'UnaryOperator' and parent.get('opcode') in ('+', '-', '~', '!')
                           or parent.get('kind') == 'ConditionalOperator'):
                root = parent
            else:
                return root

    def cbmc_groups(self, prior):
        """Delegate residual pure-expression decisions to CBMC over full input types"""
        from cbmc_integer import verify, solver_identity
        options = self.config.get('cbmc')
        self.cbmc_checks = []
        if not options or not self.twos or not options.get('expressions', True):
            return []
        covered = {tuple(site) for group in prior for site in group.get('cast_sites', [])}
        groups = []
        for fn in self.functions:
            for cast, _ in walk(fn):
                site = physical_span(cast, self.source)
                if cast.get('kind') != 'CStyleCastExpr' or integer(cast.get('type')) not in (I32, U32) or not site or site in covered:
                    continue
                edit = self.replacement(cast)
                source_type = integer(cast['inner'][0].get('type'))
                if not edit or not source_type or source_type.bits > 32:
                    continue
                root = self.cbmc_root(cast)
                scope = physical_span(root, self.source)
                observer = self.sink_type(root)
                # Comparison/logical roots always produce int even without a scalar sink
                if observer is None and (root.get('kind') == 'BinaryOperator' and root.get('opcode') in COMPARE | {'&&', '||'}
                                         or root.get('kind') == 'UnaryOperator' and root.get('opcode') == '!'):
                    observer = I32
                if not scope or not observer or observer.bits not in (8, 16, 32):
                    continue
                variables = {}
                try:
                    before, _, original_warnings = self.cbmc_emit(root, frozenset(), variables)
                    after, _, changed_warnings = self.cbmc_emit(root, frozenset({cast['id']}), variables)
                except ValueError:
                    continue
                if changed_warnings - original_warnings:
                    self.blocked['cbmc_native_warning_boundary'] += 1
                    continue
                changed = self.value(root, frozenset({cast['id']}))
                if changed and changed.bounds[0] == changed.bounds[1] and not in_bounds(changed.bounds, observer):
                    self.blocked['cbmc_constant_warning_boundary'] += 1
                    continue
                proof = verify(options['executable'], options['sha256'], options.get('timeout_seconds', 5),
                               tuple(variables.values()), before, after, c_integer_name(observer), solver_identity(options))
                self.cbmc_checks.append({'function': fn['name'], 'cast_site': list(site),
                                         'dependency_scope': list(scope), **proof})
                if proof['state'] == 'PROVED':
                    groups.append(self.group('cbmc_observer_equivalence', [edit], fn,
                                             cast_sites=[list(site)], dependency_scope=scope, proof=proof))
        return groups

    def cbmc_type_groups(self, prior):
        """Check every observer before changing a local fixed32 carrier domain"""
        from cbmc_integer import verify, solver_identity
        options = self.config.get('cbmc')
        self.cbmc_declarations = []
        if not options or not self.twos or not options.get('declaration_signedness', True):
            return []
        covered = {site for group in prior for site in group.get('declaration_sites', [])}
        native_names = {entry['symbol'] for entry in self.config.get('native_representation_functions', [])
                        if entry['source'].replace('\\', '/') == self.source.relative_to(Path(self.config['project_root'])).as_posix()}
        spellings = self.config.get('type_spellings', {'signed32': 'int', 'unsigned32': 'unsigned int'})
        groups = []
        for fn in self.functions:
            for statement, parents in walk(fn):
                declarations = statement.get('inner', [])
                if (statement.get('kind') != 'DeclStmt' or not declarations
                        or any(decl.get('kind') != 'VarDecl' for decl in declarations)
                        or len(declarations) != 1 and not options.get('shared_declarations', False)):
                    continue
                for decl in declarations:
                    old = integer(decl.get('type'))
                    location = decl.get('loc', {}).get('offset')
                    span = physical_span(statement, self.source)
                    if (old not in (I32, U32) or not span or location is None or location in covered and fn['name'] not in native_names
                            or decl.get('storageClass') in ('static', 'extern')
                            or parents and parents[-1].get('kind') == 'ForStmt'):
                        continue
                    target = U32 if old.signed else I32
                    new_name = spellings['unsigned32' if target == U32 else 'signed32']
                    if len(declarations) == 1:
                        prefix = self.data[span[0]:location].decode()
                        match = re.fullmatch(r'(?P<qual>(?:const\s+|register\s+)*)(?P<type>\w+(?:\s+\w+)*?)(?P<space>\s+)', prefix)
                        if not match:
                            continue
                        declaration_edit = (span[0], location, match['qual'] + new_name + match['space'])
                    else:
                        declaration_edit = self.retag_statement(statement, {decl['id']: target}, spellings)
                        if not declaration_edit:
                            continue
                    def valid_write(value):
                        source = integer(unwrap(value).get('type'))
                        known = self.value(value)
                        return (source is not None and source.bits <= 32
                                and not (known and known.bounds[0] == known.bounds[1] and not in_bounds(known.bounds, target)))
                    if decl.get('inner') and not valid_write(decl['inner'][-1]):
                        continue
                    roots, casts, ok = {}, {}, True
                    refs = self.references.get(decl['id'], [])
                    for ref in refs:
                        parent, selected = self.context(ref)
                        if parent and parent.get('kind') == 'BinaryOperator' and parent.get('opcode') == '=' and parent['inner'][0].get('id') == selected.get('id'):
                            outer, _ = self.context(parent)
                            if not outer or outer.get('kind') != 'CompoundStmt' or not valid_write(parent['inner'][1]):
                                ok = False
                                break
                            continue
                        if any(p.get('id') == decl['id'] for p in self.parents[ref['id']]):
                            ok = False
                            break
                        if parent and parent.get('kind') == 'CStyleCastExpr' and integer(parent.get('type')) == target:
                            edit = self.replacement(parent)
                            if not edit:
                                ok = False
                                break
                            casts[parent['id']] = (parent, edit)
                        chain = list(self.parents[ref['id']])
                        view = chain.pop() if chain else {}
                        while view.get('kind') == 'ParenExpr' or view.get('kind') == 'ImplicitCastExpr' and view.get('castKind') == 'LValueToRValue':
                            view = chain.pop() if chain else {}
                        if (view.get('kind') in ('CStyleCastExpr', 'ImplicitCastExpr')
                                and view.get('castKind') == 'IntegralCast' and integer(view.get('type')) == target):
                            if not physical_span(view, self.source):
                                ok = False
                                break
                            roots[view['id']] = (view, c_integer_name(target), False)
                            continue
                        root = self.cbmc_root(ref)
                        context, selected = self.context(root)
                        observer = self.sink_type(root)
                        boolean = context and context.get('kind') in ('IfStmt', 'WhileStmt', 'DoStmt')
                        index = (context and context.get('kind') == 'ArraySubscriptExpr'
                                 and len(context.get('inner', [])) == 2 and context['inner'][1].get('id') == selected.get('id')
                                 and integer(root.get('type')) and integer(root.get('type')).bits <= 32)
                        if not physical_span(root, self.source) or not (observer in (I32, U32) or boolean or index):
                            ok = False
                            break
                        roots[root['id']] = (root, 'int' if boolean else 'long long' if index else c_integer_name(observer), boolean)
                    if not ok or not casts or not roots:
                        continue
                    if any(declaration_edit[0] < edit[1] and edit[0] < declaration_edit[1] for _, edit in casts.values()):
                        continue
                    proofs = []
                    removed = frozenset(casts)
                    for root, observer, boolean in roots.values():
                        variables = {}
                        try:
                            before, _, warnings = self.cbmc_emit(root, frozenset(), variables)
                            after, _, changed_warnings = self.cbmc_emit(root, removed, variables, {decl['id']: target})
                        except ValueError:
                            ok = False
                            break
                        if changed_warnings - warnings:
                            ok = False
                            break
                        if boolean:
                            before, after = '!!(%s)' % before, '!!(%s)' % after
                        proof = verify(options['executable'], options['sha256'], options.get('timeout_seconds', 5),
                                       tuple(variables.values()), before, after, observer, solver_identity(options))
                        proofs.append({'observer_range': list(physical_span(root, self.source)), **proof})
                        if proof['state'] != 'PROVED':
                            ok = False
                            break
                    self.cbmc_declarations.append({'function': fn['name'], 'variable': decl['name'],
                                                   'declaration_site': location, 'state': 'PROVED' if ok else 'REJECTED_OR_UNRESOLVED',
                                                   'observer_proofs': proofs})
                    if ok:
                        edits = [declaration_edit] + [edit for _, edit in casts.values()]
                        groups.append(self.group('cbmc_local_carrier_domain', edits, fn,
                                                 variables=[decl['name']], declaration_sites=[location],
                                                 identifier_sites=self.identifier_sites(fn, {decl['name']}),
                                                 cast_sites=[list(physical_span(c, self.source)) for c, _ in casts.values()],
                                                 dependency_scope=physical_span(fn, self.source), observer_proofs=proofs,
                                                 contract='Integer-only plain writes preserve low32 bits;all bound read observers proved over full declared domains'))
        return groups

    def cbmc_cost_groups(self):
        """Choose a carrier domain only when preserving old read views saves casts"""
        from cbmc_integer import verify, solver_identity
        options = self.config.get('cbmc')
        self.cbmc_costs = []
        if not options or not self.twos or not options.get('restore_views', False):
            return []
        spellings = self.config.get('type_spellings', {'signed32': 'int', 'unsigned32': 'unsigned int'})
        groups = []
        for fn in self.functions:
            for statement, parents in walk(fn):
                ds = statement.get('inner', [])
                if statement.get('kind') != 'DeclStmt' or len(ds) != 1 or ds[0].get('kind') != 'VarDecl':
                    continue
                decl = ds[0]
                old = integer(decl.get('type'))
                loc = decl.get('loc', {}).get('offset')
                span = physical_span(statement, self.source)
                if (old not in (I32, U32) or not span or loc is None or decl.get('storageClass') in ('static', 'extern')
                        or parents and parents[-1].get('kind') == 'ForStmt'):
                    continue
                target = U32 if old == I32 else I32
                match = re.fullmatch(r'(?P<qual>(?:const\s+|register\s+)*)(?P<type>\w+(?:\s+\w+)*?)(?P<space>\s+)', self.data[span[0]:loc].decode())
                if not match:
                    continue
                def valid_write(value):
                    source = integer(unwrap(value).get('type'))
                    known = self.value(value)
                    return source and source.bits <= 32 and not (known and known.bounds[0] == known.bounds[1] and not in_bounds(known.bounds, target))
                if decl.get('inner') and not valid_write(decl['inner'][-1]):
                    continue
                proofs, casts, raw, ok = [], {}, [], True
                changed_value = '((%s)input_0)' % c_integer_name(target)
                def prove(before, after, observer, where):
                    proof = verify(options['executable'], options['sha256'], options.get('timeout_seconds', 5),
                                   (('input_0', c_integer_name(old)),), before, after, observer, solver_identity(options))
                    proofs.append({'observer_range': list(where), **proof})
                    return proof['state'] == 'PROVED'
                for ref in self.references.get(decl['id'], []):
                    where = physical_span(ref, self.source)
                    parent, selected = self.context(ref)
                    if not where or any(p.get('id') == decl['id'] or p.get('kind') in ('GenericSelectionExpr', 'GCCAsmStmt', 'MSAsmStmt', 'UnaryExprOrTypeTraitExpr') for p in self.parents[ref['id']]):
                        ok = False
                        break
                    if parent and parent.get('kind') == 'BinaryOperator' and parent.get('opcode') == '=' and parent['inner'][0].get('id') == selected.get('id'):
                        outer, _ = self.context(parent)
                        if not outer or outer.get('kind') != 'CompoundStmt' or not valid_write(parent['inner'][1]):
                            ok = False
                            break
                        continue
                    chain, read = list(self.parents[ref['id']]), False
                    view = chain.pop() if chain else {}
                    while view.get('kind') == 'ParenExpr' or view.get('kind') == 'ImplicitCastExpr' and view.get('castKind') == 'LValueToRValue':
                        read |= view.get('castKind') == 'LValueToRValue'
                        view = chain.pop() if chain else {}
                    if not read:
                        ok = False
                        break
                    conversion = integer(view.get('type')) if view.get('kind') == 'CStyleCastExpr' or view.get('kind') == 'ImplicitCastExpr' and view.get('castKind') == 'IntegralCast' else None
                    if conversion:
                        ctype = c_integer_name(conversion)
                        if prove('((%s)input_0)' % ctype, '((%s)(%s))' % (ctype, changed_value), ctype, where):
                            if view.get('kind') == 'CStyleCastExpr' and conversion == target:
                                edit = self.replacement(view)
                                if not edit:
                                    ok = False
                                    break
                                casts[view['id']] = (view, edit)
                            continue
                    sink = self.sink_type(ref)
                    if sink and prove('input_0', changed_value, c_integer_name(sink), where):
                        continue
                    if parent and (parent.get('kind') in ('IfStmt', 'WhileStmt', 'DoStmt')
                                   or parent.get('kind') == 'UnaryOperator' and parent.get('opcode') == '!'
                                   or parent.get('kind') == 'BinaryOperator' and parent.get('opcode') in ('&&', '||')):
                        if prove('!!input_0', '!!(%s)' % changed_value, 'int', where):
                            continue
                    raw.append(ref)
                if not ok or not casts:
                    continue
                # Whole-expression proofs can avoid unnecessary old-domain views
                approved = []
                roots = {self.cbmc_root(ref)['id']: self.cbmc_root(ref) for ref in raw}
                for root in roots.values():
                    observer = self.sink_type(root)
                    context, _ = self.context(root)
                    boolean = context and context.get('kind') in ('IfStmt', 'WhileStmt', 'DoStmt')
                    where = physical_span(root, self.source)
                    if not where or not (observer or boolean):
                        continue
                    variables = {}
                    try:
                        before, _, warnings = self.cbmc_emit(root, frozenset(), variables)
                        after, _, changed_warnings = self.cbmc_emit(root, frozenset(casts), variables, {decl['id']: target})
                    except ValueError:
                        continue
                    if changed_warnings - warnings:
                        continue
                    if boolean:
                        before, after, observer = '!!(%s)' % before, '!!(%s)' % after, I32
                    proof = verify(options['executable'], options['sha256'], options.get('timeout_seconds', 5),
                                   tuple(variables.values()), before, after, c_integer_name(observer), solver_identity(options))
                    proofs.append({'observer_range': list(where), **proof})
                    if proof['state'] == 'PROVED':
                        approved.append(where)
                restorations = [ref for ref in raw if not any(a <= physical_span(ref, self.source)[0] < b for a, b in approved)]
                if len(casts) <= len(restorations):
                    self.cbmc_costs.append({'function': fn['name'], 'variable': decl['name'], 'state': 'NO_NET_CAST_REDUCTION'})
                    continue
                if restorations and not prove('input_0', '((%s)(%s))' % (c_integer_name(old), changed_value), c_integer_name(old), physical_span(restorations[0], self.source)):
                    continue
                new_name = spellings['unsigned32' if target == U32 else 'signed32']
                old_name = spellings['unsigned32' if old == U32 else 'signed32']
                edits = [(span[0], loc, match['qual'] + new_name + match['space'])] + [edit for _, edit in casts.values()]
                inserted = []
                for ref in restorations:
                    a, b = physical_span(ref, self.source)
                    edits.append((a, b, '(' + old_name + ')' + self.data[a:b].decode()))
                    inserted.append({'edit_start': a, 'relative_cast_offset': 0, 'target': old_name,
                                     'role': 'Preserve old numeric read type/value after carrier-domain change'})
                accepted = [p for p in proofs if p['state'] == 'PROVED']
                groups.append(self.group('cbmc_local_carrier_views', edits, fn, variables=[decl['name']],
                                         declaration_sites=[loc], identifier_sites=self.identifier_sites(fn, {decl['name']}),
                                         cast_sites=[list(physical_span(c, self.source)) for c, _ in casts.values()],
                                         inserted_casts=inserted, net_cast_reduction=len(casts)-len(inserted),
                                         dependency_scope=physical_span(fn, self.source), observer_proofs=accepted,
                                         contract='Integer-only plain writes;exact typed read interfaces or proved complete observers;strict net cast reduction'))
                self.cbmc_costs.append({'function': fn['name'], 'variable': decl['name'], 'state': 'PROVED_NET_REDUCTION',
                                        'removed': len(casts), 'inserted': len(inserted), 'observer_proofs': proofs})
        return groups

    def atomic_parentheses_groups(self):
        """Remove atom-only grouping in explicitly selected stable functions"""
        selected = self.config.get('atomic_parentheses_functions', {})
        root = Path(self.config.get('project_root', self.source.parent))
        names = selected.get(self.source.relative_to(root).as_posix(), [])
        groups, known = [], []
        atoms = {'DeclRefExpr', 'MemberExpr', 'IntegerLiteral', 'CharacterLiteral', 'CallExpr', 'ArraySubscriptExpr'}
        for fn in self.functions:
            if fn['name'] not in names:
                continue
            for node, _ in walk(fn):
                if node.get('kind') != 'ParenExpr' or len(node.get('inner', [])) != 1:
                    continue
                span = physical_span(node, self.source)
                if not span:
                    continue
                known.append(list(span))
                operand = unwrap(node['inner'][0])
                inner = physical_span(operand, self.source)
                if operand.get('kind') not in atoms or not inner:
                    continue
                parent, child = self.context(node)
                if parent and (parent.get('kind') == 'UnaryExprOrTypeTraitExpr' or
                               parent.get('kind') == 'CallExpr' and parent['inner'][0].get('id') == child.get('id')):
                    continue
                before = self.data[span[0]:span[1]]
                if b'/*' in before or b'//' in before:
                    continue
                text = self.data[inner[0]:inner[1]]
                word = lambda byte: bool(byte and re.match(rb'[A-Za-z_0-9]', byte))
                if word(self.data[max(0, span[0] - 1):span[0]]) and word(text[:1]):
                    text = b' ' + text
                if word(text[-1:]) and word(self.data[span[1]:span[1] + 1]):
                    text += b' '
                groups.append(self.group('atomic_parentheses', [(span[0], span[1], text.decode())], fn,
                                         cast_sites=[], parenthesis_sites=[list(span)]))
        return groups, known

    def analyze(self):
        groups = self.low_word_multiply_groups() + self.type_groups() + self.common_word_groups() + self.bounded_groups() + self.cast_groups()
        domains = self.cbmc_type_groups(groups)
        native_names = {entry['symbol'] for entry in self.config.get('native_representation_functions', [])
                        if entry['source'].replace('\\', '/') == self.source.relative_to(Path(self.config['project_root'])).as_posix()}
        native_proved = {g['function'] for g in domains if g['function'] in native_names}
        groups = [g for g in groups if g['function'] not in native_proved] + domains
        groups = self.cbmc_cost_groups() + groups
        groups += self.cbmc_groups(groups)
        parentheses, known_parentheses = self.atomic_parentheses_groups()
        groups += parentheses
        if self.config.get('enabled_rules') is not None:
            groups = [g for g in groups if g['rule'] in self.config['enabled_rules']]
        owned = {f['id'] for f in self.functions}
        # A macro initializer does not erase a directly spelled declaration
        locals_ = []
        for node in self.declarations.values():
            if node.get('kind') != 'VarDecl' or not any(p.get('id') in owned for p in self.parents.get(node['id'], ())):
                continue
            loc = node.get('loc', {})
            offset = loc.get('offset')
            if offset is None or 'includedFrom' in loc or ('file' in loc and Path(loc['file']).resolve() != self.source.resolve()):
                continue
            name = node.get('name', '').encode()
            if name and self.data[offset:offset + len(name)] == name:
                locals_.append(node)
        remaining = []
        for fn in self.functions:
            for node, _ in walk(fn):
                if node.get('kind') != 'CStyleCastExpr':
                    continue
                span = physical_span(node, self.source)
                if span:
                    self.known.add(span)
                if not integer(node.get('type')):
                    continue
                context, _ = self.context(node)
                operands = context.get('inner', []) if context and context.get('kind') == 'BinaryOperator' else []
                operand_types = [integer(n.get('type')) for n in operands]
                domain = None
                if len(operand_types) == 2:
                    domain = promote(operand_types[0]) if context.get('opcode') in ('<<', '>>') else usual(*operand_types)
                remaining.append({'function': fn['name'], 'range': span, 'target': node.get('type'),
                                  'operand': node.get('inner', [{}])[0].get('type'),
                                  'expression': self.data[span[0]:span[1]].decode('utf-8') if span else None,
                                  'context': context.get('kind') if context else None,
                                  'operator': context.get('opcode') if context else None,
                                  'context_operand_types': [n.get('type') for n in operands],
                                  'context_integer_domain': domain.__dict__ if domain else None,
                                  'printf_binding': self.printf_context(node),
                                  'reason': 'macro_or_header_boundary' if not span else 'requires_numeric_or_owner_contract'})
        return {'groups': groups, 'known_casts': [list(s) for s in self.known], 'known_parentheses': known_parentheses,
                'range_graph': self.range_graph(),
                'known_declarations': [n['loc']['offset'] for n in self.declarations.values()
                                       if n.get('kind') in ('VarDecl', 'ParmVarDecl') and physical_span(n, self.source)
                                       and 'offset' in n.get('loc', {})
                                       and any(p.get('id') in owned for p in self.parents.get(n['id'], ()))],
                'known_identifiers': [n.get('loc', {}).get('offset') for n in self.declarations.values()
                                      if physical_span(n, self.source) and 'offset' in n.get('loc', {})]
                                     + [physical_span(n, self.source)[0] for n in self.nodes.values()
                                        if n.get('kind') == 'DeclRefExpr' and physical_span(n, self.source)],
                'blocked': dict(self.blocked), 'cbmc_checks': self.cbmc_checks, 'cbmc_declarations': self.cbmc_declarations, 'cbmc_costs': self.cbmc_costs,
                'remaining_casts': remaining,
                'locals': [{'name': n.get('name'), 'type': n.get('type'), 'offset': n.get('loc', {}).get('offset'),
                            'function': next(p['name'] for p in reversed(self.parents[n['id']]) if p.get('id') in owned),
                            'reads': len(self.references.get(n['id'], [])), 'range': self.local_ranges.get(n['id']),
                            'uses': [self.describe_use(r) for r in self.references.get(n['id'], [])]}
                           for n in locals_]}

    def range_graph(self):
        definitions, calls, escaped = [], [], set()
        for fn in self.functions:
            key = self.function_key(fn)
            params = [n for n in fn.get('inner', []) if n.get('kind') == 'ParmVarDecl']
            indices = {p['id']: i for i, p in enumerate(params) if not self.mutated(p)}
            types = [integer(p.get('type')) for p in params]
            definitions.append({'key': key, 'parameters': [[t.bits, t.signed] if t else None for t in types]})
            if any(n.get('kind') in ('DLLExportAttr', 'UsedAttr', 'RetainAttr') for n in fn.get('inner', [])):
                escaped.add(key)
            for node, _ in walk(fn):
                if node.get('kind') == 'DeclRefExpr' and node.get('referencedDecl', {}).get('kind') == 'FunctionDecl':
                    context, _ = self.context(node)
                    if not context or context.get('kind') != 'CallExpr' or unwrap(context['inner'][0]).get('id') != node['id']:
                        decl = self.declarations.get(node['referencedDecl']['id'])
                        if decl:
                            escaped.add(self.function_key(decl))
                if node.get('kind') != 'CallExpr' or not node.get('inner'):
                    continue
                ref = unwrap(node['inner'][0]).get('referencedDecl', {})
                decl = self.declarations.get(ref.get('id'))
                if not decl or decl.get('kind') != 'FunctionDecl':
                    continue
                args = []
                for arg in node['inner'][1:]:
                    expr = unwrap(arg)
                    value = self.value(arg)
                    identity = expr.get('referencedDecl', {}).get('id')
                    if expr.get('kind') == 'DeclRefExpr' and identity in indices:
                        args.append({'parameter': indices[identity]})
                    elif value and value.safe:
                        args.append({'range': list(value.bounds)})
                    else:
                        args.append(None)
                calls.append({'caller': key, 'callee': self.function_key(decl), 'arguments': args})
        # Include function addresses in global dispatch tables and initializers
        for node in self.nodes.values():
            if node.get('kind') != 'DeclRefExpr' or node.get('referencedDecl', {}).get('kind') != 'FunctionDecl':
                continue
            context, _ = self.context(node)
            if not context or context.get('kind') != 'CallExpr' or unwrap(context['inner'][0]).get('id') != node['id']:
                decl = self.declarations.get(node['referencedDecl']['id'])
                if decl:
                    escaped.add(self.function_key(decl))
        return {'functions': definitions, 'calls': calls, 'escaped': sorted(escaped),
                'global_fields': self.global_field_graph()}

    def global_field_key(self, node):
        if node.get('kind') != 'MemberExpr' or not node.get('inner'):
            return None
        base = unwrap(node['inner'][0])
        if base.get('kind') != 'DeclRefExpr':
            return None
        identity = base.get('referencedDecl', {}).get('id')
        decl = self.declarations.get(identity, {})
        if decl.get('kind') != 'VarDecl' or decl.get('storageClass') == 'static':
            return None
        if any(p.get('kind') == 'FunctionDecl' for p in self.parents.get(identity, ())):
            return None
        return decl['name'] + '.' + node['name']

    def global_field_graph(self):
        """Inventory direct global field writes and veto unknown aggregate aliases"""
        contracts = self.config.get('global_field_contracts', {})
        keys = set(contracts.get('fields', {}))
        if not keys:
            return {'observations': [], 'escapes': [], 'known_roots': []}
        roots = {key.split('.')[0] for key in keys}
        observations, escapes, known_roots = [], [], []
        for node, _ in walk(self.tree):
            if node.get('kind') == 'VarDecl' and node.get('name') in roots and node.get('init'):
                escapes.append({'root': node['name'], 'kind': 'explicit_aggregate_initializer'})
            if node.get('kind') == 'DeclRefExpr' and node.get('referencedDecl', {}).get('name') in roots:
                where = node.get('range', {}).get('begin', {})
                spelling = where.get('spellingLoc', {})
                if where.get('expansionLoc', {}).get('isMacroArgExpansion') and 'offset' in spelling:
                    if 'includedFrom' not in spelling and ('file' not in spelling or Path(spelling['file']).resolve() == self.source.resolve()):
                        offset = spelling['offset']
                        name = node['referencedDecl']['name'].encode()
                        if self.data[offset:offset + len(name)] == name:
                            known_roots.append(offset)
                parent, _ = self.context(node)
                if not parent or parent.get('kind') != 'MemberExpr' or self.global_field_key(parent) is None:
                    escapes.append({'root': node['referencedDecl']['name'], 'kind': 'aggregate_or_shadowed_root_use'})
                else:
                    context, _ = self.context(parent)
                    if context and context.get('kind') == 'UnaryOperator' and context.get('opcode') == '&':
                        escapes.append({'root': node['referencedDecl']['name'], 'kind': 'direct_field_address_escape'})
            key = self.global_field_key(node)
            if key not in keys:
                continue
            parent, _ = self.context(node)
            fn = next((p for p in reversed(self.parents.get(node['id'], ())) if p.get('kind') == 'FunctionDecl'), {})
            item = {'field': key, 'source': self.source.as_posix(), 'function': self.function_key(fn) if fn else None,
                    'type': node.get('type'), 'site': physical_span(node, self.source), 'access': 'read'}
            if parent and parent.get('kind') == 'UnaryOperator' and parent.get('opcode') == '&':
                item['access'] = 'escape'
            elif parent and ((parent.get('kind') == 'UnaryOperator' and parent.get('opcode') in ('++', '--')) or
                             parent.get('kind') == 'CompoundAssignOperator' and unwrap(parent['inner'][0]).get('id') == node['id']):
                item['access'] = 'unknown_write'
            elif parent and parent.get('kind') == 'BinaryOperator' and parent.get('opcode') == '=' and unwrap(parent['inner'][0]).get('id') == node['id']:
                item['access'] = 'write'
                value = unwrap(parent['inner'][1])
                parameters = [p for p in fn.get('inner', []) if p.get('kind') == 'ParmVarDecl']
                item['parameter'] = next((i for i, p in enumerate(parameters) if value.get('kind') == 'DeclRefExpr' and value.get('referencedDecl', {}).get('id') == p['id']), None)
            observations.append(item)
        return {'observations': observations, 'escapes': escapes, 'known_roots': known_roots}

    def describe_use(self, ref):
        context, _ = self.context(ref)
        span = physical_span(context, self.source) if context else None
        return {'offset': physical_span(ref, self.source), 'context': context.get('kind') if context else None,
                'operator': context.get('opcode') if context else None,
                'expression': self.data[span[0]:span[1]].decode('utf-8')[:240] if span else None}


def load_ast(source, command, config):
    run = subprocess.run(command + ['-fsyntax-only', '-Xclang', '-ast-dump=json', str(source)],
                         capture_output=True, timeout=config.get('timeout_seconds', 90))
    if run.returncode:
        raise RuntimeError(run.stderr.decode('utf-8', errors='replace')[-8000:])
    return json.loads(run.stdout)


def parse_source(source, command, config, analyzer_class=Analyzer, tree=None):
    tree = load_ast(source, command, config) if tree is None else tree
    if config.get('low_word_multiply'):
        macros = subprocess.run(command + ['-E', '-dM', str(source)], capture_output=True,
                                timeout=config.get('timeout_seconds', 90))
        if macros.returncode:
            raise RuntimeError(macros.stderr.decode('utf-8', errors='replace')[-4000:])
        expected = tuple(m.group() for m in TOKEN.finditer(LOW_WORD_MULTIPLY_DEFINITION))
        visible = any(tuple(m.group() for m in TOKEN.finditer(line)) == expected
                      for line in macros.stdout.decode('utf-8').splitlines()
                      if line.startswith('#define mul_lo('))
        config = dict(config, visible_low_word_multiply=visible)
    analyzer = analyzer_class(tree, source.read_bytes(), source, config)
    result = analyzer.analyze()
    if config.get('clang_tidy'):
        groups, count = tidy_groups(source, command, config, analyzer)
        result['groups'].extend(groups)
        result['clang_tidy'] = {'check': 'readability-redundant-casting', 'diagnostics': count,
                                'accepted_physical_groups': len(groups)}
    if config.get('enabled_rules') is not None:
        result['groups'] = [g for g in result['groups'] if g['rule'] in config['enabled_rules']]
    return result


def tidy_groups(source, command, config, analyzer):
    import yaml
    with tempfile.TemporaryDirectory(prefix='xport-integer-tidy-') as directory:
        fixes = Path(directory) / 'fixes.yaml'
        options = {'CheckOptions': {'readability-redundant-casting.IgnoreMacros': 'true',
                                   'readability-redundant-casting.IgnoreTypeAliases': 'true'}}
        args = [config['clang_tidy'], str(source), '--checks=-*,readability-redundant-casting', '--quiet',
                '--config=' + json.dumps(options), '--export-fixes=' + str(fixes), '--'] + command[1:]
        run = subprocess.run(args, capture_output=True, timeout=config.get('timeout_seconds', 90))
        if run.returncode:
            raise RuntimeError('clang-tidy: ' + run.stderr.decode(errors='replace')[-4000:])
        diagnostics = yaml.safe_load(fixes.read_text(encoding='utf-8')).get('Diagnostics', []) if fixes.is_file() else []
    casts = {}
    for fn in analyzer.functions:
        for node, _ in walk(fn):
            if node.get('kind') == 'CStyleCastExpr':
                span = physical_span(node, source)
                if span:
                    casts[span[0]] = (fn, node, span)
    groups = []
    for diagnostic in diagnostics:
        if diagnostic.get('DiagnosticName') != 'readability-redundant-casting':
            continue
        message = diagnostic.get('DiagnosticMessage', {})
        replacements = message.get('Replacements', [])
        if len(replacements) != 1:
            continue
        fix = replacements[0]
        if Path(fix['FilePath']).resolve() != source.resolve() or fix['ReplacementText'] != '':
            continue
        offset, length = fix['Offset'], fix['Length']
        if offset not in casts:
            continue
        fn, node, span = casts[offset]
        operand = physical_span(node.get('inner', [{}])[0], source)
        # Import prefix-only identity fixes, never headers or opaque macros
        if not operand or offset + length > operand[0] or b'/*' in analyzer.data[offset:offset + length]:
            continue
        groups.append(analyzer.group('clang_tidy_identity_cast', [(offset, offset + length, '')], fn,
                                     cast_sites=[list(span)], integer=integer(node.get('type')) is not None,
                                     diagnostic=message.get('Message')))
    return groups, len(diagnostics)


def choose(profiles):
    occurrences = defaultdict(set)
    parentheses = defaultdict(set)
    declarations = defaultdict(set)
    proposals = defaultdict(dict)
    known_identifiers = set().union(*(set(r.get('known_identifiers', [])) for r in profiles.values()))
    for name, result in profiles.items():
        for span in result['known_casts']:
            occurrences[tuple(span)].add(name)
        for span in result.get('known_parentheses', []):
            parentheses[tuple(span)].add(name)
        for offset in result['known_declarations']:
            declarations[offset].add(name)
        for group in result['groups']:
            key = json.dumps([group['rule'], group['edits']], sort_keys=True)
            proposals[key][name] = group
    selected, occupied, dependencies = [], [], []
    for grouped in proposals.values():
        group = next(iter(grouped.values()))
        required = set().union(*(occurrences[tuple(s)] for s in group['cast_sites']))
        required |= set().union(*(parentheses[tuple(s)] for s in group.get('parenthesis_sites', [])))
        required |= set().union(*(declarations[s] for s in group.get('declaration_sites', [])))
        if not required.issubset(grouped):
            continue
        if any(offset not in known_identifiers for offset in group.get('identifier_sites', [])):
            continue
        spans = [(a, b) for a, b, _ in group['edits']]
        scope = group.get('dependency_scope')
        if (any(a < d and c < b for a, b in spans for c, d in occupied + dependencies)
                or scope and any(scope[0] < d and c < scope[1] for c, d in occupied)):
            continue
        selected.append(group)
        occupied.extend(spans)
        if scope:
            dependencies.append(scope)
    return selected


def apply_edits(data, groups):
    edits = [e for g in groups for e in g['edits']]
    for start, end, text in sorted(edits, key=lambda edit:(edit[0],edit[1],edit[2]), reverse=True):
        data = data[:start] + text.encode('utf-8') + data[end:]
    return data


def infer_parameter_ranges(graphs):
    signatures, calls, escaped = {}, defaultdict(list), set()
    for graph in graphs:
        escaped.update(graph['escaped'])
        for fn in graph['functions']:
            key, params = fn['key'], fn['parameters']
            if key in signatures and signatures[key] != params:
                escaped.add(key)
            signatures[key] = params
        for call in graph['calls']:
            calls[call['callee']].append(call)
    full = {key: [list(Integer(*t).bounds) if t else None for t in params] for key, params in signatures.items()}
    result = {key: list(bounds) for key, bounds in full.items()}
    iterations = 0
    for _ in range(64):
        iterations += 1
        updated = {}
        for key, params in signatures.items():
            if key in escaped or not calls[key]:
                updated[key] = full[key]
                continue
            bounds = []
            for idx, typ in enumerate(params):
                if not typ:
                    bounds.append(None)
                    continue
                target = Integer(*typ)
                lo, hi = target.bounds[1], target.bounds[0]
                for call in calls[key]:
                    arg = call['arguments'][idx] if idx < len(call['arguments']) else None
                    value = None
                    if arg and 'parameter' in arg:
                        parent = result.get(call['caller'], [])
                        if arg['parameter'] < len(parent):
                            value = parent[arg['parameter']]
                    elif arg:
                        value = arg.get('range')
                    if value is None:
                        value = target.bounds
                    if not in_bounds(value, target):
                        if value[0] == value[1]:
                            n = value[0] % (1 << target.bits)
                            if target.signed and n >= 1 << (target.bits - 1):
                                n -= 1 << target.bits
                            value = (n, n)
                        else:
                            value = target.bounds
                    lo, hi = min(lo, value[0]), max(hi, value[1])
                bounds.append([lo, hi])
            updated[key] = bounds
        if updated == result:
            break
        result = updated
    return {key: value for key, value in result.items() if value != full[key]}, iterations


def unparsed_call_targets(graphs, units):
    keys = {fn['key'] for graph in graphs for fn in graph['functions']}
    by_name = defaultdict(set)
    for key in keys:
        by_name[key.rsplit('::', 1)[-1]].add(key)
    unknown = set()
    for unit in units:
        tokens = [t for t in TOKEN.finditer(unit['data'].decode('latin1')) if t.lastgroup != 'comment']
        for idx, token in enumerate(tokens[:-1]):
            if token.lastgroup != 'identifier' or tokens[idx + 1].group() != '(':
                continue
            if idx and tokens[idx - 1].group() in ('.', '->'):
                continue
            if token.start() in unit['known']:
                continue
            for key in by_name.get(token.group(), []):
                if '::' not in key or key.split('::', 1)[0] == unit['source']:
                    unknown.add(key)
    return unknown


def validate_global_field_contracts(project, option, graphs, unparsed=(), known=None):
    """Bind reviewed resource domains to a complete direct writer/caller inventory"""
    from source_index import functions
    path = Path(option['report'])
    if digest(path.read_bytes()) != option['sha256']:
        raise RuntimeError('Global field input contract changed')
    contract = json.loads(path.read_text())
    if option['fields'] != contract['fields'] or contract.get('schema') != 1:
        raise ValueError('Global field contract schema or fields disagree')
    if known is not None:
        roots = {key.split('.')[0] for key in contract['fields']}
        approved = defaultdict(list)
        for entry in contract.get('header_declarations', []):
            header = (project / entry['source']).resolve()
            data = header.read_bytes()
            spelling = entry['text'].encode()
            if data.count(spelling) != 1:
                raise ValueError('Reviewed root header declaration changed')
            start = data.index(spelling)
            approved[header].append((start, start + len(spelling)))
        for source in (project / 'src').rglob('*'):
            if source.suffix not in ('.c', '.h'):
                continue
            for token in TOKEN.finditer(source.read_bytes().decode('latin1')):
                if token.lastgroup != 'identifier' or token.group() not in roots:
                    continue
                if token.start() in known.get(source.resolve(), set()):
                    continue
                if any(a <= token.start() < b for a, b in approved[source.resolve()]):
                    continue
                raise ValueError('Unparsed global root use: ' + str(source) + ':' + str(token.start()))
    for entry in contract['inputs']:
        if digest((project / entry['path']).read_bytes()) != entry['sha256']:
            raise RuntimeError('Global field resource changed: ' + entry['path'])
    for name in contract.get('missing_inputs', []):
        if (project / name).exists():
            raise RuntimeError('Previously unavailable resource now exists: ' + name)
    for entry in contract['protected_functions']:
        source = project / entry['source']
        found = [f for f in functions(source.read_text(), str(source)) if f['name'] == entry['symbol']]
        if len(found) != 1 or found[0]['sha256'] != entry['function_sha256']:
            raise RuntimeError('Global field producer body changed: ' + entry['symbol'])
    for entry in contract.get('protected_text', []):
        text = (project / entry['source']).read_text()
        if text.count(entry['begin']) != 1:
            raise RuntimeError('Global field producer table missing or ambiguous')
        suffix = text.split(entry['begin'], 1)[1]
        if entry['end'] not in suffix or digest((entry['begin'] + suffix.split(entry['end'], 1)[0] + entry['end']).encode()) != entry['sha256']:
            raise RuntimeError('Global field producer table changed')
    observations = [o for g in graphs for o in g['global_fields']['observations']]
    escapes = [o for g in graphs for o in g['global_fields']['escapes']]
    if escapes:
        raise ValueError('Global field aggregate alias or initializer requires review')
    escaped_functions = set(unparsed).union(*(set(g['escaped']) for g in graphs))
    calls = [c for g in graphs for c in g['calls']]
    protected_symbols = {p['symbol'] for p in contract['protected_functions']}
    ranges = {}
    for key, field in contract['fields'].items():
        values = [o for o in observations if o['field'] == key]
        if not values or any(integer(o['type']) != I32 for o in values):
            raise ValueError('Global field type or use inventory missing: ' + key)
        if any(o['access'] not in ('read', 'write') for o in values):
            raise ValueError('Global field has indirect or compound writes: ' + key)
        writer = field['writer']
        if not {writer['function'], *writer['callers']} <= protected_symbols:
            raise ValueError('Global field producer bridge is not body-pinned: ' + key)
        writes = [o for o in values if o['access'] == 'write']
        if not writes or any(o['function'] != writer['function'] or o['parameter'] != writer['parameter'] for o in writes):
            raise ValueError('Global field writer changed: ' + key)
        if writer['function'] in escaped_functions:
            raise ValueError('Global field writer has unknown callers: ' + key)
        callers = {c['caller'] for c in calls if c['callee'] == writer['function']}
        if callers != set(writer['callers']):
            raise ValueError('Global field caller inventory changed: ' + key)
        bounds = tuple(field['range'])
        if not in_bounds(bounds, I32) or not bounds[0] <= 0 <= bounds[1]:
            raise ValueError('Global field range must cover static zero initialization: ' + key)
        ranges[key] = list(bounds)
    return ranges, [p['symbol'] for p in contract['protected_functions']]


NATIVE_TYPED_RULES = frozenset({'same_integer_type', 'destination_conversion', 'usual_arithmetic_conversion'})


def native_representation_scope(entry, proposals):
    """Admit only explicitly reviewed native representation rule families"""
    if not proposals:
        return None
    requested = entry.get('typed_rules', [])
    if (not isinstance(requested, list) or not all(isinstance(rule, str) for rule in requested)
            or not set(requested).issubset(NATIVE_TYPED_RULES)):
        return None
    evidence = entry.get('evidence', [])
    typed = set(requested) if (isinstance(evidence, list) and evidence
                              and all(isinstance(item, str) and item.strip() for item in evidence)) else set()
    for group in proposals:
        if group.get('rule') in typed:
            continue
        if (group.get('rule') not in ('cbmc_local_carrier_domain', 'cbmc_local_carrier_views')
                or not group.get('observer_proofs')
                or not all(proof['state'] == 'PROVED' for proof in group['observer_proofs'])):
            return None
    if any(group['rule'] in typed for group in proposals):
        return 'Reviewed typed C conversions only;not MIPS/body/runtime completeness'
    return 'CBMC-proved local representation only;not MIPS/body/runtime completeness'


def audit_functions(project, source, groups, cache, native_functions=None):
    from source_index import functions
    from function_entry_bindings import reviewed_entries
    config = json.loads((project / 'xport-project.json').read_text(encoding='utf-8-sig'))
    default_image = config.get('analysis', {}).get('default_image')
    entries = {(image, row['native_entry']): (address, row)
               for (image, address), row in reviewed_entries(project, config).items()}
    wanted = {g['function'] for g in groups}
    permitted = set()
    mapping_path = project / 'status/semantic-map.json'
    mapped = json.loads(mapping_path.read_text(encoding='utf-8-sig')).get('functions', []) if mapping_path.is_file() else []
    for fn in functions(source.read_text(encoding='utf-8'), source):
        if fn['name'] not in wanted:
            continue
        identities = fn['markers'] or [(a, default_image) for _, a in fn['originals']]
        identity_source = 'original_marker'
        if not identities:
            matches = {(row.get('address'), row.get('image')) for row in mapped
                       if row.get('semantic_name') == fn['name'] and row.get('binding') == 'bound'
                       and row.get('source', '').replace('\\', '/') == source.relative_to(project).as_posix()}
            if len(matches) == 1:
                identities = list(matches)
                identity_source = 'existing_semantic_map_binding_status_not_promoted'
        if not identities:
            entry = next((row for row in native_functions or []
                          if row['source'].replace('\\', '/') == source.relative_to(project).as_posix()
                          and row['symbol'] == fn['name'] and row['function_sha256'] == fn['sha256']), None)
            proposals = [g for g in groups if g['function'] == fn['name']]
            scope = native_representation_scope(entry, proposals) if entry else None
            if scope:
                cache[('native_representation', source.relative_to(project).as_posix() + '::' + fn['name'])] = {
                    'source': entry['source'], 'function': fn['name'], 'function_sha256': fn['sha256'],
                    'identity_source': 'Explicit frozen native helper;no original identity assigned',
                    'scope': scope,
                    'rules': sorted({group['rule'] for group in proposals}),
                    'classification_evidence': entry.get('evidence', [])}
                permitted.add(fn['name'])
            continue
        for address, image in identities:
            native_entry = address
            reviewed = entries.get((image, native_entry))
            if reviewed:
                address, entry = reviewed
                query_identity_source = 'reviewed_native_entry'
            else:
                entry = None
                query_identity_source = identity_source
            key = (image, address)
            if key in cache:
                continue
            command = [sys.executable, '-B', str(Path(__file__).with_name('xport.py')), '--project', str(project),
                       'query', hex(address), '--image', image, '--audit-context']
            run = subprocess.run(command, capture_output=True, timeout=90)
            stale_source = (b'Indexed source changed; run build_database:',
                            b'Indexed source path is invalid:', b'Indexed function range changed',
                            b'Indexed declaration range changed')
            if run.returncode and any(message in run.stderr for message in stale_source):
                refresh = [sys.executable, '-B', str(Path(__file__).with_name('xport.py')), '--project', str(project),
                           'source_index', '--rebuild', '--no-format']
                indexed = subprocess.run(refresh, capture_output=True, timeout=180)
                if indexed.returncode:
                    raise RuntimeError(indexed.stderr.decode(errors='replace')[-4000:])
                cache[('static_index_refresh', 0)] = {'kind': 'static_index_refresh', 'command': refresh,
                                                     'exit_code': 0, 'output_sha256': digest(indexed.stdout)}
                run = subprocess.run(command, capture_output=True, timeout=90)
            if run.returncode:
                raise RuntimeError(run.stderr.decode(errors='replace')[-4000:])
            result = json.loads(run.stdout)
            cache[key] = {'image': image, 'address': hex(address), 'query_sha256': digest(run.stdout),
                          'mips': result.get('mips'), 'function': fn['name'], 'identity_source': query_identity_source}
            if entry:
                cache[key].update(native_entry=hex(native_entry), entry_binding_evidence=entry['evidence'])
        permitted.add(fn['name'])
    return permitted


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--source', action='append')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--max-passes', type=int, default=12)
    args = parser.parse_args(argv)
    project = args.project.resolve()
    config = json.loads(args.config.read_text(encoding='utf-8-sig'))
    config['project_root'] = str(project)
    if any(key in config for key in ('validated_global_field_ranges', 'protected_field_producers')):
        raise ValueError('Global field validation outputs cannot be supplied as configuration inputs')
    if config.get('global_field_contracts') and not config.get('closed_world_parameters'):
        raise ValueError('Global field contracts require the complete configured caller program')
    editable = {(project / name).resolve() for name in (args.source or config['sources'])}
    sources = [(project / name).resolve() for name in (config['sources'] if config.get('closed_world_parameters') else args.source or config['sources'])]
    if any(not p.is_relative_to(project) or p.suffix != '.c' for p in sources):
        raise ValueError('Only explicitly selected project C translation units may be edited')
    report = {'state': 'ANALYZING', 'engine': 'Clang JSON AST + C conversions/interval/congruence + optional external CBMC',
              'tool_sha256': digest(Path(__file__).read_bytes()),
              'cbmc_adapter_sha256': digest(Path(__file__).with_name('cbmc_integer.py').read_bytes()),
              'apply': args.apply, 'configuration': config, 'passes': [], 'sources': {}, 'audit_queries': [],
              'limitations': 'Automatic rules only;remaining sites are unresolved,not permission for manual per-cast review. CBMC checks pure scalar observers over full declared input domains;it does not infer declarations or prove whole functions. Macro expansions,type observers,escaping/local mixed-use declarations and host-width boundaries remain opaque. No game builds or runtime tests.'}
    baseline = {p: p.read_bytes() for p in sources}
    audit_cache = {}
    parsed_cache = {}
    pending = {}
    def check_headers():
        for name, expected in config.get('header_inputs', {}).items():
            if digest(Path(name).read_bytes()) != expected:
                raise RuntimeError('Header changed since configuration: ' + name)
    try:
        for iteration in range(args.max_passes):
            check_headers()
            jobs = [(source, name, [config['compiler']] + config['arguments'] + flags)
                    for source in sources for name, flags in config['configurations'].items()]
            keys = [(str(source), name, digest(source.read_bytes())) for source, name, _ in jobs]
            missing = [(key, job) for key, job in zip(keys, jobs) if key not in parsed_cache]
            with ThreadPoolExecutor(max_workers=config.get('workers', 4)) as executor:
                computed = list(executor.map(lambda item: parse_source(item[1][0], item[1][2], config), missing))
            parsed_cache.update((item[0], result) for item, result in zip(missing, computed))
            results = [parsed_cache[key] for key in keys]
            # A successfully parsed next pass accepts the preceding syntax edits
            pending = {}
            if config.get('closed_world_parameters') and 'inferred_parameter_ranges' not in config:
                graphs = [r['range_graph'] for r in results]
                known = defaultdict(set)
                for (source, _, _), result in zip(jobs, results):
                    known[source].update(result['known_identifiers'])
                missing_calls = unparsed_call_targets(graphs, [{'source': p.relative_to(project).as_posix(),
                                                                 'data': p.read_bytes(), 'known': known[p]} for p in sources])
                graphs.append({'functions': [], 'calls': [], 'escaped': sorted(missing_calls)})
                inferred, rounds = infer_parameter_ranges(graphs)
                config['inferred_parameter_ranges'] = inferred
                report['parameter_inference'] = {'state': 'ALL_CONFIGURED_GAME_CALLERS', 'iterations': rounds,
                                                  'functions_with_bounded_parameters': len(inferred),
                                                  'unparsed_call_targets_excluded': sorted(missing_calls),
                                                  'escaped_function_addresses': 'Excluded,including global dispatch tables',
                                                  'scope': 'Configured closed C program only;no public API type changes'}
                parsed_cache.clear()
                print('Inferred parameter ranges for', len(inferred), 'functions', flush=True)
                continue
            if config.get('global_field_contracts'):
                graphs = [r['range_graph'] for r in results]
                known = defaultdict(set)
                for (source, _, _), result in zip(jobs, results):
                    known[source].update(result['known_identifiers'])
                    known[source].update(result['range_graph']['global_fields'].get('known_roots', []))
                unknown = unparsed_call_targets(graphs, [{'source': p.relative_to(project).as_posix(),
                    'data': p.read_bytes(), 'known': known[p]} for p in sources])
                ranges, protected = validate_global_field_contracts(project, config['global_field_contracts'],
                    graphs, unknown, known)
                if 'validated_global_field_ranges' not in config:
                    config['validated_global_field_ranges'] = ranges
                    config['protected_field_producers'] = protected
                    report['global_field_inference'] = {'state': 'REVIEWED_RESOURCE_DOMAIN_DIRECT_WRITER_CLOSURE',
                        'ranges': ranges, 'contract': config['global_field_contracts'],
                        'scope': 'Pinned resource corpus and reviewed producer bridge;not arbitrary replacement assets'}
                    parsed_cache.clear()
                    print('Validated global field domains for', len(ranges), 'fields', flush=True)
                    continue
            per_source = defaultdict(dict)
            for (source, name, _), result in zip(jobs, results):
                per_source[source][name] = result
            total = 0
            changes = []
            for source, profiles in per_source.items():
                groups = choose(profiles)
                groups = [g for g in groups if g['function'] not in config.get('protected_field_producers', [])]
                if source not in editable:
                    groups = []
                current = source.read_bytes()
                after = apply_edits(current, groups)
                record = {'pass': iteration + 1, 'source': str(source.relative_to(project)),
                          'before_sha256': digest(current), 'after_sha256': digest(after), 'groups': groups,
                          'blocked': {name: result['blocked'] for name, result in profiles.items()},
                          'cbmc_checks': {name: result['cbmc_checks'] for name, result in profiles.items()}}
                record['cbmc_declarations'] = {name: result['cbmc_declarations'] for name, result in profiles.items()}
                record['cbmc_costs'] = {name: result['cbmc_costs'] for name, result in profiles.items()}
                report['passes'].append(record)
                report['sources'][str(source.relative_to(project))] = {
                    'sha256': digest(current), 'locals': {name: result['locals'] for name, result in profiles.items()},
                    'remaining_casts': {name: result['remaining_casts'] for name, result in profiles.items()},
                    'clang_tidy': {name: result.get('clang_tidy') for name, result in profiles.items()}}
                if groups:
                    total += len(groups)
                    if args.apply:
                        if config.get('audit_queries', True):
                            permitted = audit_functions(project, source, groups, audit_cache, config.get('native_representation_functions'))
                            skipped = [g for g in groups if g['function'] not in permitted]
                            if skipped:
                                record['provenance_deferred'] = skipped
                                total -= len(skipped)
                                groups = [g for g in groups if g['function'] in permitted]
                                record['groups'] = groups
                                after = apply_edits(current, groups)
                                record['after_sha256'] = digest(after)
                        changes.append((source, current, after))
            check_headers()
            for source, before, after in changes:
                if source.read_bytes() != before:
                    raise RuntimeError('Source changed concurrently: ' + str(source))
            for source, before, after in changes:
                source.write_bytes(after)
                pending[source] = (before, after)
            print('Pass', iteration + 1, 'automatic groups', total, flush=True)
            if not args.apply or not total:
                report['state'] = 'APPLIED_FIXED_POINT' if args.apply else 'DRY_RUN'
                break
        else:
            report['state'] = 'PASS_LIMIT_REQUIRES_CONTINUATION'
    except Exception as error:
        # Roll back an unparsed pass only when its exact owned bytes remain
        for source, (before, after) in pending.items():
            if source.read_bytes() == after:
                source.write_bytes(before)
        report['rolled_back_unparsed_pass'] = [str(p.relative_to(project)) for p in pending]
        report['state'] = 'ERROR'
        report['error'] = str(error)
        raise
    finally:
        report['audit_queries'] = list(audit_cache.values())
        report['changes'] = []
        for source, before in baseline.items():
            after = source.read_bytes()
            if before != after:
                report['changes'].append({'source': str(source.relative_to(project)), 'before_sha256': digest(before),
                                          'current_sha256': digest(after),
                                          'diff': ''.join(difflib.unified_diff(before.decode().splitlines(True), after.decode().splitlines(True),
                                                                           fromfile='before/' + str(source.relative_to(project)),
                                                                           tofile=str(source.relative_to(project))))})
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
