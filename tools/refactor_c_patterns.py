"""Bounded cleanup patterns; project layout facts are supplied by configuration"""
import re

from refactor_c_integer import HOST_TYPES, walk, unwrap, integer


LOCAL_ABBREVIATIONS = {'sine': 's', 'cosine': 'c'}


def shortest_integer_chain(source, targets):
    """Track each output bit back to a source bit or a zero fill"""
    def convert(state, target):
        typ, bits = state
        if typ is None:
            # number the low bits after host-dependent extension and retain an explicit fixed-width cast
            return target, tuple(range(target.bits))
        fill = bits[-1] if typ.signed else None
        return target, bits[:target.bits] + (fill,) * max(0, target.bits - typ.bits)

    full = (source, tuple(range(source.bits)) if source else ())
    paths = {full: ()}
    for i, target in enumerate(targets):
        full = convert(full, target)
        for state, path in list(paths.items()):
            result = convert(state, target)
            candidate = path + (i,)
            if result not in paths or len(candidate) <= len(paths[result]):
                paths[result] = candidate
    return paths[full]


class CleanupPatterns:
    def integer_round_trips(self, fn, nodes):
        root = next(n for n in fn['inner'] if n.get('kind') == 'CompoundStmt')
        if (nodes is not root.get('inner') or self.config.get('twos_complement') is not True
                or not self.c_syntax_identity_function(fn)):
            return []
        edits, covered = [], set()
        for outer, parents in walk(fn):
            if outer.get('kind') != 'CStyleCastExpr' or id(outer) in covered:
                continue
            chain, operand = [], outer
            while True:
                cast = operand
                while cast.get('kind') == 'ParenExpr':
                    cast = cast['inner'][0]
                if (cast.get('kind') != 'CStyleCastExpr' or cast.get('castKind') not in ('IntegralCast', 'NoOp')
                        or not integer(cast.get('type'))):
                    break
                chain.append(cast)
                covered.add(id(cast))
                operand = cast['inner'][0]
            if len(chain) < 2 or not self.editable(outer) or any(p.get('kind') in (
                    'GenericSelectionExpr', 'UnaryExprOrTypeTraitExpr', 'ChooseExpr') for p in parents):
                continue
            value = unwrap(operand)
            source = integer(operand.get('type'))
            if source is None:
                spelling = value.get('type', {}).get('qualType', '')
                if not HOST_TYPES.fullmatch(spelling.removeprefix('const ')):
                    continue
            elif integer(value.get('type')) != source:
                continue
            if value.get('kind') == 'MemberExpr':
                field = self.nodes.get(value.get('referencedMemberDecl'))
                if not field or field.get('isBitfield'):
                    continue
            chain.reverse()
            keep = shortest_integer_chain(source, [integer(n['type']) for n in chain])
            if len(keep) == len(chain):
                continue
            prefixes = [self.data[self.span(n)[0]:self.span(n['inner'][0])[0]] for n in chain]
            if not all(re.fullmatch(rb'\(\s*[\w ]+\s*\)\s*', p) for p in prefixes):
                continue
            start, end = self.span(outer)
            left, right = self.span(operand)
            prefix = b''.join(prefixes[i] for i in reversed(keep))
            if not prefix and start and self.data[start-1:start] not in b' \t\r\n(,=[?:;':
                prefix = b' '
            for a, b, replacement in ((start, left, prefix), (right, end, b'')):
                old = self.data[a:b]
                if old != replacement:
                    edits.append([a, b, replacement.decode() + '\n' * (old.count(b'\n') - replacement.count(b'\n'))])
        return [self.group('integer_round_trip', fn, sorted(edits),
            'Final integer type and all output bits match after truncation and sign or zero extension')] if edits else []

    def local_abbreviations(self, fn, nodes):
        root = next(n for n in fn['inner'] if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or 'cleanup_macro_names' not in self.config:
            return []
        a, b = self.span(fn)
        body = self.data[a:b]
        if not any(name.encode() in body for name in LOCAL_ABBREVIATIONS) or not self.c_syntax_identity_function(fn):
            return []
        macros = set(self.config['cleanup_macro_names'])
        items = [n for n, _ in walk(fn)]
        edits = []
        for old, new in LOCAL_ABBREVIATIONS.items():
            if old in macros or new in macros or re.search(rb'\b' + new.encode() + rb'\b', body):
                continue
            if any(n.get('name') == new or n.get('referencedDecl', {}).get('name') == new
                   or n.get('kind') in ('GCCAsmStmt', 'MSAsmStmt') for n in items):
                continue
            decls = [n for n in items if n.get('kind') == 'VarDecl' and n.get('name') == old]
            if len(decls) != 1 or decls[0].get('storageClass') or not integer(decls[0].get('type')):
                continue
            decl = decls[0]
            loc = decl.get('loc', {})
            if 'offset' not in loc or not self.span(decl):
                continue
            sites = [(loc['offset'], loc['offset'] + len(old))]
            sites.extend(self.span(n) for n in self.refs[decl['id']])
            tokens = [(a + m.start(), a + m.end()) for m in re.finditer(rb'\b' + old.encode() + rb'\b', body)]
            if None not in sites and sorted(sites) == tokens:
                edits.extend([i, j, new] for i, j in sites)
        return [self.group('local_abbreviation', fn, sorted(edits),
            'One local integer declaration and all physical uses, without macro or name conflicts')] if edits else []

    def cpp_records_present(self):
        cache = self.__dict__
        if '_cpp_record_presence' not in cache:
            cache['_cpp_record_presence'] = 'CXXRecordDecl' in {n.get('kind') for n in self.nodes.values()}
        return cache['_cpp_record_presence']

    def forwarding_has_opaque_control(self, fn):
        cache = self.__dict__.setdefault('_forwarding_opaque_control', {})
        key = id(fn)
        if key not in cache:
            opaque = {'IndirectGotoStmt', 'CXXTryStmt', 'CXXThrowExpr', 'StmtExpr', 'SEHTryStmt', 'CoroutineBodyStmt'}
            cache[key] = any(n.get('kind') in opaque for n, _ in walk(fn))
        return cache[key]

    def integer_spelling(self, fn, key, bits, signed):
        cache = self.__dict__.setdefault('_integer_spelling_cache', {})
        cache_key = (self.span(fn), key, bits, signed)
        if cache_key in cache:
            return cache[cache_key]
        name = self.config.get('type_spellings', {}).get(key)
        macros = set(self.config.get('cleanup_macro_names', []))
        aliases = [n for n in self.tree.get('inner', []) if n.get('kind') == 'TypedefDecl'
                   and n.get('name') == name and (not self.span(n) or self.span(n)[1] <= self.span(fn)[0])]
        valid = (name and re.fullmatch(r'[A-Za-z_]\w*', name) and name not in macros and aliases
                 and all((t := integer(n.get('type'))) and t.bits == bits and t.signed == signed for n in aliases))
        cache[cache_key] = name if valid else None
        return cache[cache_key]

    def signed_halves(self, fn, nodes):
        from refactor_c_cleanup import ref, canonical
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if (nodes is not root.get('inner') or not self.config.get('twos_complement')
                or 'cleanup_macro_names' not in self.config or not self.c_syntax_identity_function(fn)):
            return []
        spelling = self.integer_spelling(fn, 'signed32', 32, True)
        if not spelling:
            return []
        expected = self.type_name({'type': {'qualType': spelling}})

        def typed(node, signed):
            typ = integer(node.get('type'))
            return typ and typ.bits == 32 and typ.signed == signed

        def binary(node, opcode):
            node = unwrap(node)
            return node.get('inner', []) if node.get('kind') == 'BinaryOperator' and node.get('opcode') == opcode else []

        def literal(node, value):
            node = unwrap(node)
            return node.get('kind') == 'IntegerLiteral' and int(node['value'], 0) == value

        candidates = []
        for expression, _ in walk(root):
            pair = binary(expression, ',')
            if len(pair) != 2 or not self.editable(expression) or self.type_name(expression) != expected:
                continue
            assignment = binary(pair[0], '=')
            half = binary(pair[1], '>>')
            if len(assignment) != 2 or len(half) != 2 or not literal(half[1], 1):
                continue
            identifier = ref(assignment[0])
            declaration = self.nodes.get(identifier, {})
            parents = self.parents.get(identifier, ())
            if (not identifier or declaration.get('kind') != 'VarDecl' or declaration.get('init')
                    or declaration.get('storageClass') or not typed(declaration, True)
                    or self.type_name(declaration) != expected
                    or len(parents) < 2 or parents[-2].get('kind') != 'CompoundStmt'
                    or re.search(r'\b(?:volatile|_Atomic)\b', canonical(declaration))
                    or self.escapes(identifier) or not self.declaration_edit(identifier)
                    or not integer(unwrap(assignment[1]).get('type'))
                    or any(ref(n) == identifier for n, _ in walk(assignment[1]))):
                continue
            addition = binary(half[0], '+')
            if len(addition) != 2 or not typed(unwrap(half[0]), True):
                continue
            sign = None
            for value, correction in (addition, addition[::-1]):
                correction = unwrap(correction)
                args = correction.get('inner', [])
                if (ref(value) != identifier or correction.get('kind') != 'CStyleCastExpr'
                        or not typed(correction, True) or len(args) != 1
                        or correction.get('castKind') not in ('IntegralCast', 'NoOp')):
                    continue
                shift = binary(args[0], '>>')
                if len(shift) != 2 or not typed(unwrap(args[0]), False) or not literal(shift[1], 31):
                    continue
                view = unwrap(shift[0])
                if (view.get('kind') == 'CStyleCastExpr' and typed(view, False)
                        and view.get('castKind') in ('IntegralCast', 'NoOp')
                        and len(view.get('inner', [])) == 1 and ref(view['inner'][0]) == identifier):
                    sign = correction
                    break
            span = self.span(expression)
            if (sign is None or not span or not all(self.span(n) and span[0] <= self.span(n)[0]
                    < self.span(n)[1] <= span[1] for n in self.refs[identifier])):
                continue
            edit = self.syntax_identity_edit(expression, f'(({spelling})({self.text(assignment[1])}) / 2)')
            if edit:
                candidates.append((span, identifier, edit))
        selected = []
        for candidate in sorted(candidates, key=lambda x: x[0][1] - x[0][0]):
            if not any(candidate[0][0] < other[0][1] and other[0][0] < candidate[0][1] for other in selected):
                selected.append(candidate)
        removed = {identifier for _, identifier, _ in selected}
        declarations = {tuple(edit[:2]): edit for identifier in removed
                        if (edit := self.declaration_edit(identifier, removed))}
        edits = [edit for _, _, edit in selected] + list(declarations.values())
        return [self.group('signed_half', fn, sorted(edits),
            'Signed32 capture plus logical sign bit then arithmetic shift1 equals signed division2 over the complete domain; preserve assignment conversion, exact result type/rank and one source evaluation')] if edits else []

    def narrow_sign_extensions(self, fn, nodes):
        from refactor_c_cleanup import ref, canonical
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if (nodes is not root.get('inner') or not self.config.get('twos_complement')
                or 'cleanup_macro_names' not in self.config or not self.c_syntax_identity_function(fn)):
            return []
        def binary(node, opcode):
            node = unwrap(node)
            return node.get('inner', []) if node.get('kind') == 'BinaryOperator' and node.get('opcode') == opcode else []

        def literal(node, value):
            node = unwrap(node)
            return node.get('kind') == 'IntegerLiteral' and int(node['value'], 0) == value

        def captured(node, identifier):
            node = unwrap(node)
            if node.get('kind') == 'CStyleCastExpr':
                typ = integer(node.get('type'))
                args = node.get('inner', [])
                if not typ or typ.bits != 32 or len(args) != 1 or node.get('castKind') not in ('IntegralCast', 'NoOp'):
                    return False
                node = unwrap(args[0])
            return ref(node) == identifier

        candidates = []
        for expression, _ in walk(root):
            pair = binary(expression, ',')
            if len(pair) != 2 or not self.editable(expression):
                continue
            assignment = binary(pair[0], '=')
            if len(assignment) != 2:
                continue
            identifier = ref(assignment[0])
            declaration = self.nodes.get(identifier, {})
            parents = self.parents.get(identifier, ())
            typ = integer(declaration.get('type'))
            source = unwrap(assignment[1])
            source_type = integer(source.get('type'))
            result_type = integer(pair[1].get('type'))
            if (not identifier or declaration.get('kind') != 'VarDecl' or declaration.get('init')
                    or declaration.get('storageClass') or not typ or typ.bits != 32 or typ.signed
                    or len(parents) < 2 or parents[-2].get('kind') != 'CompoundStmt'
                    or re.search(r'\b(?:volatile|_Atomic)\b', canonical(declaration))
                    or self.escapes(identifier) or not self.declaration_edit(identifier)
                    or not source_type or source_type.signed or source_type.bits not in (8, 16)
                    or not result_type or result_type.bits != 32
                    or any(ref(n) == identifier for n, _ in walk(assignment[1]))):
                continue
            bits = source_type.bits
            narrow = self.integer_spelling(fn, 'signed' + str(bits), bits, True)
            outer = self.integer_spelling(fn, 'signed32' if result_type.signed else 'unsigned32', 32, result_type.signed)
            conditional = unwrap(pair[1])
            if (not narrow or not outer or conditional.get('kind') != 'ConditionalOperator'
                    or self.type_name(pair[1]) != self.type_name({'type': {'qualType': outer}})):
                continue
            parts = conditional.get('inner', [])
            if len(parts) != 3:
                continue
            guard, positive, negative = parts
            test = binary(guard, '<')
            if not (len(test) == 2 and captured(test[0], identifier) and literal(test[1], 1 << (bits - 1))):
                test = binary(guard, '&')
                if len(test) != 2 or not any(captured(a, identifier) and literal(b, 1 << (bits - 1))
                                             for a, b in (test, test[::-1])):
                    continue
                positive, negative = negative, positive
            if not captured(positive, identifier):
                continue
            subtract = binary(negative, '-')
            extend = binary(negative, '|')
            valid = (len(subtract) == 2 and captured(subtract[0], identifier)
                     and literal(subtract[1], 1 << bits))
            valid |= (len(extend) == 2 and captured(extend[0], identifier)
                      and literal(extend[1], 0xffffffff ^ ((1 << bits) - 1)))
            span = self.span(expression)
            if (not valid or not span or not all(self.span(n) and span[0] <= self.span(n)[0]
                    < self.span(n)[1] <= span[1] for n in self.refs[identifier])):
                continue
            edit = self.syntax_identity_edit(expression, f'(({outer})({narrow})({self.text(assignment[1])}))')
            if edit:
                candidates.append((span, identifier, edit))
        selected = []
        for candidate in sorted(candidates, key=lambda x: x[0][1] - x[0][0]):
            if not any(candidate[0][0] < other[0][1] and other[0][0] < candidate[0][1] for other in selected):
                selected.append(candidate)
        removed = {identifier for _, identifier, _ in selected}
        declarations = {tuple(edit[:2]): edit for identifier in removed
                        if (edit := self.declaration_edit(identifier, removed))}
        edits = [edit for _, _, edit in selected] + list(declarations.values())
        return [self.group('narrow_sign_extension', fn, sorted(edits),
            'Unsigned8/16 producer into isolated unsigned32 capture; exact sign threshold and extension/subtraction; native narrow signed interpretation with same fixed32 observer and one source evaluation')] if edits else []

    def isolated_word_captures(self, fn, nodes):
        from refactor_c_cleanup import ref, canonical
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        spelling = self.config.get('type_spellings', {}).get('unsigned32')
        if (nodes is not root.get('inner') or not spelling or not self.config.get('twos_complement')
                or not self.c_syntax_identity_function(fn)):
            return []

        def word(node):
            typ = integer(node.get('type'))
            return typ and typ.bits == 32

        def count(node):
            node = unwrap(node)
            while node.get('kind') == 'CStyleCastExpr':
                typ = integer(node.get('type'))
                args = node.get('inner', [])
                if (not typ or typ.signed and typ.bits < 6 or len(args) != 1
                        or node.get('castKind') not in ('IntegralCast', 'NoOp')):
                    return False
                node = unwrap(args[0])
            return node.get('kind') == 'IntegerLiteral' and 0 <= int(node['value'], 0) <= 31

        def observer(node, identifier):
            kind, args = node.get('kind'), node.get('inner', [])
            if kind == 'ParenExpr' and len(args) == 1:
                return observer(args[0], identifier)
            if not word(node):
                return False
            if kind == 'DeclRefExpr':
                return ref(node) == identifier
            if kind in ('ImplicitCastExpr', 'CStyleCastExpr') and len(args) == 1:
                return (node.get('castKind') in ('IntegralCast', 'NoOp', 'LValueToRValue')
                        and observer(args[0], identifier))
            if kind == 'UnaryOperator' and node.get('opcode') in ('+', '-', '~', '!') and len(args) == 1:
                return observer(args[0], identifier)
            return (kind == 'BinaryOperator' and node.get('opcode') == '>>' and len(args) == 2
                    and observer(args[0], identifier) and count(args[1]))

        candidates = []
        for expression, _ in walk(root):
            if expression.get('kind') != 'BinaryOperator' or expression.get('opcode') != ',':
                continue
            pair = expression.get('inner', [])
            if len(pair) != 2 or not self.editable(expression):
                continue
            assignment = unwrap(pair[0])
            args = assignment.get('inner', [])
            if assignment.get('kind') != 'BinaryOperator' or assignment.get('opcode') != '=' or len(args) != 2:
                continue
            identifier = ref(args[0])
            declaration = self.nodes.get(identifier, {})
            parents = self.parents.get(identifier, ())
            typ = integer(declaration.get('type'))
            if (not identifier or declaration.get('kind') != 'VarDecl' or declaration.get('init')
                    or declaration.get('storageClass') or not typ or typ.bits != 32 or typ.signed
                    or len(parents) < 2 or parents[-2].get('kind') != 'CompoundStmt'
                    or re.search(r'\b(?:volatile|_Atomic)\b', canonical(declaration))
                    or self.escapes(identifier) or not self.declaration_edit(identifier)
                    or not integer(args[1].get('type')) or any(ref(n) == identifier for n, _ in walk(args[1]))
                    or not observer(pair[1], identifier)):
                continue
            uses = self.refs[identifier]
            reads = [n for n, _ in walk(pair[1]) if n.get('kind') == 'DeclRefExpr' and ref(n) == identifier]
            span, right = self.span(expression), self.span(pair[1])
            leaf = self.span(reads[0]) if len(reads) == 1 else None
            if (len(uses) != 2 or not span or not right or not leaf
                    or not span[0] <= right[0] <= leaf[0] < leaf[1] <= right[1] <= span[1]
                    or not all(self.span(n) and span[0] <= self.span(n)[0] < self.span(n)[1] <= span[1]
                               for n in uses)):
                continue
            source = self.text(args[1])
            replacement = (self.data[right[0]:leaf[0]].decode('utf-8') + f'(({spelling})({source}))'
                           + self.data[leaf[1]:right[1]].decode('utf-8'))
            candidates.append((span, identifier, '(' + replacement + ')'))
        selected = []
        for candidate in sorted(candidates, key=lambda x: x[0][1] - x[0][0]):
            if not any(candidate[0][0] < other[0][1] and other[0][0] < candidate[0][1] for other in selected):
                selected.append(candidate)
        removed = {identifier for _, identifier, _ in selected}
        declarations = {tuple(edit[:2]): edit for identifier in removed
                        if (edit := self.declaration_edit(identifier, removed))}
        edits = [[*span, replacement] for span, _, replacement in selected] + list(declarations.values())
        return [self.group('isolated_word_capture', fn, sorted(edits),
            'Isolated unsigned32 automatic capture with one read through fixed32 casts/unary observers/constant right shifts; preserve assignment conversion, observer type and one source evaluation; no other observer effects or memory reads')] if edits else []

    def word_arithmetic_shifts(self, fn, nodes):
        from refactor_c_cleanup import ref, canonical
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        spelling = self.config.get('type_spellings', {})
        if (nodes is not root.get('inner') or not self.config.get('twos_complement')
                or not spelling.get('signed32') or not spelling.get('unsigned32')
                or self._source_location_observer
                or not self.c_syntax_identity_function(fn)):
            return []

        def fixed_integer(node):
            value = unwrap(node)
            typ = integer(value.get('type'))
            if not typ or typ.bits > 64:
                return None
            kind = value.get('kind')
            args = value.get('inner', [])
            if kind == 'IntegerLiteral':
                result = int(value['value'], 0)
            elif kind == 'CStyleCastExpr' and value.get('castKind') in ('IntegralCast', 'NoOp') and len(args) == 1:
                result = fixed_integer(args[0])
            elif kind == 'UnaryOperator' and value.get('opcode') in ('!', '+', '-', '~') and len(args) == 1:
                child = fixed_integer(args[0])
                if child is None:
                    return None
                result = {'!': lambda: int(not child), '+': lambda: child,
                          '-': lambda: -child, '~': lambda: ~child}[value['opcode']]()
            elif kind == 'BinaryOperator' and value.get('opcode') in ('+', '-') and len(args) == 2:
                left, right = map(fixed_integer, args)
                if left is None or right is None:
                    return None
                result = left + right if value['opcode'] == '+' else left - right
            else:
                return None
            if result is None:
                return None
            if kind in ('UnaryOperator', 'BinaryOperator') and typ.signed and not -(1 << (typ.bits - 1)) <= result < (1 << (typ.bits - 1)):
                return None
            result &= (1 << typ.bits) - 1
            return result - (1 << typ.bits) if typ.signed and result & (1 << (typ.bits - 1)) else result

        def binary(node, opcode):
            node = unwrap(node)
            return node.get('inner', []) if node.get('kind') == 'BinaryOperator' and node.get('opcode') == opcode else []

        def unsigned_word(node):
            typ = integer(node.get('type'))
            return typ and typ.bits == 32 and not typ.signed

        def expansion_count(conditional, identifier):
            conditional = unwrap(conditional)
            if conditional.get('kind') != 'ConditionalOperator' or len(conditional.get('inner', [])) != 3:
                return None
            guard, zero_value, expanded = conditional['inner']
            if ref(zero_value) != identifier:
                return None
            terms = binary(expanded, '|')
            if len(terms) != 2:
                return None
            for shifted, extended in (terms, terms[::-1]):
                shift = binary(shifted, '>>')
                if len(shift) != 2 or ref(shift[0]) != identifier or not unsigned_word(unwrap(shifted)):
                    continue
                count = fixed_integer(shift[1])
                extension = unwrap(extended)
                if (count is None or not 0 <= count <= 31 or fixed_integer(guard) != int(count == 0)
                        or extension.get('kind') != 'ConditionalOperator' or len(extension.get('inner', [])) != 3):
                    continue
                negative, fill, clear = extension['inner']
                test, high = binary(negative, '&'), binary(fill, '<<')
                if len(test) != 2 or len(high) != 2 or fixed_integer(clear) != 0 or not unsigned_word(unwrap(fill)):
                    continue
                sign_bit = any(ref(a) == identifier and fixed_integer(b) == 0x80000000
                               for a, b in (test, test[::-1]))
                if sign_bit and fixed_integer(high[0]) == 0xffffffff and fixed_integer(high[1]) == 32 - count:
                    return count
            return None

        candidates = []
        for expression, _ in walk(root):
            pair = binary(expression, ',')
            if len(pair) != 2 or not self.editable(expression) or not unsigned_word(expression):
                continue
            assignment = binary(pair[0], '=')
            if len(assignment) != 2:
                continue
            identifier = ref(assignment[0])
            declaration = self.nodes.get(identifier, {})
            declaration_parents = self.parents.get(identifier, ())
            if (not identifier or declaration.get('kind') != 'VarDecl' or declaration.get('init')
                    or declaration.get('storageClass') or not unsigned_word(declaration)
                    or len(declaration_parents) < 2 or declaration_parents[-2].get('kind') != 'CompoundStmt'
                    or re.search(r'\b(?:volatile|_Atomic)\b', canonical(declaration))
                    or self.escapes(identifier) or not self.declaration_edit(identifier)):
                continue
            if not integer(assignment[1].get('type')) or any(ref(n) == identifier for n, _ in walk(assignment[1])):
                continue
            span = self.span(expression)
            if not all(self.span(use) and span[0] <= self.span(use)[0] < self.span(use)[1] <= span[1]
                       for use in self.refs[identifier]):
                continue
            matched = expansion_count(pair[1], identifier)
            if matched is None:
                continue
            source = self.text(assignment[1])
            unsigned, signed = spelling['unsigned32'], spelling['signed32']
            source_type = integer(unwrap(assignment[1]).get('type'))
            word_source = source if source_type and source_type.bits <= 32 else f'({unsigned})({source})'
            replacement = (f'({unsigned})({source})' if matched == 0 else
                           f'({unsigned})(({signed})({word_source}) >> {matched})')
            candidates.append((span, identifier, replacement))
        for expression, parents in walk(root):
            if (expression.get('kind') != 'ConditionalOperator' or not unsigned_word(expression)
                    or not self.editable(expression)
                    or any(p.get('kind') == 'BinaryOperator' and p.get('opcode') == ',' for p in parents)):
                continue
            zero_value = expression['inner'][1]
            identifier = ref(zero_value)
            declaration = self.nodes.get(identifier, {})
            if (not identifier or declaration.get('kind') not in ('VarDecl', 'ParmVarDecl')
                    or not unsigned_word(declaration) or not self.pure(zero_value)):
                continue
            matched = expansion_count(expression, identifier)
            if matched is None:
                continue
            source = self.text(zero_value)
            unsigned, signed = spelling['unsigned32'], spelling['signed32']
            replacement = (f'({unsigned})({source})' if matched == 0 else
                           f'({unsigned})(({signed})({source}) >> {matched})')
            candidates.append((self.span(expression), None, replacement))
        selected = []
        for candidate in sorted(candidates, key=lambda x: x[0][1] - x[0][0]):
            if not any(candidate[0][0] < other[0][1] and other[0][0] < candidate[0][1] for other in selected):
                selected.append(candidate)
        removed = {identifier for _, identifier, _ in selected if identifier is not None}
        declarations = {tuple(edit[:2]): edit for identifier in removed
                        if (edit := self.declaration_edit(identifier, removed))}
        edits = [[*span, replacement] for span, _, replacement in selected] + list(declarations.values())
        return [self.group('word_arithmetic_shift', fn, sorted(edits),
            'Exact unsigned32 sign-fill shift with constant0..31; preserve word conversion and observer type on pinned two-complement targets; retire only isolated automatic captures with one source evaluation, or reuse a pure nonvolatile unsigned32 variable without removing its other uses')] if edits else []

    def partitioned_cast_group(self, rule, fn, edits, proof, observations):
        group = self.group(rule, fn, edits, proof)
        if not self.c_syntax_identity_function(fn):
            return group
        units = []
        for span, changes in sorted(observations, key=lambda item: item[0] or (-1, -1)):
            if not span or any(not span[0] <= a < b <= span[1] for a, b, _ in changes):
                return group
            if units and span[0] < units[-1]['observer_scope'][1]:
                units[-1]['observer_scope'][1] = max(units[-1]['observer_scope'][1], span[1])
                units[-1]['edits'].extend(changes)
            else:
                units.append({'observer_scope': list(span), 'edits': list(changes)})
        for unit in units:
            unit['edits'] = [list(edit) for edit in sorted(set(map(tuple, unit['edits'])))]
        if sorted(tuple(edit) for unit in units for edit in unit['edits']) == sorted(map(tuple, edits)):
            group['consensus_units'] = units
        return group

    def contextual_integer_casts(self, fn, nodes):
        from refactor_c_cleanup import canonical
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or not self.c_syntax_identity_function(fn):
            return []
        edits, observations = [], []
        for node, parents in walk(fn):
            if node.get('kind') != 'CStyleCastExpr' or node.get('castKind') not in ('IntegralCast', 'NoOp'):
                continue
            child = node.get('inner', [{}])[0]
            target, source = integer(node.get('type')), integer(child.get('type'))
            if not target or not source or target.bits != 32 or source.bits != 32:
                continue
            child_value = unwrap(child)
            bitfield = self.nodes.get(child_value.get('referencedMemberDecl'), {}).get('isBitfield')
            allowed = target == source and not bitfield
            outer = node
            context = None
            for parent in reversed(parents):
                if parent.get('kind') == 'ParenExpr':
                    outer = parent
                    continue
                context = parent
                break
            if not allowed and context:
                kind = context.get('kind')
                args = context.get('inner', [])
                truth = (kind == 'UnaryOperator' and context.get('opcode') == '!'
                         or kind == 'BinaryOperator' and context.get('opcode') in ('&&', '||')
                         or kind in ('IfStmt', 'WhileStmt', 'ConditionalOperator') and args and args[0] is outer
                         or kind == 'DoStmt' and args and args[-1] is outer
                         or kind == 'ForStmt' and len(args) > 2 and args[2] is outer)
                if truth:
                    # Fixed32 conversion preserves zero; signed targets need the recorded representation
                    allowed = not bitfield and (not target.signed or self.config.get('twos_complement') is True)
                elif kind == 'VarDecl' and context.get('init') and context.get('inner', [])[-1] is outer:
                    allowed = integer(context.get('type')) == target
                elif kind == 'BinaryOperator':
                    args = context.get('inner', [])
                    if len(args) == 2 and args[1] is outer and context.get('opcode') == '=':
                        allowed = integer(args[0].get('type')) == target
                    elif len(args) == 2 and context.get('opcode') in ('+', '-', '*', '/', '%', '&', '|', '^', '==', '!=', '<', '>', '<=', '>='):
                        other = args[1] if args[0] is outer else args[0] if args[1] is outer else None
                        # The peer operand forces the identical usual arithmetic conversion
                        peer = unwrap(other) if other is not None else {}
                        peer_bitfield = self.nodes.get(peer.get('referencedMemberDecl'), {}).get('isBitfield')
                        peer_type = {k: re.sub(r'\bvolatile\b', '', v) for k,v in peer.get('type', {}).items()
                                     if k in ('qualType', 'desugaredQualType')}
                        # A peer must keep its unsigned domain after other cast deletions in this group
                        unstable_peer = False
                        for item, _ in walk(peer):
                            if item.get('kind') != 'CStyleCastExpr' or item.get('castKind') not in ('IntegralCast', 'NoOp'):
                                continue
                            inner_type = integer(item.get('inner', [{}])[0].get('type'))
                            cast_type = integer(item.get('type'))
                            if inner_type and cast_type and inner_type.bits == cast_type.bits == 32 and inner_type.signed != cast_type.signed:
                                unstable_peer = True
                                break
                        allowed = integer(peer_type) == target and not target.signed and not peer_bitfield and not unstable_peer
                        if context.get('opcode') in ('==', '!=', '<', '>', '<=', '>=') and source.signed != target.signed:
                            # Keep explicit sign boundaries required by warning-clean native profiles
                            allowed = False
            if not allowed:
                continue
            span, inside = self.span(node), self.span(child)
            if not span or not inside or not span[0] <= inside[0] < inside[1] <= span[1]:
                continue
            for a,b in ((span[0],inside[0]),(inside[1],span[1])):
                if a == b:
                    continue
                text = self.data[a:b].decode('utf-8')
                from refactor_source import TOKEN
                if any(t.lastgroup == 'comment' or t.group() == '#' for t in TOKEN.finditer(text)):
                    break
            else:
                changes = []
                for a,b in ((span[0],inside[0]),(inside[1],span[1])):
                    if a < b:
                        changes.append([a,b,'\n' * self.data[a:b].count(b'\n')])
                edits.extend(changes)
                observations.append((self.span(self.literal_observer(node, conditionals=True)), changes))
        if not edits:
            return []
        edits = sorted({tuple(e) for e in edits})
        if any(a[1] > b[0] for a,b in zip(edits,edits[1:])):
            return []
        return [self.partitioned_cast_group('contextual_integer_casts', fn, [list(e) for e in edits],
            'Fixed32 conversion supplied by its declaration/assignment/arithmetic context or zero-preserving truth observer; signed truth targets require recorded twos complement; unchanged grouping, evaluation and volatile reads; no signed-overflow assumption', observations)]

    def value_flow(self, fn):
        from refactor_c_flow import ValueFlow
        if not hasattr(self, '_value_flows'):
            self._value_flows = {}
        key = id(fn)
        if key not in self._value_flows:
            self._value_flows[key] = (fn, ValueFlow(fn))
        return self._value_flows[key][1]

    def return_signedness_review(self, fn, statements):
        # signature changes require the complete caller and function-pointer closure
        return []

    def field_sign_observations(self, fn):
        from refactor_c_cleanup import constant
        rows={}
        def field(node):
            value=unwrap(node);typ=integer(value.get('type'));slot=None
            if not typ and '[' in self.type_name(value):
                typ=integer({'qualType':re.sub(r'\[[^]]*\]','',self.type_name(value)).strip()})
            if value.get('kind')=='ArraySubscriptExpr':
                slot=constant(value['inner'][1]);value=unwrap(value['inner'][0])
            if value.get('kind')!='MemberExpr' or not typ:return None
            declaration=self.nodes.get(value.get('referencedMemberDecl'),{})
            if declaration.get('isBitfield'):return None
            owner=self.layout_type(value['inner'][0]).rstrip(' *')
            key=(owner,value.get('name'),typ.bits,typ.signed)
            if key not in rows:rows[key]={'record':owner,'field':value.get('name'),'bits':typ.bits,'signed':typ.signed,'function':fn['name'],
                'same_width_signed_casts':0,'same_width_unsigned_casts':0,'signed_widenings':0,'already_signed_promotions':0,'negative_literal_stores':0,'bitwise_observers':0,'address_observers':0,'array_indices':set(),'sites':[]}
            if slot is not None:rows[key]['array_indices'].add(slot)
            return rows[key]
        for node,parents in walk(fn):
            if node.get('kind')=='CStyleCastExpr':
                row=field(node['inner'][0]);target=integer(node.get('type'))
                if row and target:
                    evidence=None
                    if target.bits==row['bits'] and target.signed!=row['signed']:
                        evidence='same_width_signed_casts'if target.signed else 'same_width_unsigned_casts'
                    elif target.signed and target.bits>row['bits']:
                        evidence='already_signed_promotions'if row['signed']else 'signed_widenings'
                    if evidence:
                        row[evidence]+=1;span=self.span(node)
                        row['sites'].append({'kind':evidence,'line':self.data[:span[0]].count(b'\n')+1 if span else None,'target_bits':target.bits})
            elif node.get('kind') in ('BinaryOperator','CompoundAssignOperator'):
                children=node.get('inner',[])
                if node.get('opcode')=='=' and len(children)==2:
                    row=field(children[0]);value=unwrap(children[1])
                    if row and value.get('kind')=='UnaryOperator' and value.get('opcode')=='-' and constant(value['inner'][0]) is not None:row['negative_literal_stores']+=1
                if node.get('opcode')in('&','|','^','<<','>>','&=','|=','^=','<<=','>>='):
                    for child in children:
                        row=field(child)
                        if row:row['bitwise_observers']+=1
            elif node.get('kind')=='UnaryOperator' and node.get('opcode')=='&':
                row=field(node['inner'][0])
                if row:row['address_observers']+=1
            elif node.get('kind')=='ImplicitCastExpr' and node.get('castKind')=='ArrayToPointerDecay':
                if parents and parents[-1].get('kind')=='ArraySubscriptExpr':continue
                row=field(node['inner'][0])
                if row:row['address_observers']+=1
        output=[]
        for row in rows.values():
            if not row['sites'] and not row['negative_literal_stores']:continue
            row['array_indices']=sorted(row['array_indices']);row['automatic_type_change']=False
            row['action']='Type already signed;prove redundant promotions at their complete observers'if row['signed']and row['already_signed_promotions']and not row['same_width_unsigned_casts']else 'Review all producers/consumers,negative sentinels,bitwise uses,address escapes andbinary boundaries;change only signedness at the same width via hash-bound refactor edits'
            output.append(row)
        return output

    def pointer_comparison_casts(self, fn, nodes):
        from refactor_c_cleanup import ref
        from refactor_source import TOKEN
        root = next(n for n in fn['inner'] if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):return []
        flags=self.config.get('arguments',[])+[a for profile in self.config.get('configurations',{}).values()for a in profile]
        cpp=self.source.suffix.lower()in('.cpp','.cc','.cxx')or any('++'in flag or flag=='/TP'for flag in flags)
        def pointer(node):
            typ=self.type_name(node)
            if typ.count('*')!=1 or re.search(r'[()\[\]]|volatile|_Atomic|address_space|__ptr|restrict',typ):return None
            base,qual=typ.split('*')
            if qual.strip()not in('','const'):return None
            words=base.split();return (' '.join(w for w in words if w!='const'),'const'in words)
        def compatible(src,dst,character=False):
            if not src or not dst or src[1]and not dst[1]:return False
            return src[0]==dst[0]or not cpp and 'void'in(src[0],dst[0])or (character and self.config.get('cleanup_layout',{}).get('character_pointer_arguments')
                    and {src[0],dst[0]}<={'char','signed char','unsigned char'})
        def prefix(cast):
            begin=cast.get('range',{}).get('begin',{})
            if 'offset'not in begin or 'expansionLoc'in begin or 'spellingLoc'in begin:return None
            a=begin['offset'];depth=0
            for t in TOKEN.finditer(self.data[a:].decode('utf-8')):
                if t.lastgroup=='comment':return None
                if t.group()=='(':depth+=1
                elif t.group()==')':depth-=1
                if depth==0:return [a,a+t.end(),'']
            return None
        edits=[];removed=set()
        def compared_pointer(node):
            node=unwrap(node)
            while node.get('kind')=='CStyleCastExpr' and node.get('id') in removed:
                node=unwrap(node['inner'][0])
            return pointer(node)
        for cast,parents in walk(root):
            if cast.get('kind')!='CStyleCastExpr':continue
            target=pointer(cast);source=pointer(cast['inner'][0]);edit=prefix(cast)
            if not target or not source or not edit or not (target[1]or target[0]=='void'):continue
            context=list(parents);selected=cast
            while context and context[-1].get('kind')in('ParenExpr','ImplicitCastExpr'):
                selected=context.pop()
            parent=context[-1]if context else {};kind=parent.get('kind');sink=None;argument=False
            if kind=='BinaryOperator'and parent.get('opcode')in('==','!='):
                parts=parent['inner'];other=parts[1]if parts[0].get('id')==selected.get('id')else parts[0];other_type=compared_pointer(other)
                if other_type and target[0]in(source[0],other_type[0],'void')and (source[0]==other_type[0]or 'void'in(source[0],other_type[0])):
                    edits.append(edit);removed.add(cast['id'])
                continue
            if cpp:continue
            if kind=='CallExpr':
                callee=self.nodes.get(ref(parent['inner'][0]),{});params=[n for n in callee.get('inner',[])if n.get('kind')=='ParmVarDecl']
                if callee.get('kind')!='FunctionDecl':continue
                positions=[i for i,n in enumerate(parent.get('inner',[])[1:])if n.get('id')==selected.get('id')]
                if len(positions)!=1 or positions[0]>=len(params):continue
                sink=pointer(params[positions[0]]);argument=True
            elif kind=='VarDecl':sink=pointer(parent)
            elif kind=='BinaryOperator'and parent.get('opcode')=='='and parent['inner'][1].get('id')==selected.get('id'):sink=pointer(parent['inner'][0])
            elif kind=='ReturnStmt':
                spelling=fn.get('type',{}).get('qualType','').split('(',1)[0].strip();sink=pointer({'type':{'qualType':spelling}})
            if compatible(target,sink)and compatible(source,sink,argument):edits.append(edit)
        return [self.group('pointer_comparison_cast',fn,edits,'Single-level object pointers: implicit qualifiers/void or approved C character arguments at an exact typed sink; comparison composite pointers; no stride/member/type-observer/function/address-space changes')]if edits else []

    def integer_constant_casts(self, fn, nodes):
        root=next(n for n in fn['inner']if n.get('kind')=='CompoundStmt')
        if nodes is not root.get('inner') or not self.config.get('twos_complement'):return []
        flags=self.config.get('arguments',[])+[a for profile in self.config.get('configurations',{}).values()for a in profile]
        if self.source.suffix.lower() in ('.cpp','.cc','.cxx') or any('c++'in flag for flag in flags):return []
        engine=self.numeric_engine();edits=[]
        for node,_ in walk(root):
            if node.get('kind')!='CStyleCastExpr' or not self.editable(node):continue
            typ=integer(node.get('type'))
            if not typ or not typ.signed or typ.bits>32:continue
            if any(n.get('kind') in ('DeclRefExpr','MemberExpr','ArraySubscriptExpr','CallExpr')for n,_ in walk(node)):continue
            value=engine.value(node)
            if not value or not value.safe or value.bounds[0]!=value.bounds[1] or value.bounds[0]>=0:continue
            parent,_=engine.context(node)
            if not parent or parent.get('kind') not in ('BinaryOperator','CompoundAssignOperator','UnaryOperator','CStyleCastExpr','ReturnStmt','IfStmt','WhileStmt','DoStmt','ForStmt','VarDecl','ArraySubscriptExpr','CallExpr'):continue
            if parent.get('kind')=='BinaryOperator' and parent.get('opcode')==',':continue
            if parent.get('kind')=='VarDecl' and re.search(r'\b(?:auto|__auto_type)\b',self.text(parent)or ''):continue
            if parent.get('kind')=='CallExpr' and self.fixed_argument_type(node) is None:continue
            if self.source.suffix.lower() in ('.cpp','.cc','.cxx'):continue
            number=value.bounds[0];text='(-2147483647 - 1)'if number==-2147483648 else '('+str(number)+')'
            edits.append([*self.span(node),text])
        selected=[]
        for edit in edits:
            if not any(edit[0]<b and a<edit[1]for a,b,_ in selected):selected.append(edit)
        return [self.group('integer_constant_cast',fn,selected,'Pinned two-complement narrowing constant; same promoted int value; sizeof/type observers, overloaded/unknown calls and wider types excluded')]if selected else []

    def unsigned_range_tests(self, fn, nodes):
        from refactor_c_cleanup import constant
        from refactor_c_integer import I32,U32
        root=next(n for n in fn['inner']if n.get('kind')=='CompoundStmt')
        if nodes is not root.get('inner'):return []
        edits=[]
        for node,_ in walk(root):
            if node.get('kind')!='BinaryOperator' or node.get('opcode') not in ('<','>=') or not self.editable(node):continue
            left,right=[unwrap(n)for n in node['inner']];limit=constant(right)
            if limit is None or not 0<limit<=2147483647 or left.get('kind')!='BinaryOperator' or left.get('opcode')!='+' or integer(left.get('type'))!=U32:continue
            for raw,offset in (left['inner'],left['inner'][::-1]):
                cast=unwrap(raw);amount=constant(offset)
                if (amount is None or not 0<=amount<=2147483647 or cast.get('kind')!='CStyleCastExpr'
                        or integer(cast.get('type'))!=U32 or integer(cast['inner'][0].get('type'))!=I32):continue
                value=unwrap(cast['inner'][0])
                if value.get('kind')not in ('DeclRefExpr','MemberExpr','ArraySubscriptExpr')or not self.pure(value)or not self.stable_lvalue(value):continue
                text=self.text(value);lo=-amount;hi=limit-amount
                result=f'{text} >= {lo} && {text} < {hi}'if node['opcode']=='<'else f'{text} < {lo} || {text} >= {hi}'
                edits.append([*self.span(node),'('+result+')']);break
        return [self.group('unsigned_range_test',fn,edits,'Exact unsigned32 offset-range identity for a stable signed32 value; explicit signed bounds, no signed arithmetic overflow or gameplay assumption')]if edits else []

    def loop_braces(self, fn, nodes):
        from pathlib import Path
        from refactor_source import TOKEN
        root = next((n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt'), None)
        if root is None or nodes is not root.get('inner'):
            return []
        text = self.text(fn)
        if text is None or any(t.group() in ('__LINE__', '__COUNTER__') for t in TOKEN.finditer(text)):
            return []
        walked = list(walk(fn))
        def envelope(node):
            span = self.span(node)
            if span:
                return span
            where = node.get('range', {})
            first, last = where.get('begin', {}), where.get('end', {})
            tail = last.get('expansionLoc', {})
            if ('offset' not in first or 'expansionLoc' in first or 'offset' not in tail
                    or tail.get('isMacroArgExpansion')):
                return None
            if any(loc.get('file') and Path(loc['file']).resolve() != self.source.resolve() for loc in (first, tail)):
                return None
            a, b = first['offset'], tail['offset'] + tail.get('tokLen', 0)
            if not 0 <= a < b <= len(self.data):
                return None
            ancestors = next(parents for other, parents in walked if other is node)
            # A trailing object macro must not own a sibling statement outside this body
            for other, parents in walked:
                if other is node or any(p is node for p in parents) or any(other is p for p in ancestors):
                    continue
                if any(loc.get('expansionLoc', {}).get('offset') == tail['offset']
                       for loc in other.get('range', {}).values()):
                    return None
            return a, b
        def statement_end(node):
            kind = node.get('kind')
            span = envelope(node)
            if not span:
                return None
            if kind == 'CompoundStmt':
                return span
            if kind in ('IfStmt', 'ForStmt', 'WhileStmt', 'CXXForRangeStmt', 'SwitchStmt', 'LabelStmt', 'CaseStmt', 'DefaultStmt'):
                tail = statement_end(node['inner'][-1])
                return (span[0], tail[1]) if tail else None
            physical = self.statement_span(node)
            if physical:
                return physical
            a, b = span
            while b < len(self.data) and self.data[b:b+1] in (b' ', b'\t'):
                b += 1
            return (a, b+1) if self.data[b:b+1] == b';' else None
        insertions = {}
        for loop, _ in walk(root):
            kind = loop.get('kind')
            if kind not in ('ForStmt', 'WhileStmt', 'DoStmt', 'CXXForRangeStmt'):
                continue
            children = loop.get('inner', [])
            body = children[0] if kind == 'DoStmt' else children[-1]
            extent = envelope(loop)
            if body.get('kind') == 'CompoundStmt' or not extent:
                continue
            if any(t.group() == '#' for t in TOKEN.finditer(self.data[slice(*extent)].decode())):
                continue
            extent = statement_end(body)
            if not extent:
                continue
            a, b = extent
            insertions[a] = insertions.get(a, '') + '{ '
            insertions[b] = insertions.get(b, '') + ' }'
        if not insertions:
            return []
        a, b = self.span(root)
        raw = self.data[a:b]
        for offset, text in sorted(insertions.items(), reverse=True):
            raw = raw[:offset-a] + text.encode() + raw[offset-a:]
        group = self.group('loop_braces', fn, [[a, b, raw.decode()]],
            'AST-selected complete loop bodies; only compound delimiters inserted; no declarations, conditions or statements moved; physical line counts retained')
        group['preserve_line_counts'] = True
        return [group]

    def numeric_engine(self):
        if not hasattr(self, '_numeric'):
            from refactor_c_integer import Analyzer
            self._numeric = Analyzer(self.tree, self.data, self.source, self.config)
        return self._numeric

    def local_signedness(self, fn, nodes):
        from refactor_c_cleanup import ref
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):
            return []
        if not hasattr(self, '_local_sign_groups'):
            self._local_sign_groups = self.numeric_engine().type_groups()
        groups = []
        flags = self.config.get('arguments', []) + [flag for profile in self.config.get('configurations', {}).values() for flag in profile]
        batch_c = (self.source.suffix == '.c' and not any('c++' in flag or flag == '/TP' for flag in flags)
                   and not self.cpp_records_present())
        declaration_sites = {node['id']: node['loc']['offset'] for node, _ in walk(fn)
                             if node.get('kind') == 'VarDecl'
                             and type(node.get('loc', {}).get('offset')) is int}
        for proposal in self._local_sign_groups:
            if proposal['function'] != fn['name']:
                continue
            group = self.group('local_signedness', fn, proposal['edits'],
                    'Reuse same-width word-view proof; direct signed observers or signed producers with explicit unsigned ring-domain restoration; zero guards preserve bit identity; reject other observers and escaped addresses')
            if batch_c:
                writes = set(proposal.get('declaration_sites', ()))
                identifiers = {identifier for identifier, site in declaration_sites.items() if site in writes}
                if writes and len(identifiers) == len(writes):
                    regions = []
                    for identifier in identifiers:
                        regions.append(self.nodes[identifier])
                        for reference in self.refs[identifier]:
                            region = reference
                            for parent in reversed(self.parents.get(reference['id'], ())):
                                kind = parent.get('kind')
                                if kind in ('CompoundStmt', 'IfStmt', 'ForStmt', 'WhileStmt', 'DoStmt', 'SwitchStmt'):
                                    break
                                region = parent
                                if kind in ('DeclStmt', 'ReturnStmt'):
                                    break
                            regions.append(region)
                    dependencies = {declaration_sites[ref(node)] for region in regions
                                    for node, _ in walk(region) if ref(node) in declaration_sites}
                    group['signedness_batch'] = {'writes': sorted(writes),
                                                'dependencies': sorted(dependencies - writes)}
            groups.append(group)
        return groups

    def narrow_store_reuse(self, fn, nodes):
        from refactor_c_cleanup import assignment, ref, canonical
        def fingerprint(node):
            value=unwrap(node);typ=integer(value.get('type'))
            if not typ:return None
            if value.get('kind')=='IntegerLiteral':return ('constant',value.get('value'),typ)
            if value.get('kind')=='DeclRefExpr':
                identifier=ref(value);decl=self.nodes.get(identifier,{})
                if (decl.get('kind') not in ('VarDecl','ParmVarDecl') or decl.get('storageClass')
                        or not any(p.get('id')==fn['id']for p in self.parents.get(identifier,()))
                        or self.escapes(identifier) or not self.pure(value)):return None
                return ('local',identifier,typ)
            if value.get('kind') in ('BinaryOperator','UnaryOperator','CStyleCastExpr') and self.arithmetic_pure(value):
                children=[fingerprint(n)for n in value.get('inner',[])]
                if all(n is not None for n in children):return (value['kind'],value.get('opcode'),typ,tuple(children))
            return None
        edits=[]
        for first,second in zip(nodes,nodes[1:]):
            pair=assignment(first)
            if len(pair)!=2 or not self.stable_lvalue(pair[0]):continue
            if any(n.get('kind')=='MemberExpr' and self.nodes.get(n.get('referencedMemberDecl'),{}).get('isBitfield')
                    for n,_ in walk(pair[0])):continue
            target=integer(pair[0].get('type'));source=integer(unwrap(pair[1]).get('type'))
            if not target or not source or target.bits>=source.bits:continue
            if target.signed and not self.config.get('twos_complement'):continue
            if ref(pair[0]) and any(ref(n)==ref(pair[0])for n,_ in walk(pair[1])):continue
            original=fingerprint(pair[1])
            if original is None:continue
            other=assignment(second)
            if len(other)==2 and not self.stable_lvalue(other[0]):continue
            observer=other[1] if len(other)==2 else second.get('inner',[None])[0] if second.get('kind') in ('IfStmt','ReturnStmt') else None
            if not observer or not self.arithmetic_pure(observer):continue
            for value,_ in walk(observer):
                if (value.get('kind')!='CStyleCastExpr' or integer(value.get('type'))!=target
                        or fingerprint(value['inner'][0])!=original or not self.editable(value)):continue
                span=self.span(value)
                if span and not any(span[0]<b and a<span[1]for a,b,_ in edits):
                    edits.append([*span,self.text(pair[0])])
        return [self.group('narrow_store_reuse',fn,edits,
            'Adjacent stable narrowed store; identical expression over nonescaping private scalar operands; reuse stored value without changing the observer type or wrap')]if edits else []

    def numeric_domains(self, node, removed=frozenset()):
        from refactor_c_integer import COMPARE,usual,promote
        engine=self.numeric_engine();result=[]
        for n,_ in walk(node):
            if n.get('kind')=='BinaryOperator' and n.get('opcode') in COMPARE | {'<<','>>'}:
                a,b=[engine.value(c,removed) for c in n['inner']]
                if not a or not b:return None
                typ=promote(a.typ) if n['opcode'] in ('<<','>>') else usual(a.typ,b.typ)
                result.append((n['id'],typ.bits,typ.signed))
        return result

    def unsigned_promotion_casts(self, fn, nodes):
        return self.numeric_casts(fn, nodes, promotion_only=True)

    def mixed_integer_comparisons(self, observer, engine, removed=frozenset(), affected=None):
        from refactor_c_integer import COMPARE,promote
        result=set()
        constant_nodes={'IntegerLiteral','CharacterLiteral','UnaryOperator','BinaryOperator','ParenExpr',
                        'ImplicitCastExpr','CStyleCastExpr','ConstantExpr','UnaryExprOrTypeTraitExpr'}
        def signed_constant(child,value):
            if not (promote(value.typ).signed and value.bounds[0]==value.bounds[1]and 0<=value.bounds[0]<=2147483647):return False
            return all(n.get('kind')in constant_nodes or n.get('kind')=='DeclRefExpr'
                       and n.get('referencedDecl',{}).get('kind')=='EnumConstantDecl' for n,_ in walk(child))
        for node,_ in walk(observer):
            if (node.get('kind')!='BinaryOperator' or node.get('opcode')not in COMPARE
                    or affected is not None and node.get('id')not in affected):continue
            values=[engine.value(unwrap(child),removed)for child in node['inner']]
            if any(value is None for value in values):return None
            left,right=[promote(value.typ)for value in values]
            constant=any(signed_constant(child,value) for child,value in zip(node['inner'],values))
            if left.signed!=right.signed and not constant:result.add(node['id'])
        return result

    def promotion_casts(self, fn, nodes):
        return self.numeric_casts(fn, nodes, promotion_only='same_sign')

    def numeric_casts(self, fn, nodes, promotion_only=False):
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):
            return []
        from refactor_c_integer import convert,bit_normal,in_bounds,usual,promote,COMPARE
        engine=self.numeric_engine(); selected=[];occupied=[];removed=frozenset();observations=[]
        def select(edit, cast):
            selected.append(list(edit));occupied.append(self.span(cast))
            observations.append((self.span(self.literal_observer(cast, conditionals=True)), [list(edit)]))
        for cast,_ in walk(fn):
            if cast.get('kind')!='CStyleCastExpr' or not self.editable(cast):continue
            # clang can place the explicit C++ conversion inside a NoOp cast
            operand = unwrap(cast['inner'][0])
            source=integer(operand.get('type'));destination=integer(cast.get('type'))
            if not source or not destination or destination.bits<source.bits:continue
            if promotion_only == 'same_sign':
                if source.bits > 32 or destination.bits > 32 or source.signed != destination.signed:continue
            elif promotion_only and (source.signed or source.bits > 32 or destination.signed or destination.bits != 32):continue
            edit=engine.replacement(cast)
            if not edit:continue
            a,b=self.span(cast)
            if any(a<d and c<b for c,d in occupied):continue
            # an identical prvalue type needs no whole-expression range proof
            if (source == destination and operand.get('valueCategory') == 'prvalue'
                    and (operand.get('kind') == 'BinaryOperator' and operand.get('opcode') != ','
                         or operand.get('kind') == 'UnaryOperator' and operand.get('opcode') in ('+', '-', '~', '!')
                         or operand.get('kind') == 'CallExpr')):
                select(edit, cast);continue
            parent,index_expression=engine.context(cast)
            if (source.bits < destination.bits and promote(source) == destination
                    and parent and parent.get('kind') in ('BinaryOperator','UnaryOperator')
                    and parent.get('opcode') in ('+', '-', '*', '/', '%', '<<', '>>', '&', '|', '^', '~', '!', '==', '!=', '<', '>', '<=', '>=')
                    and self.arithmetic_pure(cast['inner'][0])):
                # the built-in operator already applies this exact integer promotion
                select(edit, cast);continue
            if (parent and parent.get('kind')=='ArraySubscriptExpr'
                    and parent['inner'][1].get('id')==index_expression.get('id')
                    and in_bounds(source.bounds,destination) and self.arithmetic_pure(cast['inner'][0])):
                select(edit, cast);continue
            observer=self.literal_observer(cast);parent,_=engine.context(observer)
            if not parent or parent.get('kind') in ('UnaryExprOrTypeTraitExpr','GenericSelectionExpr','ChooseExpr','TypeTraitExpr'):continue
            target=self.fixed_argument_type(observer) if parent.get('kind')=='CallExpr' else engine.sink_type(observer)
            compound=parent.get('kind')=='CompoundAssignOperator'
            if compound:target=integer(parent['inner'][0].get('type'))
            if target is None and (parent.get('kind') in ('IfStmt','WhileStmt','DoStmt','ForStmt') or parent.get('kind')=='BinaryOperator' and parent.get('opcode') in ('&&','||')):
                target=integer(observer.get('type'))
            if target is None:continue
            proposed=removed|{cast['id']};before=engine.value(observer,removed);after=engine.value(observer,proposed)
            if not before or not after or self.numeric_domains(observer,removed)!=self.numeric_domains(observer,proposed):continue
            old_mixed,new_mixed=self.mixed_integer_comparisons(observer,engine,removed),self.mixed_integer_comparisons(observer,engine,proposed)
            if old_mixed is None or new_mixed is None or not new_mixed<=old_mixed:continue
            if compound and usual(target,before.typ)!=usual(target,after.typ):continue
            if after.bounds[0]==after.bounds[1] and not in_bounds(after.bounds,target):continue
            old,new=convert(before,target,engine.twos),convert(after,target,engine.twos)
            if old.safe and new.safe and bit_normal(old.term,target.bits)==bit_normal(new.term,target.bits):
                select(edit, cast);removed=proposed
        rule = 'promotion_cast' if promotion_only == 'same_sign' else 'unsigned_promotion_cast' if promotion_only else 'numeric_casts'
        return [self.partitioned_cast_group(rule, fn, selected,
            'Existing integer-engine conversion proofs; disjoint observer scopes; unsigned anchors retained', observations)] if selected else []

    def literal_observer(self, literal, integer_boundary=False, conditionals=False):
        root = literal
        for parent in reversed(self.parents[literal['id']]):
            kind = parent.get('kind')
            if integer_boundary and integer(parent.get('type')) is None:
                break
            if (kind in ('ImplicitCastExpr','ParenExpr','CStyleCastExpr')
                    or conditionals and kind == 'ConditionalOperator'
                    or kind == 'UnaryOperator' and parent.get('opcode') in ('+','-','~','!')
                    or kind == 'BinaryOperator' and parent.get('opcode') not in ('=','&&','||',',')):
                root = parent
            else:
                break
        return root

    def literal_boundary_type(self, typ, allow_volatile=False):
        """Use declared scalar ABI types only at an unchanged conversion boundary"""
        from refactor_c_integer import Integer
        if not typ:return None
        name=typ.get('desugaredQualType',typ.get('qualType',''))
        if '_Atomic' in name or not allow_volatile and re.search(r'\bvolatile\b',name):return None
        name=' '.join(re.sub(r'\b(?:const|volatile|restrict)\b','',name).split())
        result=integer({'qualType':name})
        if result:return result
        if name in ('long','long int','signed long','signed long int','unsigned long','unsigned long int'):
            bits=self.config.get('cleanup_guard_macros',{}).get('literal_long_bits')
            if bits in (32,64):return Integer(bits,not name.startswith('unsigned'))
        return None

    def literal_operand_type(self,node):
        value=unwrap(node);kind=value.get('kind')
        if kind=='MemberExpr':
            field=self.nodes.get(value.get('referencedMemberDecl'),{})
            if not field or field.get('isBitfield'):return None
        elif kind=='DeclRefExpr':
            if value.get('referencedDecl',{}).get('kind') not in ('VarDecl','ParmVarDecl'):return None
        elif kind=='UnaryOperator' and value.get('opcode')=='*':pass
        elif kind not in ('ArraySubscriptExpr','UnaryExprOrTypeTraitExpr'):return None
        return self.literal_boundary_type(value.get('type'),allow_volatile=True)

    def fixed_argument_type(self, root, literal_boundary=False):
        from refactor_c_cleanup import ref
        engine = self.numeric_engine();parent, selected = engine.context(root)
        if not parent or parent.get('kind') != 'CallExpr':
            return None
        flags=self.config.get('arguments',[])+[a for profile in self.config.get('configurations',{}).values() for a in profile]
        if self.source.suffix.lower() in ('.cpp','.cc','.cxx','.hpp') or any('c++' in flag for flag in flags):
            return None
        decl = self.nodes.get(ref(parent['inner'][0]), {})
        name = decl.get('name', '')
        if (decl.get('kind') != 'FunctionDecl' or decl.get('variadic') or not name
                or not re.fullmatch('_?' + re.escape(name) + r'(?:@[0-9]+)?', decl.get('mangledName',name))):
            return None
        if literal_boundary:
            parameters=[n for n in decl.get('inner',[]) if n.get('kind')=='ParmVarDecl']
            for i,child in enumerate(parent.get('inner',[])[1:]):
                if child.get('id')==selected.get('id') and i<len(parameters):
                    return self.literal_boundary_type(parameters[i].get('type'))
            return None
        spelling = decl.get('type',{}).get('qualType','')
        match = re.fullmatch(r'[^()]+\(([^()]*)\)', spelling)
        if not match:
            return None
        params = match[1].split(',')
        for i, child in enumerate(parent['inner'][1:]):
            if child.get('id') == selected.get('id') and i < len(params):
                typ = params[i].strip()
                return integer(engine.aliases.get(typ, {'qualType':typ}))
        return None

    def literal_suffixes(self, fn, nodes):
        from refactor_c_integer import U32, I32, convert, bit_normal, usual, promote, COMPARE
        root = next(n for n in fn.get('inner',[]) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):
            return []
        from refactor_source import TOKEN
        prefix=self.data[self.span(fn)[0]:self.span(root)[0]].decode('utf-8')
        if any(t.lastgroup=='identifier' and t.group() in ('auto','decltype') for t in TOKEN.finditer(prefix)):
            return []
        engine = self.numeric_engine(); batches = {}; mutations = []
        def deferred(literal,reason):
            self.literal_deferrals[self.span(literal)].add(reason)
        def append(literal, observer, token):
            # keep coupled type changes in one profile-consistent expression group
            for parent in reversed(self.parents[literal['id']]):
                kind = parent.get('kind')
                if (kind in ('ImplicitCastExpr','ParenExpr','CStyleCastExpr','ConditionalOperator')
                        and integer(parent.get('type')) is not None
                        or kind == 'ImplicitCastExpr' and parent.get('castKind') == 'NullToPointer'
                        or kind == 'UnaryOperator' and parent.get('opcode') in ('+','-','~','!')
                        or kind == 'BinaryOperator' and parent.get('opcode') not in ('=',',')):
                    if self.span(parent):observer = parent
                else:break
            # An intact macro tail can hide the observer extent; keep its proved edit function-atomic
            key = self.span(observer) or self.span(fn)
            batches.setdefault(key, []).append([*self.span(literal), token[:-1]])
        def conversion_boundary(literal):
            # prove the first unchanged conversion without evaluating unrelated operands
            child = literal
            for parent in reversed(self.parents[literal['id']]):
                kind = parent.get('kind'); children = parent.get('inner', [])
                if kind in ('ImplicitCastExpr', 'ParenExpr'):
                    if kind == 'ImplicitCastExpr' and parent.get('castKind') == 'NullToPointer' and int(literal['value']) == 0:
                        return parent if self.span(parent) else None
                    if kind == 'ImplicitCastExpr' and parent.get('castKind') not in ('IntegralCast', 'NoOp'):
                        return None
                    child = parent; continue
                before = engine.value(child)
                old = literal['type']; literal['type'] = {'qualType':'int'}
                try:
                    after = engine.value(child)
                finally:
                    literal['type'] = old
                if not before or not after or not self.span(parent):return None
                target = None
                if kind == 'CStyleCastExpr':
                    target = integer(parent.get('type'))
                elif kind == 'BinaryOperator' and parent.get('opcode') in COMPARE | {'+', '-', '*', '/', '%', '&', '|', '^', '<<', '>>'}:
                    index = next((i for i,c in enumerate(children) if c.get('id') == child.get('id')), None)
                    if index is None or len(children) != 2:return None
                    other = engine.value(children[1-index])
                    other_type = other.typ if other else self.literal_operand_type(children[1-index])
                    if parent['opcode'] in ('<<', '>>'):
                        if index == 1:
                            # shift counts undergo independent integer promotions
                            from refactor_c_integer import Integer
                            target = Integer(64, True)
                        elif promote(before.typ) == promote(after.typ):target = promote(before.typ)
                    elif other_type and usual(before.typ,other_type) == usual(after.typ,other_type):
                        target = usual(before.typ,other_type)
                    elif parent['opcode'] in COMPARE and other:
                        old_domain,new_domain = usual(before.typ,other.typ),usual(after.typ,other.typ)
                        values = (convert(before,old_domain,engine.twos),convert(after,new_domain,engine.twos),
                                  convert(other,old_domain,engine.twos),convert(other,new_domain,engine.twos))
                        if all(v and v.safe for v in values):
                            a,b,c,d = values
                            if a.term == b.term and c.term == d.term:
                                return parent
                            # equality observes identical bit patterns in either same-width domain
                            if (parent['opcode'] in ('==','!=') and old_domain.bits == new_domain.bits
                                    and bit_normal(a.term,old_domain.bits) == bit_normal(b.term,new_domain.bits)
                                    and bit_normal(c.term,old_domain.bits) == bit_normal(d.term,new_domain.bits)):
                                return parent
                elif kind == 'CompoundAssignOperator' and parent.get('opcode') in ('&=', '|=', '^='):
                    # identical compute-width bits yield the same unsigned store
                    if len(children)!=2 or children[1].get('id')!=child.get('id'):return None
                    stored=self.literal_operand_type(children[0])
                    if stored and not stored.signed:
                        old_domain,new_domain=usual(stored,before.typ),usual(stored,after.typ)
                        if old_domain.bits==new_domain.bits and stored.bits<=old_domain.bits:
                            a,b=convert(before,old_domain,engine.twos),convert(after,new_domain,engine.twos)
                            if a.safe and b.safe and bit_normal(a.term,old_domain.bits)==bit_normal(b.term,new_domain.bits):
                                return parent
                elif kind == 'ConditionalOperator' and len(children) == 3:
                    index = next((i for i,c in enumerate(children) if c.get('id') == child.get('id')), None)
                    if index in (1,2):
                        other = engine.value(children[3-index])
                        other_type = other.typ if other else self.literal_operand_type(children[3-index])
                        if other_type and usual(before.typ,other_type) == usual(after.typ,other_type):
                            target = usual(before.typ,other_type)
                if target:
                    a,b = convert(before,target,engine.twos),convert(after,target,engine.twos)
                    if a.safe and b.safe and bit_normal(a.term,target.bits) == bit_normal(b.term,target.bits):
                        return parent
                return None
            return None
        def domains(node,unchanged_conditions=frozenset()):
            result = []
            for n,parents in walk(node):
                if n.get('id') in unchanged_conditions or any(p.get('id') in unchanged_conditions for p in parents):continue
                if n.get('kind') == 'BinaryOperator' and n.get('opcode') in COMPARE | {'<<','>>'}:
                    a,b = [engine.value(c,unchanged_conditions=unchanged_conditions) for c in n['inner']]
                    if not a or not b:
                        return None
                    typ = promote(a.typ) if n['opcode'] in ('<<','>>') else usual(a.typ,b.typ)
                    value=engine.value(n,unchanged_conditions=unchanged_conditions) if n['opcode'] in ('<<','>>') else None
                    constant=value.bounds[0] if value and value.safe and value.bounds[0]==value.bounds[1] else None
                    result.append((n['id'],typ.bits,typ.signed,constant))
            return result
        def same_domains(before,after):
            if before is None or after is None or len(before)!=len(after):return False
            return all(a[:3]==b[:3] or a[0]==b[0] and a[3] is not None and a[3]==b[3] for a,b in zip(before,after))
        try:
            for literal,_ in walk(fn):
                if literal.get('kind') != 'IntegerLiteral' or integer(literal.get('type')) != U32 or not self.editable(literal):
                    continue
                if any(p.get('kind') in ('LambdaExpr','CXXMethodDecl','CXXConversionDecl','CXXConstructorDecl','CXXDestructorDecl')
                       for p in self.parents[literal['id']]):
                    deferred(literal,'nested_cpp_callable');continue
                if any(p.get('kind') == 'VarDecl' and self.span(p)
                       and re.search(r'\b(?:__auto_type|auto)\b',self.text(p)) for p in self.parents[literal['id']]):
                    deferred(literal,'inferred_declaration');continue
                token = self.text(literal)
                if not re.fullmatch(r'(?:0[xX][0-9A-Fa-f]+|[0-9]+)[uU]', token):
                    continue
                value = int(literal['value']); after_type = I32 if value <= 0x7fffffff else U32 if token.lower().startswith('0x') else None
                if after_type is None:
                    deferred(literal,'literal_rank_change')
                    continue
                if after_type == U32:
                    append(literal, self.literal_observer(literal, integer_boundary=True), token);continue
                warning_observer=self.literal_observer(literal,integer_boundary=True,conditionals=True)
                affected={p['id']for p in self.parents[literal['id']]if p.get('kind')=='BinaryOperator'and p.get('opcode')in COMPARE}
                old_mixed=self.mixed_integer_comparisons(warning_observer,engine,affected=affected)
                old=literal['type'];literal['type']={'qualType':'int'}
                try:new_mixed=self.mixed_integer_comparisons(warning_observer,engine,affected=affected)
                finally:literal['type']=old
                if old_mixed is None or new_mixed is None or not new_mixed<=old_mixed:
                    deferred(literal,'comparison_sign_warning_not_proved');continue
                boundary = conversion_boundary(literal)
                if boundary is not None:
                    old = literal['type']; literal['type'] = {'qualType':'int'}
                    mutations.append((literal,old)); append(literal,boundary,token);continue
                observer = self.literal_observer(literal, integer_boundary=True, conditionals=True)
                parent,_ = engine.context(observer)
                if not parent or parent.get('kind') in ('UnaryExprOrTypeTraitExpr','GenericSelectionExpr','ChooseExpr','TypeTraitExpr'):
                    deferred(literal,'type_observer_or_missing_parent')
                    continue
                target = self.fixed_argument_type(observer,literal_boundary=True) if parent.get('kind') == 'CallExpr' else engine.sink_type(observer)
                if target is None and parent.get('kind')=='BinaryOperator' and parent.get('opcode')=='=':
                    target=self.literal_boundary_type(parent['inner'][0].get('type'),allow_volatile=True)
                if target is None and parent.get('kind')=='VarDecl':
                    target=self.literal_boundary_type(parent.get('type'),allow_volatile=True)
                compound = parent.get('kind') == 'CompoundAssignOperator'
                if compound:
                    target = integer(parent['inner'][0].get('type'))
                if target is None and parent.get('kind') in ('IfStmt','WhileStmt','DoStmt','ForStmt'):
                    target = integer(observer.get('type'))
                if target is None and parent.get('kind') == 'BinaryOperator' and parent.get('opcode') in ('&&','||'):
                    target = integer(observer.get('type'))
                if target is None and parent.get('kind') == 'ArraySubscriptExpr' and parent['inner'][1].get('id') == observer.get('id'):
                    from refactor_c_integer import Integer
                    target = Integer(64, True)
                pointer_offset = (parent.get('kind') == 'BinaryOperator' and parent.get('opcode') in ('+', '-')
                                  and self.type_name(parent).endswith('*')
                                  and any(c.get('id') == observer.get('id') for c in parent.get('inner', [])))
                if target is None and pointer_offset:
                    from refactor_c_integer import Integer
                    target = Integer(64, True)
                if target is None:
                    deferred(literal,'unmodeled_observer')
                    continue
                unchanged_conditions=frozenset(n['inner'][0]['id'] for n,_ in walk(observer)
                    if n.get('kind')=='ConditionalOperator' and len(n.get('inner',[]))==3
                    and not any(child.get('id')==literal['id'] for child,_ in walk(n['inner'][0])))
                before = engine.value(observer,unchanged_conditions=unchanged_conditions); signatures = domains(observer,unchanged_conditions)
                old = literal['type'];literal['type']={'qualType':'int'}
                after = engine.value(observer,unchanged_conditions=unchanged_conditions)
                if pointer_offset and (not before or not after or min(before.bounds[0], after.bounds[0]) < -(1 << 63)
                                       or max(before.bounds[1], after.bounds[1]) >= (1 << 63)):
                    literal['type']=old;continue
                same_domain = not compound or before and after and usual(target,before.typ) == usual(target,after.typ)
                if before and after and same_domain and same_domains(signatures,domains(observer,unchanged_conditions)):
                    a,b = convert(before,target,engine.twos),convert(after,target,engine.twos)
                    if a.safe and b.safe and (bit_normal(a.term,target.bits) == bit_normal(b.term,target.bits)
                            or a.bounds[0] == a.bounds[1] == b.bounds[0] == b.bounds[1]):
                        mutations.append((literal,old));append(literal,observer,token);continue
                literal['type']=old
                deferred(literal,'value_safety_or_domain_equivalence_not_proved')
        finally:
            for literal,typ in mutations:
                literal['type']=typ
        groups = [dict(self.group('unsigned_literal_suffix', fn, edits,
                    'Joint sequential literal-type simulation within one typed observer; full-domain values and comparison/shift domains preserved'),
                     dependency_scope=list(scope)) for scope, edits in batches.items()]
        for declaration,_ in walk(fn):
            if (declaration.get('kind') == 'VarDecl' and declaration.get('init') and self.span(declaration)
                    and any(n.get('kind') == 'InitListExpr' for n in declaration.get('inner',[]))):
                groups += self.initializer_literal_suffixes(declaration, owner=fn)
        groups += self.macro_literal_suffixes(fn)
        return groups

    def macro_literal_suffixes(self,fn):
        """Preserve literal type/value through complete nontextual macro statements"""
        from refactor_source import TOKEN
        from pathlib import Path
        from refactor_c_integer import U32,I32,Value,convert,physical_span
        facts=self.config.get('cleanup_guard_macros',{})
        if not facts.get('literal_int32') or not self.c_syntax_identity_function(fn):return []
        words={t.group() for t in TOKEN.finditer(self.text(fn)) if t.lastgroup=='identifier'}
        if words & set(facts.get('literal_position_unsafe',[])):return []
        rejected=set(facts.get('literal_unsafe',[]));shapes=facts.get('literal_parameters',{});seen=set();groups=[]
        for block,_ in walk(fn):
            if block.get('kind')!='CompoundStmt':continue
            for statement in block.get('inner',[]):
                limits=statement.get('range',{});locations=[limits.get(k,{}).get('expansionLoc',{}) for k in ('begin','end')]
                if not all('offset' in loc and 'includedFrom' not in loc
                           and ('file' not in loc or Path(loc['file']).resolve()==self.source.resolve()) for loc in locations):continue
                start=locations[0]['offset']
                if start!=locations[1]['offset'] or start in seen:continue
                seen.add(start)
                text=self.data[start:].decode('utf-8');tokens=[];level=0;opened=False;closed=False
                for token in TOKEN.finditer(text):
                    if token.lastgroup=='comment':continue
                    tokens.append(token)
                    if closed:break
                    if token.group()=='(':level+=1;opened=True
                    elif token.group()==')':
                        level-=1
                        if opened and level==0:closed=True
                if len(tokens)<4 or tokens[0].start()!=0 or tokens[0].lastgroup!='identifier' or tokens[1].group()!='(':continue
                name=tokens[0].group()
                if name in rejected or name not in shapes:continue
                depth=1;begin=2;arguments=[];end=None
                for i,token in enumerate(tokens[2:],2):
                    value=token.group()
                    if value=='(':depth+=1
                    elif value==')':
                        depth-=1
                        if depth==0:arguments.append(tokens[begin:i]);end=i;break
                    elif value==',' and depth==1:arguments.append(tokens[begin:i]);begin=i+1
                if end is None or end+1>=len(tokens) or tokens[end+1].group()!=';' or len(arguments)!=len(shapes[name]):continue
                if any(t.lastgroup=='identifier' and t.group() in rejected for arg in arguments for t in arg):continue
                finish=start+len(text[:tokens[end+1].end()].encode('utf-8'));scope=self.span(fn)
                if not scope or not scope[0]<=start<finish<=scope[1]:continue
                edits=[]
                for argument_index,argument in enumerate(arguments):
                    if len(argument)!=1 or argument[0].lastgroup!='number':continue
                    token=argument[0];value=token.group()
                    if not re.fullmatch(r'0[xX][0-9A-Fa-f]+[uU]',value) or not 0<=int(value[:-1],16)<=0xffffffff:continue
                    a=start+len(text[:token.start()].encode('utf-8'));b=start+len(text[:token.end()].encode('utf-8'))
                    number=int(value[:-1],16)
                    if number<0x80000000:
                        proofs=[]
                        for literal,parents in walk(fn):
                            if literal.get('kind')!='IntegerLiteral':continue
                            where=literal.get('range',{});first,last=where.get('begin',{}),where.get('end',{})
                            if not all(n.get('expansionLoc',{}).get('isMacroArgExpansion') for n in (first,last)):continue
                            span=physical_span(dict(range=dict(begin=first.get('spellingLoc',{}),end=last.get('spellingLoc',{}))),self.source)
                            if span!=(a,b):continue
                            proved=False
                            if integer(literal.get('type'))==U32:
                                for parent in reversed(parents):
                                    kind=parent.get('kind')
                                    if kind in ('ParenExpr','ConstantExpr') or kind=='ImplicitCastExpr' and parent.get('castKind')=='NoOp':continue
                                    if kind=='CStyleCastExpr':
                                        target=integer(parent.get('type'));twos=self.numeric_engine().twos
                                        old=convert(Value(U32,(number,number),('constant',number)),target,twos)
                                        new=convert(Value(I32,(number,number),('constant',number)),target,twos)
                                        proved=bool(old and new and old.safe and new.safe and old.bounds==new.bounds)
                                    break
                            proofs.append(proved)
                        if not (proofs and all(proofs) or not proofs and argument_index in facts.get('literal_unused',{}).get(name,[])):continue
                    edits.append([a,b,value[:-1]])
                if edits:groups.append(dict(self.group('unsigned_literal_suffix',fn,edits,
                    'Identical hexadecimal type/value or direct fixed integer cast at every expanded occurrence;unused arguments proved from definition history;complete standalone statement in every profile;nontextual balanced closure'),dependency_scope=[start,finish]))
        return groups

    def initializer_literal_suffixes(self, declaration, owner=None):
        """Preserve scalar initializer values before their fixed destination conversion"""
        from refactor_c_integer import U32, I32
        from pathlib import Path
        for contract in self.config.get('call_effect_contracts',{}).values():
            for storage in contract.get('private_storage',[]) + contract.get('storage_declarations',[]):
                relative=storage['source'];base=Path(self.config.get('project_root',self.source.parent))
                if relative.startswith('@xport/'):base=Path(__file__).resolve().parents[1];relative=relative.removeprefix('@xport/')
                if ((base/relative).resolve()==self.source.resolve()
                        and (storage.get('name')==declaration.get('name')
                             or self.text(declaration).startswith(storage['declaration'].rstrip(';')))):
                    self.blocked['contract_initializer_protected'] += 1
                    for literal,_ in walk(declaration):
                        if literal.get('kind')=='IntegerLiteral' and self.span(literal):
                            self.literal_deferrals[self.span(literal)].add('reviewed_call_storage_pin')
                    return []
        flags = self.config.get('arguments', []) + [a for v in self.config.get('configurations', {}).values() for a in v]
        if (self.source.suffix.lower() in ('.cpp','.cc','.cxx','.hpp')
                or any('++' in flag or flag == '/TP' for flag in flags)
                or not self.span(declaration)
                or re.search(r'\b(?:__auto_type|auto)\b', self.text(declaration))):return []
        children = declaration.get('inner', [])
        if not children:return []
        initializer = children[-1]; engine = self.numeric_engine(); edits = []; mutations = []
        def initializer_walk(node, parents=(), seen=None):
            seen = set() if seen is None else seen
            key = node.get('id',id(node))
            if key in seen:return
            seen.add(key);yield node,parents
            # clang stores explicit sparse-array entries among semantic filler nodes
            for child in node.get('inner',[]) + node.get('array_filler',[]):
                yield from initializer_walk(child,parents+(node,),seen)
        try:
            for literal, parents in initializer_walk(initializer):
                if literal.get('kind') != 'IntegerLiteral' or integer(literal.get('type')) != U32 or not self.editable(literal):continue
                token = self.text(literal)
                if not re.fullmatch(r'(?:0[xX][0-9A-Fa-f]+|[0-9]+)[uU]',token):continue
                root = literal
                for parent in reversed(parents):
                    if parent.get('kind') == 'InitListExpr':break
                    root = parent
                if any(n.get('kind') == 'ImplicitCastExpr' and n.get('castKind') not in
                       ('IntegralCast','NullToPointer','NoOp','IntegralToBoolean') for n,_ in walk(root)):continue
                before = engine.value(root)
                old = literal['type']; value = int(literal['value'])
                # decimal values above INT_MAX change rank but retain their initializer value
                literal['type'] = {'qualType':'int' if value <= 0x7fffffff else 'unsigned int' if token.lower().startswith('0x') else 'long long'}
                after = engine.value(root)
                direct = unwrap(root).get('id') == literal.get('id')
                if (direct or self.editable(root) and before and after and before.safe and after.safe
                        and before.bounds[0] == before.bounds[1] == after.bounds[0] == after.bounds[1]):
                    edits.append([*self.span(literal),token[:-1]]);mutations.append((literal,old))
                else:literal['type'] = old
        finally:
            for node,typ in mutations:node['type'] = typ
        if not edits:return []
        return [dict(rule='unsigned_literal_suffix',function=owner['name'] if owner else '@initializer:'+declaration['name'],
                     initializer=declaration['name'],scope_kind='local_initializer' if owner else 'initializer',edits=edits,
                     dependency_scope=list(self.span(declaration)),
                     proof='C fixed-type initializer; joint safe constant values unchanged before scalar destination conversions; no macros or inferred types')]

    def integer_identities(self, fn, nodes):
        """Remove neutral integer operations without dropping their type anchors"""
        from refactor_c_cleanup import constant, canonical
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):return []
        flags = self.config.get('arguments', []) + [a for v in self.config.get('configurations', {}).values() for a in v]
        if (self.source.suffix.lower() in ('.cpp', '.cc', '.cxx', '.hpp')
                or any('++' in flag or flag == '/TP' for flag in flags)):return []
        opaque = {'UnaryExprOrTypeTraitExpr', 'GenericSelectionExpr', 'ChooseExpr', 'TypeTraitExpr', 'TypeOfExprType', 'DecltypeType', 'StmtExpr'}
        primary = {'DeclRefExpr', 'MemberExpr', 'ArraySubscriptExpr', 'IntegerLiteral', 'CharacterLiteral', 'CStyleCastExpr'}
        complete = {'ReturnStmt', 'VarDecl', 'CallExpr', 'IfStmt', 'WhileStmt', 'DoStmt', 'ForStmt', 'SwitchStmt'}
        constants = {'IntegerLiteral', 'UnaryOperator', 'BinaryOperator', 'ParenExpr', 'ImplicitCastExpr', 'CStyleCastExpr'}
        engine = self.numeric_engine(); edits = []; occupied = []
        def spelling(node):
            return ' '.join(re.sub(r'\b(?:const|restrict)\b', '', canonical(node)).split())
        def neutral(node):
            value = unwrap(node); children = value.get('inner', [])
            if value.get('kind') != 'BinaryOperator' or len(children) != 2:return None
            left, right = children; op = value.get('opcode'); selected = None
            if op == '+' and constant(left) == 0:selected = right
            elif op in ('+', '-') and constant(right) == 0:selected = left
            elif op == '*' and constant(left) == 1:selected = right
            elif op in ('*', '/') and constant(right) == 1:selected = left
            if selected is None:return None
            operand = unwrap(selected)
            if not integer(operand.get('type')) or spelling(operand) != spelling(value):return None
            return operand
        for node, parents in walk(root):
            if (node.get('kind') != 'BinaryOperator' or node.get('opcode') not in ('+', '-', '*', '/')
                    or not integer(node.get('type')) or any(p.get('kind') in opaque for p in parents)
                    or not self.editable(node) or not self.arithmetic_pure(node)):continue
            span = self.span(node)
            if any(a < span[1] and span[0] < b for a,b in occupied):continue
            if any(n.get('kind') == 'MemberExpr' and self.nodes.get(n.get('referencedMemberDecl'), {}).get('isBitfield') for n,_ in walk(node)):continue
            operand = neutral(node); replacement = None
            if operand is not None:
                while True:
                    nested = neutral(operand)
                    if nested is None:break
                    operand = nested
                replacement = self.text(operand)
                parent = next((p for p in reversed(parents) if p.get('kind') != 'ImplicitCastExpr'), {})
                whole = parent.get('kind') in complete or parent.get('kind') == 'ParenExpr'
                if parent.get('kind') == 'BinaryOperator' and parent.get('opcode') == '=':
                    whole = parent['inner'][1].get('id') == node.get('id')
                if parent.get('kind') == 'ArraySubscriptExpr':
                    whole = unwrap(parent['inner'][1]).get('id') == node.get('id')
                if operand.get('kind') not in primary and not whole:replacement = '(' + replacement + ')'
            elif spelling(node) in ('int', 'unsigned int') and all(n.get('kind') in constants for n,_ in walk(node)):
                value = engine.value(node, set())
                if value and value.safe and value.bounds[0] == value.bounds[1] and 0 <= value.bounds[0] <= (0x7fffffff if value.typ.signed else 0xffffffff):
                    replacement = str(value.bounds[0]) + ('' if value.typ.signed else 'u')
            if replacement is not None and replacement != self.text(node):
                edits.append([*span, replacement]); occupied.append(span)
        return [self.group('integer_identities', fn, edits,
            'Identical C integer type/rank and value for neutral operators; safe singleton int/unsigned-int constant subtrees; function-atomic with numeric anchors')] if edits else []

    def unary_negations(self, fn, nodes):
        from refactor_c_cleanup import constant
        from refactor_c_integer import promote
        from refactor_source import TOKEN
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):return []
        edits = []; occupied = []
        for node, _ in walk(root):
            binary=node.get('kind')=='BinaryOperator' and node.get('opcode')=='-'
            unary=node.get('kind')=='UnaryOperator' and node.get('opcode')=='-'
            if not (binary or unary) or not self.editable(node):continue
            if unary and not self.c_syntax_identity_function(fn):continue
            if unary and any(re.search(r'\b(?:volatile|_Atomic)\b', n.get('type', {}).get('qualType', '')) for n, _ in walk(node)):continue
            if binary and constant(node['inner'][0])!=0:continue
            operand=unwrap(node['inner'][1 if binary else 0]);typ=integer(operand.get('type'))
            result=integer(node.get('type'))
            if not typ or result!=promote(typ):continue
            if binary and not result.signed or unary and result.signed:continue
            if not self.arithmetic_pure(node):
                if binary:continue
                # Both unsigned forms evaluate the unchanged operand exactly once
                if (not self.forwarding_expression(node,effects=True)
                        and (not self.c_syntax_identity_function(fn) or self.forwarding_has_opaque_control(fn))):continue
            span = self.span(node)
            if (any(a < span[1] and span[0] < b for a,b in occupied)
                    or any(t.lastgroup == 'comment' for t in TOKEN.finditer(self.text(node)))):continue
            text = self.text(operand)
            if operand.get('kind') not in ('DeclRefExpr','MemberExpr','ArraySubscriptExpr','IntegerLiteral','CharacterLiteral'):
                text = '(' + text + ')'
            edits.append([*span, '-' + text if binary else '(0 - '+text+')']);occupied.append(span)
        return [self.group('unary_negation', fn, edits,
            'Signed zero subtraction becomes unary minus; unsigned negation uses identical promoted wrapping subtraction to avoid MSVC C4146; no user conversions or qualifier effects')] if edits else []

    def parentheses(self, fn, nodes):
        from refactor_c_cleanup import canonical, constant
        from refactor_source import tokens
        root = next(n for n in fn.get('inner',[]) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):
            return []
        flags=self.config.get('arguments',[])+[a for profile in self.config.get('configurations',{}).values()for a in profile]
        cpp=self.source.suffix.lower()in('.cpp','.cc','.cxx','.hpp')or any('++'in flag or flag=='/TP'for flag in flags)
        precedence = {'||':1,'&&':2,'|':3,'^':4,'&':5,'==':6,'!=':6,'<':7,'>':7,'<=':7,'>=':7,'<<':8,'>>':8,'+':9,'-':9,'*':10,'/':10,'%':10}
        atoms = {'DeclRefExpr','MemberExpr','CallExpr','ArraySubscriptExpr','IntegerLiteral','CharacterLiteral'}
        edits=[];occupied=[];engine=self.numeric_engine()
        for node,_ in walk(fn):
            if node.get('kind') != 'ParenExpr' or not self.forwarding_editable(node):
                continue
            value=unwrap(node['inner'][0]);parent,selected=engine.context(node)
            if not parent or parent.get('kind') in ('UnaryExprOrTypeTraitExpr','GenericSelectionExpr','ChooseExpr','TypeTraitExpr'):
                continue
            if parent.get('kind')=='CallExpr' and parent['inner'][0].get('id')==selected.get('id'):
                continue
            allowed_parents={'BinaryOperator','CompoundAssignOperator','UnaryOperator','CStyleCastExpr','CallExpr','ReturnStmt','IfStmt','WhileStmt','DoStmt','ForStmt','ArraySubscriptExpr','VarDecl','ConditionalOperator'}
            if parent.get('kind') not in allowed_parents:
                continue
            if cpp and parent.get('kind')in('ReturnStmt','VarDecl')and value.get('kind')in('DeclRefExpr','MemberExpr'):
                continue
            child=node['inner'][0]
            while child.get('kind')=='ImplicitCastExpr':child=child['inner'][0]
            nested=child.get('kind')=='ParenExpr'
            safe=value.get('kind') in atoms
            if value.get('kind')=='UnaryOperator' and value.get('opcode') in ('+','-','~','!') and integer(value.get('type')):
                safe |= parent.get('kind') in ('BinaryOperator','CompoundAssignOperator','UnaryOperator','CStyleCastExpr','CallExpr','ReturnStmt','IfStmt','WhileStmt','DoStmt','VarDecl')
            if value.get('kind')=='BinaryOperator' and integer(value.get('type')):
                safe |= parent.get('kind') in ('IfStmt','WhileStmt','DoStmt','ReturnStmt')
                safe |= not cpp and parent.get('kind')=='CallExpr' and value.get('opcode') in precedence
                safe |= (not cpp and value.get('opcode') in precedence
                         and (parent.get('kind') in ('VarDecl','CompoundAssignOperator')
                              or parent.get('kind')=='BinaryOperator' and parent.get('opcode')=='='
                              and unwrap(parent['inner'][1]).get('id')==value.get('id')))
                safe |= parent.get('kind')=='BinaryOperator' and precedence.get(value.get('opcode'),0)>precedence.get(parent.get('opcode'),100)
                if (parent.get('kind')=='BinaryOperator'
                        and precedence.get(value.get('opcode'),0)>0
                        and precedence.get(value.get('opcode'))==precedence.get(parent.get('opcode'))
                        and unwrap(parent['inner'][0]).get('id')==value.get('id')):
                    # left associativity preserves the existing expression tree
                    safe = True
                if parent.get('kind')=='BinaryOperator' and parent.get('opcode') in ('<<','>>'):
                    safe = False
                if (parent.get('kind')=='BinaryOperator' and parent.get('opcode') in ('&','|','^')
                        and (value.get('opcode') in ('==','!=','<','>','<=','>=')
                             or value.get('opcode')=='-' and constant(value['inner'][0])==0)):
                    safe = False
            if not safe and not nested:
                continue
            a,b=self.span(node)
            if any(a<d and c<b for c,d in occupied):
                continue
            if not safe:
                while True:
                    inner=child['inner'][0]
                    while inner.get('kind')=='ImplicitCastExpr':inner=inner['inner'][0]
                    if inner.get('kind')!='ParenExpr':break
                    child=inner
            text=self.text(value if safe else child)
            if text is None:continue
            # retain a token boundary when removing grouping between identifiers
            if a and re.match(rb'[A-Za-z_0-9]',self.data[a-1:a]) and re.match(r'[A-Za-z_0-9]',text):
                text=' '+text
            if b<len(self.data) and re.match(rb'[A-Za-z_0-9]',self.data[b:b+1]) and re.search(r'[A-Za-z_0-9]$',text):
                text+=' '
            # punctuation must not fuse into ++, --, shifts or comment delimiters
            candidate_tokens=tokens((self.data[max(0,a-3):a]+text.encode()+self.data[b:b+3]).decode())[0]
            left=tokens(self.data[max(0,a-3):a].decode())[0]; right=tokens(self.data[b:b+3].decode())[0]
            if candidate_tokens != left + tokens(text)[0] + right:
                continue
            edits.append([a,b,text]);occupied.append((a,b))
        for node,_ in walk(fn):
            if node.get('kind')!='BinaryOperator' or node.get('opcode') not in ('<<','>>','&','|','^'):
                continue
            for operand in node.get('inner',[]):
                while operand.get('kind')=='ImplicitCastExpr':operand=operand['inner'][0]
                if (operand.get('kind')!='BinaryOperator' or not integer(operand.get('type'))
                        or not self.editable(operand)):
                    continue
                if node.get('opcode') in ('&','|','^'):
                    if not (operand.get('opcode') in ('==','!=','<','>','<=','>=')
                            or operand.get('opcode')=='-' and constant(operand['inner'][0])==0):
                        continue
                a,b=self.span(operand)
                if any(a<d and c<b for c,d in occupied):continue
                edits.append([a,b,'('+self.text(operand)+')']);occupied.append((a,b))
        if not edits:return []
        group=self.group('precedence_parentheses',fn,edits,'AST precedence/associativity and token boundaries; type observers and function designators remain opaque')
        group['neutral_syntax']=not cpp
        return [group]

    def layout_type(self, node):
        return re.sub(r'\bconst\b\s*', '', self.type_name(node))

    def vector_view(self, array):
        node = unwrap(array); path = []
        while node.get('kind') == 'MemberExpr':
            if node.get('name'):
                path.insert(0,node['name'])
            owner = unwrap(node['inner'][0]); pointer = self.layout_type(owner).endswith('*'); typ = self.layout_type(owner).rstrip(' *')
            layout = self.config.get('cleanup_layout', {})
            vector = layout.get('vectors', {}).get(typ)
            if vector and len(path) == 1 and path[0] in vector['arrays'] and self.pure(owner):
                return ('*' + self.text(owner) if pointer else self.text(owner)), typ
            view = layout.get('array_views', {}).get(typ, {}).get('.'.join(path))
            if view and self.pure(owner):
                return self.text(owner) + ('->' if pointer else '.') + view['member'], view['vector']
            node = owner
        return None

    def small_vector_copies(self, fn, nodes):
        from refactor_c_cleanup import ref
        root = next(n for n in fn.get('inner',[]) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or not self.config.get('cleanup_layout',{}).get('standard_memcpy'):
            return []
        if self.cpp_records_present():
            return []
        edits=[]
        for call, parents in walk(fn):
            if call.get('kind') != 'CallExpr' or len(call.get('inner',[])) != 4 or not parents or not self.discard_context(call,parents[-1]) or not self.editable(call):
                continue
            callee=self.nodes.get(ref(call['inner'][0]),{})
            if callee.get('kind')!='FunctionDecl' or callee.get('name')!='memcpy' or callee.get('storageClass')=='static':
                continue
            dest,src,size=[unwrap(n) for n in call['inner'][1:]]
            if not self.pure(dest) or not self.pure(src):
                continue
            if self.layout_type(dest)!=self.layout_type(src) or not re.search(r'\[\s*3\s*\]$',self.layout_type(dest)):
                continue
            d,s=self.vector_view(dest),self.vector_view(src)
            if (size.get('kind')!='UnaryExprOrTypeTraitExpr' or size.get('name')!='sizeof'
                    or not size.get('inner') or self.text(unwrap(size['inner'][0]))!=self.text(dest)):
                continue
            if d and s and d[1]==s[1] and len(self.config['cleanup_layout']['vectors'][d[1]]['components'])==3:
                text=d[0]+' = '+s[0]+';'
            else:
                element=integer({'qualType':re.sub(r'\[\s*3\s*\]$','',self.layout_type(dest))})
                if not element or element.bits!=32 or element.signed and not self.config.get('twos_complement'):
                    continue
                text='\n'.join(self.text(dest)+'['+str(i)+'] = '+self.text(src)+'['+str(i)+'];' for i in range(3))
                if parents[-1].get('kind') not in ('CompoundStmt','CaseStmt','DefaultStmt','LabelStmt'):
                    text='{\n'+text+'\n}'
            edits.append([*self.statement_span(call),text])
        return [self.group('small_vector_copy',fn,edits,'Standard standalone memcpy of one complete 3-lane vector becomes pinned native vector-view assignment; no padding or value conversion')] if edits else []

    def discard_context(self, node, parent):
        kind = parent.get('kind')
        children = parent.get('inner', [])
        if kind in ('CaseStmt', 'DefaultStmt', 'LabelStmt'):
            ancestors=self.parents.get(parent.get('id'),())
            return bool(ancestors)and self.discard_context(parent,ancestors[-1])
        if kind=='CompoundStmt':
            ancestors=self.parents.get(parent.get('id'),())
            return not (ancestors and ancestors[-1].get('kind')=='StmtExpr' and children
                        and children[-1].get('id')==node.get('id'))
        if kind=='ParenExpr' or kind=='BinaryOperator' and parent.get('opcode')==',':
            flags=self.config.get('arguments',[])+[a for profile in self.config.get('configurations',{}).values()for a in profile]
            if kind=='BinaryOperator':
                if self.source.suffix.lower()in('.cpp','.cc','.cxx')or any('++'in flag or flag=='/TP'for flag in flags):return False
                if children and children[0].get('id')==node.get('id'):return True
            ancestors=self.parents.get(parent.get('id'),())
            return bool(ancestors)and self.discard_context(parent,ancestors[-1])
        if kind=='ForStmt' and len(children)==5 and any(children[i].get('id')==node.get('id')for i in(0,3)):
            return True
        bodies = children[-2:] if kind == 'IfStmt' and parent.get('hasElse') else children[-1:]
        if kind == 'DoStmt':
            bodies = children[:1]
        return kind in ('IfStmt', 'ForStmt', 'WhileStmt', 'DoStmt') and any(n.get('id') == node.get('id') for n in bodies)

    def identical_assignment_arms(self, fn, nodes):
        from refactor_c_cleanup import canonical
        from refactor_source import tokens
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or not self.c_syntax_identity_function(fn):
            return []
        opaque = {'StmtExpr', 'GenericSelectionExpr', 'ChooseExpr', 'TypeTraitExpr',
                  'UnaryExprOrTypeTraitExpr', 'CompoundLiteralExpr', 'StringLiteral', 'PredefinedExpr'}

        def pure_condition(node):
            if not self.editable(node) or re.search(r'\b(?:volatile|_Atomic|float|double|_Complex)\b', canonical(node)):
                return False
            if self.pure(node):
                return True
            if node.get('kind') in ('ParenExpr', 'ImplicitCastExpr'):
                return all(pure_condition(n) for n in node.get('inner', []))
            if (node.get('kind') == 'BinaryOperator'
                    and node.get('opcode') in ('==', '!=', '<', '>', '<=', '>=', '&&', '||')):
                return all(pure_condition(n) for n in node.get('inner', []))
            return (node.get('kind') == 'UnaryOperator' and node.get('opcode') == '!'
                    and all(pure_condition(n) for n in node.get('inner', [])))

        def fingerprint(node):
            if node.get('kind') == 'ParenExpr' and len(node.get('inner', [])) == 1:
                return fingerprint(node['inner'][0])
            return (node.get('kind'), canonical(node), node.get('valueCategory'),
                    node.get('opcode'), node.get('castKind'), node.get('value'),
                    node.get('isArrow'), node.get('isPostfix'),
                    node.get('referencedDecl', {}).get('id'), node.get('referencedMemberDecl'),
                    tuple(fingerprint(n) for n in node.get('inner', [])))

        edits = []
        for node, parents in walk(root):
            if node.get('kind') != 'ConditionalOperator' or not self.editable(node):
                continue
            if any(p.get('kind') in opaque for p in parents):
                continue
            outer = node
            for parent in reversed(parents):
                if parent.get('kind') != 'ParenExpr':
                    break
                outer = parent
            ancestors = self.parents.get(outer.get('id'), ())
            if (not ancestors or ancestors[-1].get('kind') not in (
                    'CompoundStmt', 'CaseStmt', 'DefaultStmt', 'LabelStmt',
                    'IfStmt', 'ForStmt', 'WhileStmt', 'DoStmt')
                    or not self.discard_context(outer, ancestors[-1])):
                continue
            children = node.get('inner', [])
            if len(children) != 3 or not pure_condition(children[0]):
                continue
            arms = [unwrap(n) for n in children[1:]]
            if any(not (n.get('kind') == 'BinaryOperator' and n.get('opcode') == '='
                        or n.get('kind') == 'CompoundAssignOperator') for n in arms):
                continue
            if any(n.get('kind') in opaque
                   or re.search(r'\b(?:volatile|_Atomic|float|double|_Complex)\b', canonical(n))
                   for arm in arms for n, _ in walk(arm)):
                continue
            spellings = [[t for t in tokens(self.text(arm))[0] if t not in ('(', ')')] for arm in arms]
            if fingerprint(arms[0]) != fingerprint(arms[1]) or spellings[0] != spellings[1]:
                continue
            edit = self.syntax_identity_edit(node, self.text(arms[0]))
            if edit and not any(edit[0] < b and a < edit[1] for a, b, _ in edits):
                edits.append(edit)
        return [self.group('identical_assignment_arms', fn, edits,
            'Discarded C statement/control body/for slot with pure nonvolatile comparison/truth condition; identical assignment AST/declarations/tokens; retain one assignment and its calls; opaque/value-observed/macro/C++ cases rejected')] if edits else []

    def discard_assignment_parentheses(self, fn, nodes):
        from refactor_source import tokens
        root=next(n for n in fn.get('inner',[]) if n.get('kind')=='CompoundStmt')
        if nodes is not root.get('inner') or not self.c_syntax_identity_function(fn):return []
        # Column observers can follow a changed statement on the same line
        if self._source_location_observer:return []
        spelling=self.data[slice(*self.span(fn))]
        if any(marker in spelling for marker in (b'\\\n',b'\\\r\n',b'??/')):return []
        edits=[]
        for node,parents in walk(fn):
            if (node.get('kind')!='ParenExpr' or not parents
                    or not self.discard_context(node,parents[-1]) or not self.span(node)):continue
            value=unwrap(node['inner'][0])
            if not (value.get('kind')=='BinaryOperator'and value.get('opcode')=='='
                    or value.get('kind')=='CompoundAssignOperator'):continue
            start,end=self.span(node)
            if self.data[start:start+1]!=b'(' or self.data[end-1:end]!=b')':continue
            edits.extend([[start,start+1,''],[end-1,end,'']])
        runs=[]
        for edit in sorted(edits,key=lambda item:item[0]):
            if runs and runs[-1][1]==edit[0]:runs[-1][1]=edit[1]
            else:runs.append([edit[0],edit[1],edit])
        for start,end,first in runs:
            left=self.data[max(0,start-3):start]
            right=self.data[end:end+3]
            def word_byte(part):
                return bool(part) and (part.isalnum() or part in (b'_',b'\\') or part[0]>=128)
            separate=word_byte(left[-1:]) and word_byte(right[:1])
            if not separate:
                try:
                    before,after=left.decode('utf-8'),right.decode('utf-8')
                    separate=tokens(before+after)[0]!=tokens(before)[0]+tokens(after)[0]
                except UnicodeDecodeError:
                    separate=True
            if separate:first[2]=' '
        return [self.group('discarded_assignment_parentheses',fn,edits,
            'Only physical delimiters of discarded built-in C assignment statements; separators prevent neighboring token joins; preserve operand/macro/comment bytes, lines, stores and calls; observers, expanded/continued spellings, GNU value tails and C++ retained')]if edits else []

    def discard_assignments(self, fn, nodes):
        from refactor_c_cleanup import canonical
        root=next(n for n in fn.get('inner',[]) if n.get('kind')=='CompoundStmt')
        if nodes is not root.get('inner'):return []
        flags=self.config.get('arguments',[])+[a for profile in self.config.get('configurations',{}).values()for a in profile]
        if self.source.suffix.lower()in('.cpp','.cc','.cxx','.hpp')or any('++'in flag or flag=='/TP'for flag in flags):return []
        edits=[]
        for cast,parents in walk(fn):
            if (cast.get('kind')!='CStyleCastExpr' or canonical(cast)!='void' or not parents
                    or not self.discard_context(cast,parents[-1]) or self.void_cast_prefix(cast)is None
                    or not self.editable(cast)):
                continue
            value=unwrap(cast['inner'][0])
            if not (value.get('kind')=='BinaryOperator'and value.get('opcode')=='='
                    or value.get('kind')=='CompoundAssignOperator'):
                continue
            outer=cast
            for parent in reversed(parents):
                if parent.get('kind')!='ParenExpr'or not self.editable(parent):break
                outer=parent
            start,end=self.span(outer)
            if any(start<b and a<end for a,b,_ in edits):continue
            edits.append([start,end,self.text(value)])
        return [self.group('discard_void_assignment',fn,edits,
            'Discarded built-in C assignment result; unchanged assignment bytes/evaluation/store effects; GNU value tails, macros, suppression-only reads and C++ operators retained')]if edits else []

    def dead_local_values(self, fn, nodes):
        from refactor_c_cleanup import assignment, canonical, constant, ref
        from refactor_c_flow import ValueFlow
        root=next(n for n in fn.get('inner',[]) if n.get('kind')=='CompoundStmt')
        if nodes is not root.get('inner'):return []
        if self.config.get('twos_complement')is not True:return []
        flags=self.config.get('arguments',[])+[a for profile in self.config.get('configurations',{}).values()for a in profile]
        if self.source.suffix.lower()in('.cpp','.cc','.cxx','.hpp')or any('++'in flag or flag=='/TP'for flag in flags):return []
        if re.search(r'\b(?:__(?:LINE|COUNTER)__|__typeof__|__typeof|typeof|typeof_unqual|__auto_type)\b',self.text(fn)):return []
        opaque={'StmtExpr','GenericSelectionExpr','ChooseExpr','TypeOfExprType','IndirectGotoStmt','SEHTryStmt','CoroutineBodyStmt'}
        if any(n.get('kind')in opaque for n,_ in walk(fn)):return []
        flow=self.value_flow(fn)
        if not flow.valid:return []
        all_declarations={n['id']:n for n,_ in walk(fn)if n.get('kind')=='VarDecl'}
        locals={}
        for decl,_ in walk(fn):
            if (decl.get('kind')!='VarDecl' or decl.get('storageClass') or decl.get('tlsKind')
                    or re.search(r'\b(?:const|volatile|_Atomic)\b',canonical(decl))
                    or any(n.get('kind','').endswith('Attr') for n in decl.get('inner',[]))):continue
            ident=decl['id'];scalar=integer(decl.get('type'))is not None
            if not all(self.span(u) for u in self.refs[ident]):continue
            if scalar:
                if self.escapes(ident):continue
                known=True
                for use in self.writes(ident):
                    parents=list(self.parents[use['id']])
                    while parents and parents[-1].get('kind')in('ParenExpr','ImplicitCastExpr'):parents.pop()
                    if not parents or parents[-1]['id']not in flow.nodes:known=False;break
                if not known:continue
            elif ('*'in canonical(decl)or '['in canonical(decl)or self.declaration_edit(ident)is None):continue
            locals[ident]=(decl,scalar)
        def statement(node):
            parents=self.parents.get(node.get('id'),())
            if not parents or parents[-1].get('kind')!='CompoundStmt'or not self.editable(node):return None
            return self.statement_span(node)
        def inline_root(node):
            value=unwrap(node);member=False
            while value.get('kind')in('MemberExpr','ArraySubscriptExpr'):
                if re.search(r'\b(?:volatile|_Atomic)\b',canonical(value)):return None
                if value['kind']=='MemberExpr':
                    if value.get('isArrow'):return None
                    member=True;value=unwrap(value['inner'][0])
                else:
                    base=unwrap(value['inner'][0]);index=constant(value['inner'][1])
                    bound=re.search(r'\[\s*(\d+)\s*\]$',self.type_name(base))
                    if not bound or '*'in self.type_name(base)or index is None or not 0<=index<int(bound[1]):return None
                    member=True;value=base
            ident=ref(value)
            return ident if member and ident in locals and not locals[ident][1] else None
        def pure_integer(node):
            return (integer(node.get('type'))is not None and self.arithmetic_pure(node)
                    and not any(n.get('castKind')in('PointerToIntegral','IntegralToPointer','AddressSpaceConversion') for n,_ in walk(node)))
        sinks={}
        for cast,parents in walk(fn):
            if (cast.get('kind')!='CStyleCastExpr'or canonical(cast)!='void'or not parents
                    or self.void_cast_prefix(cast)is None or not self.editable(cast)
                    or not self.discard_context(cast,parents[-1])):continue
            value=unwrap(cast['inner'][0]);ident=ref(value)or inline_root(value)
            if ident not in locals or not self.arithmetic_pure(value):continue
            if not locals[ident][1]and value.get('kind')=='DeclRefExpr':continue
            outer=cast
            for parent in reversed(parents):
                if parent.get('kind')!='ParenExpr'or not self.editable(parent):break
                outer=parent
            span=statement(outer)
            if span:
                ids={n['id'] for n,_ in walk(value)if n.get('kind')=='DeclRefExpr'and ref(n)==ident}
                sinks.setdefault(ident,[]).append((span,ids))
        candidates={};initializers={};definitions={};record_stores={}
        for node in flow.nodes.values():
            if node.get('kind')=='DeclStmt':
                decls=[n for n in node.get('inner',[])if n.get('kind')=='VarDecl']
                for decl in decls:
                    ident=decl['id']
                    if ident not in locals or not locals[ident][1]:continue
                    definitions.setdefault(ident,[]).append(node)
                    if len(decls)!=1 or not decl.get('init')or not decl.get('inner'):continue
                    rhs=decl['inner'][-1];span=statement(node);uses=flow.reads(node,ident)
                    if span and pure_integer(rhs)and uses is not None and not any(ref(n)==ident for n,_ in walk(rhs)):
                        position=decl.get('loc',{}).get('offset');value_span=self.span(rhs)
                        if position is None or value_span is None:continue
                        name_end=position+len(decl['name'].encode())
                        from refactor_source import tokens
                        if tokens(self.data[name_end:value_span[0]].decode())[0]!=['=']:continue
                        candidates[node['id']]=(span,uses);initializers[node['id']]=(ident,name_end,value_span[1])
                continue
            pair=assignment(node)
            if len(pair)!=2:
                if node.get('kind')=='CompoundAssignOperator'or node.get('kind')=='UnaryOperator'and node.get('opcode')in('++','--'):
                    ident=ref(node.get('inner',[{}])[0])
                    if ident in locals and locals[ident][1]:definitions.setdefault(ident,[]).append(node)
                continue
            lhs,rhs=pair;ident=ref(lhs);span=statement(node)
            if ident in locals and locals[ident][1]:
                definitions.setdefault(ident,[]).append(node);uses=flow.reads(node,ident)
                if span and pure_integer(rhs)and uses is not None and not any(ref(n)==ident for n,_ in walk(rhs)):
                    candidates[node['id']]=(span,uses)
            else:
                ident=inline_root(lhs)
                if (ident and span and pure_integer(lhs)and pure_integer(rhs)
                        and not any(ref(n)==ident for n,_ in walk(rhs))):
                    record_stores.setdefault(ident,[]).append((span,node))
        record_groups={}
        for ident,stores in record_stores.items():
            if ident not in sinks:continue
            spans=[span for span,_ in stores]+[span for span,_ in sinks[ident]]
            if all(any(a<=self.span(u)[0]and self.span(u)[1]<=b for a,b in spans)for u in self.refs[ident]):
                record_groups[ident]=spans
        sink_candidates={}
        for ident,items in sinks.items():
            if not locals[ident][1]:continue
            for index,(span,ids)in enumerate(items):
                producers=[];valid=True
                for node in definitions.get(ident,[]):
                    uses=flow.reads(node,ident)
                    if uses is None:valid=False;break
                    if uses&ids:producers.append(node['id'])
                if valid and producers:sink_candidates[ident,index]=(span,set(producers))
        selected=set(candidates);selected_sinks=set(sink_candidates);selected_records=set(record_groups)
        read_refs={}
        for ident in all_declarations:
            writes=self.writes(ident);write_ids={u['id']for u in writes};self_updates=[]
            for use in writes:
                parents=list(self.parents[use['id']])
                while parents and parents[-1].get('kind')in('ParenExpr','ImplicitCastExpr'):parents.pop()
                pair=assignment(parents[-1])if parents else []
                if len(pair)==2 and self.arithmetic_pure(pair[1]):self_updates.append(self.span(pair[1]))
            read_refs[ident]={u['id']for u in self.refs[ident]if u['id']not in write_ids and not any(
                p and self.span(u)and p[0]<=self.span(u)[0]and self.span(u)[1]<=p[1]for p in self_updates)}
        protected=set()
        def covered(identifiers,spans):
            return all(self.span(self.nodes[u])and any(a<=self.span(self.nodes[u])[0]and self.span(self.nodes[u])[1]<=b
                       for a,b in spans)for u in identifiers)
        def touches(identifiers,spans):
            return any(self.span(self.nodes[u])and any(a<=self.span(self.nodes[u])[0]and self.span(self.nodes[u])[1]<=b
                       for a,b in spans)for u in identifiers)
        # prune observers and producers together before erasing either
        while True:
            spans=[span for k in selected_records for span in record_groups[k]]+[candidates[k][0]for k in selected]+[sink_candidates[k][0]for k in selected_sinks]
            for ident,reads in read_refs.items():
                if not reads or not covered(reads,spans):continue
                binding_gone=covered({u['id']for u in self.refs[ident]},spans)and (
                    self.declaration_edit(ident)is not None or any(k in selected and v[0]==ident for k,v in initializers.items()))
                if not binding_gone:protected.update(reads)
            kept={k for k in selected if covered(candidates[k][1],spans)and not touches(protected,[candidates[k][0]])}
            kept_sinks={k for k in selected_sinks if sink_candidates[k][1]<=kept and not touches(protected,[sink_candidates[k][0]])}
            kept_records={k for k in selected_records if not touches(protected,record_groups[k])}
            if kept==selected and kept_sinks==selected_sinks and kept_records==selected_records:break
            selected,selected_sinks,selected_records=kept,kept_sinks,kept_records
        edits=[[*span,'']for k in selected_records for span in record_groups[k]]
        spans=[(a,b)for a,b,_ in edits]+[candidates[k][0]for k in selected]+[sink_candidates[k][0]for k in selected_sinks]
        for key in selected:
            span=candidates[key][0]
            if key in initializers:
                ident,start,end=initializers[key]
                # a dead initializer does not make later uses of its binding dead
                if not all(any(a<=self.span(u)[0]and self.span(u)[1]<=b for a,b in spans)for u in self.refs[ident]):span=(start,end)
            edits.append([*span,''])
        edits.extend([*sink_candidates[k][0],'']for k in selected_sinks)
        removable={ident for ident in locals if self.refs[ident]and all(
            any(a<=self.span(u)[0]and self.span(u)[1]<=b for a,b,_ in edits)for u in self.refs[ident])}
        declarations={}
        for ident in removable:
            edit=self.declaration_edit(ident,removable)
            if edit and not any(edit[0]<b and a<edit[1] for a,b,_ in edits):declarations[tuple(edit[:2])]=edit
        edits.extend(declarations.values())
        return [self.group('dead_local_values',fn,sorted(edits),
            'Complete CFG local-value reads; only pure integer definitions with no live observers; void sinks require all reaching producers removed; inline record stores require every reference covered; aliases/calls/attributes/volatile/type observers retained')]if edits else []

    def arithmetic_pure(self, node, *, dereferences=False):
        from refactor_c_cleanup import canonical
        allowed = {'DeclRefExpr', 'MemberExpr', 'ArraySubscriptExpr', 'ImplicitCastExpr', 'ParenExpr',
                   'IntegerLiteral', 'CStyleCastExpr', 'BinaryOperator', 'UnaryOperator'}
        for n, _ in walk(node):
            if (n.get('kind') not in allowed or re.search(r'\b(volatile|_Atomic)\b', canonical(n))
                    or re.search(r'\b(float|double|_Complex)\b', canonical(n))
                    or n.get('castKind') == 'UserDefinedConversion'):
                return False
            if n.get('kind') == 'BinaryOperator' and n.get('opcode') not in ('+', '-', '*', '/', '%', '&', '|', '^', '<<', '>>', '==', '!=', '<', '>', '<=', '>='):
                return False
            if (n.get('kind') == 'UnaryOperator' and n.get('opcode') not in ('+', '-', '~', '!')
                    and not (dereferences and n.get('opcode') == '*')):
                return False
        return self.editable(node)

    def converted_text(self, node, temporary):
        from refactor_c_cleanup import canonical
        src, dst = integer(unwrap(node).get('type')), integer(temporary.get('type'))
        text = self.text(node)
        if text is None:
            if not self.forwarding_editable(node):return None
            text = self.data[slice(*self.forwarding_source_span(node))].decode('utf-8')
        if src and dst:
            if (src.bits, src.signed) == (dst.bits, dst.signed):
                return '(' + text + ')'
            return '(' + temporary['type']['qualType'] + ')(' + text + ')'
        return '(' + text + ')' if canonical(unwrap(node)) == canonical(temporary) else None

    def reviewed_call(self, node):
        """Use a pinned scalar-only call effect contract, never a spelling heuristic"""
        from refactor_c_cleanup import ref, canonical
        node = unwrap(node)
        if node.get('kind') != 'CallExpr' or not node.get('inner'):return None
        callee = self.nodes.get(ref(node['inner'][0]), {})
        contract = self.config.get('call_effect_contracts', {}).get(callee.get('name'), {})
        if (contract.get('effect') not in ('pure','isolated') or callee.get('kind') != 'FunctionDecl'
                or canonical(callee) != contract.get('signature')
                or not integer(node.get('type'))
                or any(not integer(n.get('type')) and not (
                    i in contract.get('read_only_arguments', [])
                    and self.type_name(n).endswith('*')
                    and not re.search(r'\b(?:volatile|_Atomic)\b', canonical(n)))
                    for i, n in enumerate(node['inner'][1:]))
                or callee.get('storageClass') == 'static'
                or not re.fullmatch('_?' + re.escape(callee.get('name','')) + r'(?:@[0-9]+)?', callee.get('mangledName',callee.get('name','')))
                or any(n.get('kind') == 'CompoundStmt' for n in callee.get('inner', []))):
            return None
        if 'effect_conditions' in contract:
            from refactor_c_cleanup import valid_effect_conditions
            arguments = node['inner'][1:];conditions = contract['effect_conditions']
            if not valid_effect_conditions(conditions, len(arguments)):return None
            engine = self.numeric_engine()
            values = {}
            for clause in conditions:
                proved = False
                for term in clause:
                    index = term['argument']
                    if index not in values:
                        from refactor_c_integer import convert
                        argument = arguments[index];target = integer(argument.get('type'))
                        unsupported = any(n.get('kind') == 'ImplicitCastExpr'
                                          and n.get('castKind') not in ('NoOp','LValueToRValue','IntegralCast') for n,_ in walk(argument))
                        raw = None if unsupported else engine.value(argument)
                        values[index] = convert(raw,target,engine.twos) if raw and target else None
                    value = values[index];excluded = term['not_equal']
                    if value and value.safe and (excluded < value.bounds[0] or excluded > value.bounds[1]):
                        proved = True;break
                if not proved:return None
        return contract

    def forwarding_source_span(self, node):
        span = self.span(node)
        if span:return span
        points = []
        for key in ('begin', 'end'):
            loc = node.get('range', {}).get(key, {})
            point = loc.get('expansionLoc', loc)
            if 'offset' not in point:return None
            points.append(point['offset'] + (point.get('tokLen', 0) if key == 'end' else 0))
        return tuple(points) if 0 <= points[0] < points[1] <= len(self.data) else None

    def forwarding_editable(self, node):
        """Move intact null macro atoms only; never edit their expanded children"""
        if self.editable(node):return True
        from pathlib import Path
        span = self.forwarding_source_span(node)
        if not span or self.source.suffix.lower() not in ('.c', '.h'):return False
        text = self.data[slice(*span)].decode('utf-8')
        from refactor_source import TOKEN
        if any(t.lastgroup == 'comment' or t.group() == '#' for t in TOKEN.finditer(text)):return False
        for parent in self.parents.get(node.get('id'), ()):
            if parent.get('kind') == 'FunctionDecl' and '#' in (self.text(parent) or ''):return False
        atoms = {}; invalid = set()
        for child, _ in walk(node):
            bounds = child.get('range', {})
            first, last = (bounds.get(k, {}) for k in ('begin', 'end'))
            begin, end = first.get('expansionLoc'), last.get('expansionLoc')
            if not begin or not end or begin.get('offset') != end.get('offset'):continue
            offset = begin.get('offset'); length = begin.get('tokLen', 0)
            if offset is None or not length or not span[0] <= offset < offset + length <= span[1]:return False
            if any(loc.get('isMacroArgExpansion') or loc.get('file') and Path(loc['file']).resolve() != self.source.resolve()
                   for loc in (begin, end)):return False
            token = self.data[offset:offset + length].decode('utf-8')
            if not re.fullmatch(r'[A-Za-z_]\w*', token):return False
            if self.data[offset + length:].lstrip().startswith(b'('):return False
            if any(str(loc.get('spellingLoc', {}).get('file', '')).startswith('<') for loc in (first, last)):return False
            kind = child.get('kind')
            if (kind not in ('IntegerLiteral', 'ParenExpr', 'CStyleCastExpr', 'ImplicitCastExpr')
                    or kind == 'IntegerLiteral' and child.get('value') != '0'
                    or child.get('castKind') == 'UserDefinedConversion'):
                invalid.add(offset)
            atoms[offset] = length
        if not atoms or invalid:return False
        for child, _ in walk(node):
            if not child.get('range') or self.span(child):continue
            for loc in child['range'].values():
                expanded = loc.get('expansionLoc')
                if expanded and expanded.get('offset') not in atoms:return False
                if 'spellingLoc' in loc and not expanded:return False
        return True

    def forwarding_expression(self, node, effects=False):
        """Pure scalar arithmetic plus reviewed calls with independent private state"""
        calls = [n for n, _ in walk(node) if n.get('kind') == 'CallExpr']
        if not calls and self.arithmetic_pure(node):return True
        if self.source.suffix.lower() not in ('.c', '.h'):return False
        isolated = 0
        def check(value):
            nonlocal isolated
            from refactor_c_cleanup import canonical
            if (re.search(r'\b(?:volatile|_Atomic|float|double|_Complex)\b', canonical(value))
                    or value.get('castKind') == 'UserDefinedConversion'):return False
            if value.get('kind') == 'CallExpr':
                contract = self.reviewed_call(value)
                if not contract:return False
                if contract['effect'] == 'isolated':
                    isolated += 1
                    if not effects or isolated > 1:return False
                return all(check(n) for n in value['inner'][1:])
            if (value.get('kind')=='ConditionalOperator' and len(value.get('inner',[]))==3
                    or value.get('kind')=='BinaryOperator' and value.get('opcode') in ('&&','||')):
                return bool(integer(value.get('type'))) and all(check(n) for n in value['inner'])
            if value.get('kind') in ('ImplicitCastExpr', 'ParenExpr', 'CStyleCastExpr', 'BinaryOperator', 'UnaryOperator'):
                if (value.get('kind') == 'BinaryOperator' and value.get('opcode') not in
                        ('+', '-', '*', '/', '%', '&', '|', '^', '<<', '>>', '==', '!=', '<', '>', '<=', '>=')):return False
                if value.get('kind') == 'UnaryOperator' and value.get('opcode') not in ('+', '-', '~', '!'):return False
                return all(check(n) for n in value.get('inner', []))
            if value.get('kind') in ('IntegerLiteral', 'DeclRefExpr', 'MemberExpr', 'ArraySubscriptExpr'):
                return all(check(n) for n in value.get('inner', []))
            return self.arithmetic_pure(value)
        return self.forwarding_editable(node) and check(node)

    def direct_call(self, expression):
        value=unwrap(expression)
        while value.get('kind')=='CStyleCastExpr' and integer(value.get('type')):
            value=unwrap(value['inner'][0])
        return value if value.get('kind')=='CallExpr' else None

    def unconditional_occurrence(self, occurrence, expression):
        scope=self.span(expression)
        for parent in self.parents.get(occurrence['id'],()):
            span=self.span(parent)
            if not scope or not span or not scope[0]<=span[0]<=span[1]<=scope[1]:continue
            if (parent.get('kind')=='ConditionalOperator'
                    or parent.get('kind')=='BinaryOperator' and parent.get('opcode') in ('&&','||')):
                test=self.span(parent['inner'][0]);use=self.span(occurrence)
                if not test or not use or not test[0]<=use[0]<use[1]<=test[1]:return False
        return True

    def single_call_argument_observer(self, expression, occurrences):
        """Keep forwarded reads before the sole unknown call, including arithmetic consumers"""
        calls = [node for node, _ in walk(expression) if node.get('kind') == 'CallExpr']
        if len(calls) != 1:
            return False
        call = calls[0]
        arguments = call.get('inner', [])[1:]
        argument_ids = {node.get('id') for arg in arguments for node, _ in walk(arg)}
        if not occurrences or any(node.get('id') not in argument_ids for node in occurrences):
            return False
        if not all(self.pure(arg) or self.arithmetic_pure(arg) for arg in arguments):
            return False
        def pure_shell(node):
            if node.get('id') == call.get('id'):
                return all(self.pure(n) or self.arithmetic_pure(n) for n in node.get('inner', [])[:1])
            kind = node.get('kind')
            if kind in ('ImplicitCastExpr', 'ParenExpr', 'CStyleCastExpr'):
                return all(pure_shell(n) for n in node.get('inner', []))
            if kind == 'BinaryOperator' and node.get('opcode') in ('+', '-', '*', '/', '%', '&', '|', '^', '<<', '>>', '==', '!=', '<', '>', '<=', '>=', '&&', '||'):
                return all(pure_shell(n) for n in node.get('inner', []))
            if kind == 'UnaryOperator' and node.get('opcode') in ('+', '-', '~', '!'):
                return all(pure_shell(n) for n in node.get('inner', []))
            if kind == 'ConditionalOperator':
                return all(pure_shell(n) for n in node.get('inner', []))
            return self.pure(node) or self.arithmetic_pure(node)
        return pure_shell(expression)

    def lane(self, node):
        from refactor_c_cleanup import constant
        node = unwrap(node)
        for name, layout in self.config.get('cleanup_layout', {}).get('vectors', {}).items():
            if node.get('kind') == 'MemberExpr' and node.get('name') in layout['components']:
                base = unwrap(node['inner'][0])
                while base.get('kind') == 'MemberExpr' and not base.get('name'):
                    base = unwrap(base['inner'][0])
                if self.layout_type(base).rstrip(' *') == name:
                    return base, layout['components'].index(node['name']), layout
            if node.get('kind') == 'ArraySubscriptExpr':
                array = unwrap(node['inner'][0])
                if array.get('kind') != 'MemberExpr' or array.get('name') not in layout['arrays']:
                    continue
                base = unwrap(array['inner'][0]); index = constant(node['inner'][1])
                if self.layout_type(base).rstrip(' *') == name and index is not None and 0 <= index < len(layout['components']):
                    return base, index, layout
        return None

    def component_view(self, node):
        from refactor_c_cleanup import constant
        value = unwrap(node)
        lane = self.lane(value)
        if lane and self.pure(value):
            owner = lane[0]; typ = self.layout_type(owner)
            return ('*' + self.text(owner) if typ.endswith('*') else self.text(owner)), typ.rstrip(' *'), lane[1]
        if value.get('kind') == 'ArraySubscriptExpr' and self.pure(value):
            view = self.vector_view(unwrap(value['inner'][0]))
            index = constant(value['inner'][1])
            if view and index in (0, 1, 2):
                return *view, index
        return None

    def named_vector_components(self, fn, nodes):
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or self.cpp_records_present():
            return []
        edits = []
        macros = set(self.config.get('cleanup_macro_names', []))
        macros.update(m.decode() for m in re.findall(rb'(?m)^\s*#\s*define\s+([A-Za-z_]\w*)', self.data))
        for node, _ in walk(root):
            if node.get('kind') != 'ArraySubscriptExpr' or not integer(node.get('type')):
                continue
            view = self.component_view(node)
            if not view:
                continue
            base = unwrap(node['inner'][0])
            layout = self.config['cleanup_layout']['vectors'][view[1]]
            if (base.get('kind') != 'MemberExpr' or base.get('name') != layout['arrays'][0]
                    and self.layout_type(unwrap(base['inner'][0])).rstrip(' *') in self.config['cleanup_layout']['vectors']):
                continue
            parents = self.parents[node['id']]
            if any(p.get('kind') in ('UnaryExprOrTypeTraitExpr', 'GenericSelectionExpr', 'ChooseExpr', 'TypeTraitExpr') for p in parents):
                continue
            chain = list(parents)
            read = False
            while chain and chain[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
                read |= chain[-1].get('castKind') == 'LValueToRValue'
                chain.pop()
            parent = chain[-1] if chain else {}
            write = (parent.get('kind') in ('BinaryOperator', 'CompoundAssignOperator')
                     and parent.get('opcode') in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>=')
                     and unwrap(parent['inner'][0]).get('id') == node['id'])
            write |= parent.get('kind') == 'UnaryOperator' and parent.get('opcode') in ('++', '--')
            if not read and not write:
                continue
            text = (view[0][1:] + '->' if view[0].startswith('*') else view[0] + '.') + layout['components'][view[2]]
            if macros.intersection(re.findall(r'[A-Za-z_]\w*', text)):
                continue
            edits.append([*self.span(node), text])
        return [self.group('vector_named_components', fn, edits,
            'Pinned same-type vector array views; constant scalar reads/writes only; preserve dynamic indices, pointer identity and array arithmetic')] if edits else []

    def signed_vector_arithmetic(self, fn, nodes):
        from refactor_c_cleanup import assignment, constant
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        contract = self.config.get('cleanup_layout', {}).get('signed_arithmetic', {})
        if nodes is not root.get('inner') or contract.get('no_overflow') is not True or not self.config.get('twos_complement'):
            return []
        if self.cpp_records_present():
            return []
        arrays = {tuple(p) for p in contract.get('arrays', [])}
        vector_locals = set()
        def component(node):
            value = unwrap(node); typ = integer(value.get('type'))
            if not typ or not typ.signed or typ.bits != 32 or not self.arithmetic_pure(value):
                return False
            if value.get('kind') == 'DeclRefExpr' and value.get('referencedDecl', {}).get('id') in vector_locals:
                return True
            lane = self.lane(value)
            if lane:
                return self.layout_type(lane[0]).rstrip(' *') in contract.get('vectors', [])
            if value.get('kind') != 'ArraySubscriptExpr':
                return False
            index = constant(value['inner'][1])
            if index is not None and index not in (0, 1, 2):
                return False
            base = unwrap(value['inner'][0])
            if not re.search(r'\[\s*3\s*\]$', self.layout_type(base)):
                return False
            path = []
            while base.get('kind') == 'MemberExpr':
                if base.get('name'):
                    path.insert(0, base['name'])
                base = unwrap(base['inner'][0])
                vector_type = self.layout_type(base).rstrip(' *')
                vector_layout = self.config.get('cleanup_layout', {}).get('vectors', {}).get(vector_type, {})
                if (vector_type in contract.get('vectors', []) and len(path) == 1
                        and path[0] in vector_layout.get('arrays', [])):
                    return True
                if (self.layout_type(base).rstrip(' *'), '.'.join(path)) in arrays:
                    return True
            return False
        def operand(node):
            value = unwrap(node); cast = False
            if value.get('kind') == 'CStyleCastExpr':
                typ = integer(value.get('type'))
                if not typ or typ.signed or typ.bits != 32:
                    return None
                value = unwrap(value['inner'][0]); cast = True
            if component(value):
                return self.text(value), cast
            number = constant(value)
            typ = integer(value.get('type'))
            return (self.text(value), False) if not cast and typ and typ.signed and typ.bits == 32 and number is not None and 0 <= number <= 2147483647 else None
        def factor(node):
            value = unwrap(node); removed = False
            if value.get('kind') == 'CStyleCastExpr':
                target = integer(value.get('type')); source = integer(unwrap(value['inner'][0]).get('type'))
                if target and not target.signed and target.bits == 32 and source and source.bits <= 32:
                    value = unwrap(value['inner'][0]); removed = True
            if not integer(value.get('type')) or not self.arithmetic_pure(node):
                return None
            text = self.text(value)
            if value.get('kind') not in ('DeclRefExpr', 'MemberExpr', 'ArraySubscriptExpr', 'IntegerLiteral'):
                text = '(' + text + ')'
            return text, removed
        def vector_source(node):
            value = unwrap(node)
            while value.get('kind') == 'CStyleCastExpr':
                typ = integer(value.get('type'))
                if not typ or typ.bits < 32:
                    return False
                value = unwrap(value['inner'][0])
            expression = signed_expression(value)
            return component(value) or expression is not None and expression[2] > 0
        def signed_scalar(value):
            from refactor_c_integer import promote
            typ = integer(value.get('type'))
            if not typ or not promote(typ).signed or typ.bits > 32 or not self.arithmetic_pure(value):
                return None
            text = self.text(value)
            if value.get('kind') not in ('DeclRefExpr', 'MemberExpr', 'ArraySubscriptExpr', 'IntegerLiteral'):
                text = '(' + text + ')'
            return text, False, 0
        def signed_expression(node):
            value = unwrap(node)
            if component(value):
                return self.text(value), False, 1
            if value.get('kind') == 'CStyleCastExpr':
                typ = integer(value.get('type'))
                if not typ or typ.bits != 32:
                    return None
                child = signed_expression(value['inner'][0])
                if not child or typ.signed and not (child[1] and child[2]):
                    return signed_scalar(value)
                return child[0], True, child[2]
            number = constant(value)
            if number is not None and -2147483648 <= number <= 2147483647:
                typ = integer(value.get('type'))
                return ('(-2147483647 - 1)' if number == -2147483648 else str(number)), bool(typ and not typ.signed and typ.bits == 32), 0
            if value.get('kind') == 'UnaryOperator' and value.get('opcode') == '-':
                typ = integer(value.get('type'))
                if typ and typ.signed and constant(value['inner'][0]) == 2147483648:
                    return '(-2147483647 - 1)', False, 0
                child = signed_expression(value['inner'][0])
                return ('-' + ('(' + child[0] + ')' if child[0].startswith('-') else child[0]), child[1], child[2]) if child else None
            if value.get('kind') == 'BinaryOperator' and value.get('opcode') in ('+', '-'):
                args = [signed_expression(n) for n in value['inner']]
                if all(args) and any(a[2] for a in args):
                    if value['opcode'] == '-' and constant(value['inner'][0]) == 0:
                        child = args[1][0]
                        return '-' + ('(' + child + ')' if child.startswith('-') else child), True, args[1][2]
                    return ('(' + args[0][0] + ' ' + value['opcode'] + ' ' + args[1][0] + ')',
                            any(a[1] for a in args), sum(a[2] for a in args))
            if value.get('kind') == 'BinaryOperator' and value.get('opcode') == '*':
                args = [signed_expression(n) for n in value['inner']]
                if all(args) and any(a[2] for a in args):
                    return ('(' + args[0][0] + ' * ' + args[1][0] + ')',
                            any(a[1] for a in args), sum(a[2] for a in args))
            if value.get('kind') == 'BinaryOperator' and value.get('opcode') == '/':
                typ = integer(value.get('type'))
                args = [signed_expression(n) for n in value['inner']]
                if typ and typ.signed and typ.bits == 32 and all(args) and any(a[2] for a in args):
                    return ('(' + args[0][0] + ' / ' + args[1][0] + ')',
                            any(a[1] for a in args), sum(a[2] for a in args))
            if value.get('kind') == 'BinaryOperator' and value.get('opcode') in ('<<', '>>'):
                left, right = value['inner']; shift = constant(right)
                source = integer(left.get('type')); child = signed_expression(left)
                if child and child[2] and source and source.bits == 32 and shift is not None and 0 <= shift < 31:
                    if value['opcode'] == '<<':
                        return '(' + child[0] + ' * ' + str(1 << shift) + ')', True, child[2]
                    if source.signed:
                        return '(' + child[0] + ' >> ' + str(shift) + ')', child[1], child[2]
            return signed_scalar(value)
        candidates = {}
        for declaration, _ in walk(root):
            typ = integer(declaration.get('type'))
            if (declaration.get('kind') != 'VarDecl' or not typ or not typ.signed or typ.bits != 32
                    or declaration.get('storageClass') or self.escapes(declaration['id'])):
                continue
            definitions = list(declaration.get('inner', []))
            valid = len(definitions) <= 1
            for use in self.writes(declaration['id']):
                parent = self.parents[use['id']][-1]
                pair = assignment(parent)
                if len(pair) != 2 or unwrap(pair[0]).get('id') != use['id']:
                    valid = False;break
                definitions.append(pair[1])
            if valid and definitions:
                candidates[declaration['id']] = definitions
        while candidates:
            admitted = {identifier for identifier, definitions in candidates.items()
                        if all((value := signed_expression(n)) and value[2] for n in definitions)}
            for identifier,definitions in candidates.items():
                if identifier in admitted:continue
                # self updates need an independent reviewed vector producer
                if not any((value:=signed_expression(n)) and value[2] for n in definitions):continue
                vector_locals.add(identifier)
                try:
                    if all((value:=signed_expression(n)) and value[2] for n in definitions):admitted.add(identifier)
                finally:vector_locals.remove(identifier)
            if not admitted:break
            vector_locals.update(admitted)
            for identifier in admitted:del candidates[identifier]
        edits = []
        for node, _ in walk(root):
            pair = assignment(node)
            target = integer(pair[0].get('type')) if len(pair) == 2 else None
            if (not target or target.bits not in (8, 16, 32)
                    or not self.arithmetic_pure(pair[0]) or not self.arithmetic_pure(pair[1])):
                continue
            value = unwrap(pair[1]); text = None
            if target.signed and value.get('kind') == 'BinaryOperator' and value.get('opcode') == '<<':
                left, right = value['inner']; left = unwrap(left); shift = constant(right)
                if left.get('kind') == 'CStyleCastExpr':
                    cast = integer(left.get('type')); source = unwrap(left['inner'][0])
                    narrow = integer(source.get('type'))
                    if (cast and not cast.signed and cast.bits == 32 and narrow and narrow.signed
                            and narrow.bits < 32 and shift is not None and 0 <= shift < 32
                            and narrow.bits + shift <= 32):
                        factor_text = self.text(source)
                        if source.get('kind') not in ('DeclRefExpr','MemberExpr','ArraySubscriptExpr','IntegerLiteral'):
                            factor_text = '(' + factor_text + ')'
                        edits.append([*self.span(pair[1]), factor_text + ' * ' + str(1 << shift)])
                        continue
            tree = signed_expression(value)
            if tree and tree[1] and tree[2]:
                text = tree[0]
                if (value.get('kind') == 'BinaryOperator' and value.get('opcode') in ('+', '-', '*', '<<', '>>')
                        and text.startswith('(') and text.endswith(')')):
                    text = text[1:-1]
            elif value.get('kind') == 'CStyleCastExpr':
                arg = operand(value)
                if arg and arg[1]:
                    text = arg[0]
            elif value.get('kind') == 'UnaryOperator' and value.get('opcode') == '-':
                arg = operand(value['inner'][0])
                if arg and arg[1]:
                    text = '-' + arg[0]
            elif value.get('kind') == 'BinaryOperator' and value.get('opcode') in ('+', '-'):
                args = [operand(n) for n in value['inner']]
                if all(args) and any(a[1] for a in args):
                    text = args[0][0] + ' ' + value['opcode'] + ' ' + args[1][0]
            elif value.get('kind') == 'BinaryOperator' and value.get('opcode') == '*':
                args = [factor(n) for n in value['inner']]
                for i, n in enumerate(value['inner']):
                    expression = signed_expression(n)
                    if expression and expression[2]:
                        args[i] = expression[:2]
                if all(args) and any(a[1] for a in args) and any(vector_source(n) for n in value['inner']):
                    text = args[0][0] + ' * ' + args[1][0]
            elif (value.get('kind') == 'BinaryOperator' and value.get('opcode') == '<<'
                  and integer(value['inner'][0].get('type')) and integer(value['inner'][0].get('type')).bits == 32
                  and vector_source(value['inner'][0])):
                expression = signed_expression(value['inner'][0])
                arg = expression[:2] if expression and expression[2] else factor(value['inner'][0])
                shift = constant(value['inner'][1])
                if arg:
                    if shift is not None and 0 <= shift < 32:
                        scale = str(1 << shift) + ('u' if shift == 31 else '')
                        text = arg[0] + ' * ' + scale
                    elif shift is None and integer(value['inner'][1].get('type')):
                        text = arg[0] + ' * (1u << (' + self.text(value['inner'][1]) + '))'
            if text:
                edits.append([*self.span(pair[1]), text])
        for node, _ in walk(root):
            typ = integer(node.get('type'))
            explicit = node.get('kind') == 'CStyleCastExpr'
            implicit = node.get('kind') == 'ImplicitCastExpr' and node.get('castKind') == 'IntegralCast'
            if (not (explicit or implicit) or not typ or not typ.signed or typ.bits != 32
                    or not self.arithmetic_pure(node)):
                continue
            source = integer(node['inner'][0].get('type'))
            if implicit and (not source or source.bits != 32):
                continue
            expression = signed_expression(node if explicit else node['inner'][0])
            if not expression or not expression[1] or not expression[2]:
                continue
            start, end = self.span(node)
            if any(start < b and a < end for a, b, _ in edits):
                continue
            edits.append([start, end, expression[0]])
        return [self.group('signed_vector_arithmetic', fn, edits,
            'Explicit pinned nonoverflow vector arithmetic; signed32 operations retain destination narrowing; narrow unsigned scalar factors must promote to signed int; preserve widening and evaluation counts; unsigned division/shifts, masks and unknown domains excluded')] if edits else []

    def component_copies(self, fn, nodes):
        from refactor_c_cleanup import assignment
        from refactor_source import TOKEN
        if self.cpp_records_present():
            return []
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):
            return []
        edits = []
        for block, _ in walk(root):
            if block.get('kind') != 'CompoundStmt':
                continue
            children = block.get('inner', []); index = 0
            while index + 2 < len(children):
                pairs = [assignment(n) for n in children[index:index+3]]
                if any(len(pair) != 2 for pair in pairs):
                    index += 1; continue
                dest = [self.component_view(pair[0]) for pair in pairs]
                src = [self.component_view(pair[1]) for pair in pairs]
                valid = all(dest) and all(src) and [v[2] for v in dest] == [0,1,2] and [v[2] for v in src] == [0,1,2]
                if valid:
                    valid = len(self.config['cleanup_layout']['vectors'][dest[0][1]]['components']) == 3
                if valid:
                    valid = all(v[:2] == dest[0][:2] for v in dest) and all(v[:2] == src[0][:2] for v in src) and dest[0][1] == src[0][1]
                if not valid or not all(integer(pair[0].get('type')) and integer(pair[0].get('type')) == integer(unwrap(pair[1]).get('type')) for pair in pairs):
                    index += 1; continue
                if dest[0][0] != src[0][0] and not self.independent_vector_store(pairs[0][1], pairs[0][0]):
                    index += 1; continue
                first = self.statement_span(children[index]); last = self.statement_span(children[index+2])
                if not first or not last or any(t.lastgroup == 'comment' or t.group() == '#' for t in TOKEN.finditer(self.data[first[0]:last[1]].decode())):
                    index += 1; continue
                edits.append([first[0],last[1],dest[0][0]+' = '+src[0][0]+';'])
                index += 3
        return [self.group('vector_component_copy',fn,edits,
            'Complete ordered xyz copy; identical pinned native vector type; self-copy or proved disjoint fields; no conversions, observers or partial overlap')] if edits else []

    def independent_lanes(self, left, right):
        from refactor_c_cleanup import constant
        a, b = unwrap(left), unwrap(right)
        if a.get('kind') == b.get('kind') == 'ArraySubscriptExpr' and self.pure(a) and self.pure(b):
            av, bv = [unwrap(n) for n in a['inner']], [unwrap(n) for n in b['inner']]
            size = re.search(r'\[\s*(\d+)\s*\]$', self.layout_type(av[0]))
            ai, bi = constant(av[1]), constant(bv[1])
            if (size and self.text(av[0]) == self.text(bv[0]) and self.layout_type(av[0]) == self.layout_type(bv[0])
                    and ai is not None and bi is not None and ai != bi and 0 <= ai < int(size[1]) and 0 <= bi < int(size[1])):
                return True
        a, b = self.component_view(left), self.component_view(right)
        return bool(a and b and a[:2] == b[:2] and a[2] != b[2])

    def independent_fresh_owners(self, left, right):
        from refactor_c_cleanup import assignment, ref
        def owner(node):
            node=unwrap(node)
            while node.get('kind') in ('ArraySubscriptExpr','MemberExpr'):
                base=unwrap(node['inner'][0])
                if node.get('kind')=='ArraySubscriptExpr':
                    if ('[' not in self.layout_type(base) or '*' in self.layout_type(base)) and not (
                            base.get('kind') == 'DeclRefExpr' and self.type_name(base).endswith('*')):return None
                elif node.get('isArrow') and base.get('kind')!='DeclRefExpr':return None
                node=base
            return ref(node)
        roots = owner(left), owner(right)
        if not all(roots) or roots[0] == roots[1]:
            return False
        def fresh(identifier):
            decl = self.nodes.get(identifier, {})
            if (decl.get('kind')=='VarDecl' and not decl.get('storageClass')
                    and not integer(decl.get('type')) and '*' not in self.type_name(decl)
                    and any(p.get('kind')=='FunctionDecl' for p in self.parents.get(identifier,()))):
                return True
            if decl.get('kind') != 'VarDecl' or decl.get('storageClass') or not self.type_name(decl).endswith('*') or self.escapes(identifier):
                return False
            values = list(decl.get('inner', []))
            for use in self.writes(identifier):
                chain = list(self.parents[use['id']])
                while chain and chain[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
                    chain.pop()
                pair = assignment(chain[-1]) if chain else []
                if len(pair) != 2 or ref(pair[0]) != identifier:
                    return False
                values.append(pair[1])
            if not values:
                return False
            for value in values:
                call = unwrap(value)
                while call.get('kind')=='CStyleCastExpr' and self.type_name(call).endswith('*'):
                    call=unwrap(call['inner'][0])
                if call.get('kind') != 'CallExpr':
                    return False
                callee = self.nodes.get(ref(call['inner'][0]), {})
                contract = self.config.get('allocation_contracts', {}).get(callee.get('name'), {})
                if not (contract.get('fresh_nonnull') or contract.get('fresh_or_null')):
                    return False
                if (callee.get('kind') != 'FunctionDecl'
                        or not re.fullmatch('_?' + re.escape(callee['name']) + r'(?:@[0-9]+)?', callee.get('mangledName', callee['name']))):
                    return False
                if callee.get('storageClass') == 'static':
                    from pathlib import Path
                    if (Path(self.config['project_root']) / contract['source']).resolve() != self.source.resolve():
                        return False
            return True
        def preexisting(identifier, seen=None):
            from refactor_c_cleanup import canonical
            seen=set() if seen is None else set(seen)
            if not identifier or identifier in seen:return False
            seen.add(identifier);decl=self.nodes.get(identifier,{})
            if self.writes(identifier) or self.escapes(identifier):
                # uninitialized pointer locals can have one or more plain definitions
                if decl.get('kind')!='VarDecl' or decl.get('init') or self.escapes(identifier):return False
            if decl.get('kind')=='ParmVarDecl':return not self.writes(identifier)
            if decl.get('kind')!='VarDecl' or decl.get('storageClass'):return False
            values=list(decl.get('inner',[]))
            for use in self.writes(identifier):
                parents=list(self.parents[use['id']])
                while parents and parents[-1].get('kind') in ('ImplicitCastExpr','ParenExpr'):parents.pop()
                pair=assignment(parents[-1]) if parents else []
                if len(pair)!=2 or ref(pair[0])!=identifier:return False
                values.append(pair[1])
            if not values:return False
            for value in values:
                node=unwrap(value)
                while node.get('kind')=='CStyleCastExpr' and self.type_name(node).endswith('*'):
                    node=unwrap(node['inner'][0])
                if ref(node):
                    if not preexisting(ref(node),seen):return False
                    continue
                if node.get('kind') in ('ConditionalOperator', 'MemberExpr'):
                    # a field snapshot taken before allocation cannot denote that fresh owner
                    captured = self.forwarding_source_span(value) if self.forwarding_editable(value) else None
                    created = self.span(self.nodes.get(allocated, {}))
                    if not captured or not created or captured[1] >= created[0]:return False
                    def snapshot(part):
                        if re.search(r'\b(?:volatile|_Atomic)\b', canonical(part)):return False
                        if part.get('kind') == 'DeclRefExpr':return preexisting(ref(part), seen)
                        if part.get('kind') == 'IntegerLiteral':return int(part.get('value', '1')) == 0
                        if part.get('kind') == 'ConditionalOperator':
                            children = part.get('inner', [])
                            return (len(children) == 3 and self.forwarding_expression(children[0])
                                    and all(snapshot(n) for n in children[1:]))
                        if part.get('kind') in ('ImplicitCastExpr', 'ParenExpr', 'MemberExpr', 'CStyleCastExpr'):
                            return all(snapshot(n) for n in part.get('inner', []))
                        return False
                    if not snapshot(node):return False
                    continue
                if node.get('kind')!='CallExpr':return False
                callee=self.nodes.get(ref(node['inner'][0]),{})
                contract=self.config.get('call_effect_contracts',{}).get(callee.get('name'),{})
                if (contract.get('effect')!='pointer_alias' or canonical(callee)!=contract.get('signature')
                        or callee.get('kind')!='FunctionDecl' or callee.get('storageClass')=='static'
                        or not canonical(node).endswith('*')):return False
                for index in contract.get('result_arguments',[]):
                    if len(node['inner'])<=index+1 or not preexisting(ref(node['inner'][index+1]),seen):return False
            return True
        for allocated, other in (roots, roots[::-1]):
            if preexisting(other) and fresh(allocated):
                return True
        return False

    def independent_vector_store(self, expression, target):
        def location(node):
            value = unwrap(node)
            lane = self.lane(value)
            if lane:
                root, typ, path = self.storage(lane[0])
                path = (path + '.' if path else '') + lane[2]['arrays'][0]
                result = {(root, typ, path)}
                base = lane[0]
                if base.get('kind') == 'MemberExpr' and base.get('name'):
                    owner = unwrap(base['inner'][0])
                    while owner.get('kind') == 'MemberExpr' and not owner.get('name'):
                        owner = unwrap(owner['inner'][0])
                    for array, view in self.config.get('cleanup_layout', {}).get('array_views', {}).get(self.layout_type(owner).rstrip(' *'), {}).items():
                        if view['member'] == base['name'] and view['vector'] == self.layout_type(base):
                            key, record, prefix = self.storage(owner)
                            result.add((key, record, (prefix + '.' if prefix else '') + array))
                return result
            if value.get('kind') == 'ArraySubscriptExpr':
                value = unwrap(value['inner'][0])
                while (value.get('kind') == 'ArraySubscriptExpr'
                       and '[' in self.layout_type(value) and '*' not in self.layout_type(value)):
                    value = unwrap(value['inner'][0])
                return {self.storage(value)}
            return {self.storage(value)}
        loads = [n for n, _ in walk(expression)
                 if n.get('kind') in ('MemberExpr', 'ArraySubscriptExpr')
                 and (integer(n.get('type')) or self.layout_type(n).endswith('*'))]
        # a reviewed reader observes pointee storage even when the argument is a plain pointer
        for call, _ in walk(expression):
            if call.get('kind') != 'CallExpr':continue
            contract = self.reviewed_call(call)
            if not contract:continue
            for index in contract.get('read_only_arguments', []):
                if index + 1 >= len(call['inner']):return False
                argument = unwrap(call['inner'][index + 1])
                if not self.independent_fresh_owners(argument, target):return False
                loads.append(argument)
        if not loads:
            from refactor_c_cleanup import ref
            for value, _ in walk(expression):
                if value.get('kind') != 'DeclRefExpr':continue
                key = ref(value); declaration = self.nodes.get(key, {})
                if declaration.get('kind') == 'FunctionDecl' and any(
                        n.get('kind') == 'CallExpr' and self.reviewed_call(n)
                        and ref(n['inner'][0]) == key for n, _ in walk(expression)):
                    continue
                if (declaration.get('kind') not in ('VarDecl', 'ParmVarDecl')
                        or declaration.get('storageClass') or self.escapes(key)
                        or not any(p.get('kind') == 'FunctionDecl' for p in self.parents.get(key, ()))):
                    return False
            return self.forwarding_expression(expression, effects=True)
        a = location(target)
        for load in loads:
            if self.independent_struct_fields(load, target):
                continue
            if self.independent_lanes(load, target):
                continue
            if self.independent_fresh_owners(load, target):
                continue
            b = location(load)
            if not any(any(left[1:] == tuple(x) and right[1:] == tuple(y)
                           for left in a for right in b for x, y in (pair, pair[::-1]))
                       for pair in self.config.get('cleanup_layout', {}).get('disjoint', [])):
                return False
        return True

    def independent_struct_fields(self, left, right):
        """Prove distinct fields on one receiver, including C first-member aliases"""
        from refactor_c_cleanup import ref
        if self.source.suffix.lower() not in ('.c', '.h'):
            return False
        if not hasattr(self, '_struct_records'):
            records = {}; ambiguous = set()
            for n in self.nodes.values():
                if n.get('kind') != 'RecordDecl' or not n.get('completeDefinition'):continue
                name = n.get('name')
                if name in records:ambiguous.add(name)
                records[name] = n
            for name in ambiguous:records.pop(name)
            self._struct_records = records
        records = self._struct_records
        def record_name(node):
            return self.layout_type(node).rstrip(' *')
        def location(node):
            node = unwrap(node); path = []
            while True:
                if node.get('kind') == 'ArraySubscriptExpr':
                    base = unwrap(node['inner'][0])
                    if '[' not in self.layout_type(base) or '*' in self.layout_type(base):return None
                    node = base;continue
                if node.get('kind') != 'MemberExpr':break
                base = unwrap(node['inner'][0])
                if node.get('isArrow') and base.get('kind') != 'DeclRefExpr':return None
                field = self.nodes.get(node.get('referencedMemberDecl'), {})
                if not node.get('referencedMemberDecl') or field.get('isBitfield'):return None
                path.insert(0, (record_name(base), node['referencedMemberDecl']))
                node = base
            identifier = ref(node)
            if not identifier or not path or not self.stable_lvalue(node):return None
            return identifier, record_name(node), path
        def lift(base, derived):
            identifier, typ, path = derived
            declaration = self.nodes.get(identifier, {})
            if (declaration.get('kind') != 'VarDecl' or declaration.get('storageClass')
                    or not declaration.get('init') or len(declaration.get('inner',[]))!=1
                    or self.escapes(identifier) or self.escapes(base[0])):
                return None
            init = unwrap(declaration['inner'][-1])
            if init.get('kind') != 'CStyleCastExpr' or ref(init['inner'][0]) != base[0]:return None
            if self.writes(identifier) or self.writes(base[0]):
                from refactor_c_flow import ValueFlow
                fn = next((p for p in self.parents.get(identifier, ()) if p.get('kind')=='FunctionDecl'), None)
                producer = next((p for p in reversed(self.parents.get(identifier, ())) if p.get('kind')=='DeclStmt'), None)
                if not fn or not producer:return None
                flow = self.value_flow(fn)
                uses = [n for expr in (left,right) for n,_ in walk(expr) if n.get('kind')=='DeclRefExpr']
                alias_reads = {n['id'] for n in uses if ref(n)==identifier}
                pointer_reads = {n['id'] for n in uses if ref(n)==base[0]}
                if (not alias_reads or not pointer_reads
                        or not flow.exclusive_reads(producer,identifier,alias_reads)
                        or not flow.stable_until_reads(producer,identifier,base[0],alias_reads|pointer_reads)):
                    return None
            prefix = []; seen = set(); current = typ
            while current != base[1]:
                record = records.get(current, {})
                fields = [n for n in record.get('inner', []) if n.get('kind') == 'FieldDecl']
                if record.get('tagUsed') != 'struct' or not fields or current in seen:return None
                field = fields[0]
                if (not field.get('name') or field.get('isBitfield')
                        or '*' in self.layout_type(field) or '[' in self.layout_type(field)):return None
                seen.add(current);prefix.append((current, field['id']));current = record_name(field)
            return identifier, typ, prefix + base[2]
        a, b = location(left), location(right)
        if not a or not b:return False
        if a[:2] != b[:2]:
            lifted = lift(a, b)
            if lifted:a = lifted
            else:
                lifted = lift(b, a)
                if lifted:b = lifted
                else:
                    def prefix(derived, base):
                        result=[];seen=set()
                        while derived!=base:
                            record=records.get(derived,{})
                            fields=[n for n in record.get('inner',[]) if n.get('kind')=='FieldDecl']
                            if record.get('tagUsed')!='struct' or not fields or derived in seen:return None
                            field=fields[0];target=record_name(field)
                            if (not field.get('name') or field.get('isBitfield')
                                    or '*' in self.layout_type(field) or '[' in self.layout_type(field)):return None
                            seen.add(derived);result.append((derived,field['id']));derived=target
                        return result
                    families=self.config.get('cleanup_layout',{}).get('complete_prefix_owners',[])
                    if not any(prefix(a[1],root) is not None and prefix(b[1],root) is not None for root in families):
                        return False
                    path=prefix(a[1],b[1])
                    if path is not None:b=(a[0],a[1],path+b[2])
                    else:
                        path=prefix(b[1],a[1])
                        if path is None:return False
                        a=(b[0],b[1],path+a[2])
        for x, y in zip(a[2], b[2]):
            if x == y:continue
            return x[0] == y[0] and records.get(x[0], {}).get('tagUsed') == 'struct'
        return False

    def boolean_value_text(self, node):
        from refactor_c_cleanup import constant
        value = unwrap(node)
        if value.get('kind') == 'CStyleCastExpr':
            typ = integer(value.get('type'))
            if typ and typ.bounds[0] <= 0 and typ.bounds[1] >= 1:
                return self.boolean_value_text(value['inner'][0])
        if value.get('kind') == 'BinaryOperator' and value.get('opcode') in ('==', '!=', '<', '>', '<=', '>=', '&&', '||'):
            args = value['inner']
            if value['opcode'] in ('==', '!=') and constant(args[1]) == 0:
                child = self.boolean_value_text(args[0])
                if child:
                    return child if value['opcode'] == '!=' else '!(' + child + ')'
            return self.text(value)
        if value.get('kind') == 'UnaryOperator' and value.get('opcode') == '!':
            return self.text(value)
        return None

    def condition_relays(self, fn, nodes):
        from refactor_c_cleanup import assignment, ref, constant
        from refactor_c_flow import ValueFlow
        root = next(n for n in fn['inner'] if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):
            return []
        flow = self.value_flow(fn)
        if not flow.valid or any(n.get('kind') in ('StmtExpr', 'SEHTryStmt', 'CoroutineBodyStmt') for n, _ in walk(fn)):
            return []
        edits = []; identifiers = set()
        for block, _ in walk(root):
            if block.get('kind') != 'CompoundStmt':
                continue
            statements = block.get('inner', [])
            for first, following in zip(statements, statements[1:]):
                labelled = first.get('kind') == 'LabelStmt'
                node = first['inner'][-1] if labelled else first
                pair = assignment(node)
                if len(pair) != 2 or following.get('kind') != 'IfStmt':
                    continue
                identifier = ref(pair[0]); declaration = self.nodes.get(identifier, {})
                if (not self.declaration_edit(identifier) or self.escapes(identifier) or not integer(declaration.get('type'))
                        or not self.arithmetic_pure(pair[1])):
                    continue
                expression = following['inner'][0]; check = unwrap(expression); inverse = False
                occurrence = check
                if ref(check) != identifier:
                    args = check.get('inner', [])
                    if check.get('kind') != 'BinaryOperator' or check.get('opcode') not in ('==', '!=') or len(args) != 2 or ref(args[0]) != identifier or constant(args[1]) != 0:
                        continue
                    occurrence = unwrap(args[0]); inverse = check['opcode'] == '=='
                if flow.reads(node, identifier) != {occurrence['id']} or not all(self.editable(n) for n in (node, expression)):
                    continue
                replacement = self.boolean_value_text(pair[1]) or self.converted_text(pair[1], declaration)
                if replacement:
                    edits.extend([[*self.statement_span(node), ';' if labelled else ''],
                                  [*self.span(expression), '!(' + replacement + ')' if inverse else replacement]])
                    identifiers.add(identifier)
        for statement, _ in walk(root):
            kind = statement.get('kind'); children = statement.get('inner', [])
            if kind not in ('IfStmt', 'WhileStmt', 'DoStmt', 'ForStmt') or not children:
                continue
            expression = children[2] if kind == 'ForStmt' and len(children) == 5 else children[-1] if kind == 'DoStmt' else children[0]
            value = unwrap(expression); items = value.get('inner', [])
            redundant = value.get('kind') == 'CStyleCastExpr' and self.boolean_value_text(value) is not None
            redundant |= (value.get('kind') == 'BinaryOperator' and value.get('opcode') in ('==', '!=')
                          and len(items) == 2 and constant(items[1]) == 0 and self.boolean_value_text(items[0]) is not None)
            scope = self.span(expression)
            if (not redundant or not scope or not self.editable(expression) or not self.arithmetic_pure(expression)
                    or any(scope[0] < b and a < scope[1] for a,b,_ in edits)):
                continue
            replacement = self.boolean_value_text(value)
            if replacement:
                edits.append([*scope, replacement])
        removable = {i for i in identifiers if all(self.span(use) and any(a <= self.span(use)[0] and self.span(use)[1] <= b for a,b,_ in edits) for use in self.refs[i])}
        declarations = {tuple(e[:2]):e for i in removable if (e := self.declaration_edit(i, removable))}
        edits.extend(declarations.values())
        return [self.group('condition_relay', fn, sorted(edits),
            'Adjacent pure local condition; exact reaching value has one condition read and no live-out observations; preserve conversion and branch evaluation order')] if edits else []

    def forward_values(self, fn, nodes):
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):
            return []
        groups = []
        for block, _ in walk(root):
            if block.get('kind') == 'CompoundStmt':
                statements = []
                for statement in block.get('inner', []):
                    if statement.get('kind') == 'LabelStmt':
                        groups.extend(self.forward_value_versions(fn, statements))
                        statements = []
                        statement = statement['inner'][-1]
                    while statement.get('kind') in ('CaseStmt', 'DefaultStmt'):
                        statement = statement['inner'][-1]
                    statements.append(statement)
                groups.extend(self.forward_value_versions(fn, statements))
                groups.extend(self.forward_shared_versions(fn, statements))
                groups.extend(self.forward_stored_versions(fn, statements))
                groups.extend(self.forward_sink_versions(fn, statements))
        groups.extend(self.forward_equivalent_versions(fn))
        groups.extend(self.forward_invariant_versions(fn))
        selected = []; occupied = []
        for group in groups:
            if any(a < d and c < b for a,b,_ in group['edits'] for c,d in occupied):
                continue
            selected.append(group); occupied.extend((a,b) for a,b,_ in group['edits'])
        def covered(identifier, edits):
            return bool(self.refs[identifier]) and all(self.span(use) and any(
                a <= self.span(use)[0] and self.span(use)[1] <= b for a,b,_ in edits)
                for use in self.refs[identifier])
        for group in selected:
            keep = group.get('initialized_declaration')
            if keep and not covered(group['value_identifier'],
                    [e for g in selected if g['value_identifier'] == group['value_identifier'] for e in g['edits']]):
                for edit in group['edits']:
                    if edit[:2] == keep['span'] and edit[2] == '':edit[2] = keep['text']
        edits = [edit for group in selected for edit in group['edits']]
        rejected = {group['value_identifier'] for group in selected
                    if group['requires_complete_refs'] and not covered(group['value_identifier'],
                        [e for g in selected if g['value_identifier'] == group['value_identifier'] for e in g['edits']])}
        for identifier in {g['value_identifier'] for g in selected}:
            own = [e for g in selected if g['value_identifier'] == identifier for e in g['edits']]
            declaration = self.nodes.get(identifier, {})
            parents = self.parents.get(identifier, ())
            statement = parents[-1] if parents else {}
            span = self.statement_span(statement) if statement.get('kind') == 'DeclStmt' else None
            if (not declaration.get('init') and covered(identifier, own)
                    and self.declaration_edit(identifier) is None):
                rejected.add(identifier)
            if (declaration.get('init') and covered(identifier, own) and span
                    and not any(a <= span[0] and span[1] <= b and not text for a,b,text in own)):
                rejected.add(identifier)
        selected = [group for group in selected if group['value_identifier'] not in rejected]
        edits = [edit for group in selected for edit in group['edits']]
        removable = {group['value_identifier'] for group in selected
                     if covered(group['value_identifier'],
                         [e for g in selected if g['value_identifier'] == group['value_identifier'] for e in g['edits']])}
        declarations = {}
        for identifier in removable:
            edit = self.declaration_edit(identifier, removable)
            if edit:
                declarations[tuple(edit[:2])] = edit
        edits.extend(declarations.values())
        for group in selected:
            self.relay_deferrals[fn['name'], group['value_identifier']].add('forwarding_proposed')
        return [self.group('local_value_forwarding', fn, sorted(edits),
            'Batch of nonoverlapping local value versions; preserve temporary conversions; independent component/pinned-field stores; remove declarations only when every reference is covered')] if edits else []

    def forward_invariant_versions(self, fn):
        """Inline small private scalar invariants at one syntactic loop observation"""
        from collections import Counter
        from refactor_c_cleanup import assignment, ref, canonical
        from refactor_c_flow import ValueFlow
        from refactor_source import TOKEN
        flags = self.config.get('arguments', []) + [a for v in self.config.get('configurations', {}).values() for a in v]
        if self.source.suffix.lower() not in ('.c', '.h') or any('c++' in flag for flag in flags):
            return []
        syntax = [n for n,_ in walk(fn)]
        if not any(n.get('kind') in ('ForStmt','WhileStmt','DoStmt') for n in syntax):
            return []
        if any(n.get('kind') in ('StmtExpr', 'GCCAsmStmt', 'MSAsmStmt', 'SEHTryStmt', 'CoroutineBodyStmt', 'BlockExpr') for n in syntax):
            return []
        if any(any(a.get('kind') == 'ReturnsTwiceAttr' for a in self.nodes.get(ref(n['inner'][0]), {}).get('inner', []))
               or 'returns_twice' in canonical(n['inner'][0]) for n in syntax if n.get('kind') == 'CallExpr'):
            return []
        flow = self.value_flow(fn)
        if not flow.valid:
            return []
        declarations = [n for n, _ in walk(fn) if n.get('kind', '').endswith('Decl') and n.get('name')]
        names = Counter(n['name'] for n in declarations)
        tokens = Counter(t.group() for t in TOKEN.finditer(self.text(fn)) if t.lastgroup not in ('comment', 'literal'))
        if tokens['#'] or 'cleanup_macro_names' not in self.config:
            return []
        macros = set(self.config['cleanup_macro_names'])
        def visible(declaration, observation):
            parents = self.parents.get(declaration.get('id'), ())
            observing = self.parents.get(observation.get('id'), ())
            if declaration.get('kind') == 'ParmVarDecl':
                return any(p.get('id') == fn['id'] for p in observing)
            scope = next((p for p in reversed(parents) if p.get('kind') in ('CompoundStmt', 'ForStmt')), None)
            declared, observed = self.span(declaration), self.span(observation)
            return bool(scope and declared and observed and declared[1] <= observed[0]
                        and any(p.get('id') == scope['id'] for p in observing))
        groups = []
        for first, _ in walk(fn):
            pair = assignment(first)
            if first.get('kind') == 'DeclStmt' and len(first.get('inner', [])) == 1:
                decl = first['inner'][0]
                if decl.get('kind') == 'VarDecl' and decl.get('init') and len(decl.get('inner', [])) == 1:
                    pair = [decl, decl['inner'][0]]
            if len(pair) != 2 or not self.editable(first):continue
            position = self.parents.get(first.get('id'), ())
            if not position or position[-1].get('kind') not in ('CompoundStmt','LabelStmt','CaseStmt','DefaultStmt'):continue
            identifier = pair[0]['id'] if pair[0].get('kind') == 'VarDecl' else ref(pair[0])
            decl = self.nodes.get(identifier, {})
            if (decl.get('kind') != 'VarDecl' or decl.get('storageClass') or not integer(decl.get('type'))
                    or re.search(r'\b(?:const|volatile|restrict|_Atomic)\b', canonical(decl))
                    or any(a.get('kind') == 'CleanupAttr' for a in decl.get('inner', []))
                    or self.escapes(identifier) or names[decl.get('name')] != 1
                    or tokens[decl.get('name')] != len(self.refs[identifier]) + 1):continue
            rhs = pair[1]
            if not self.arithmetic_pure(rhs):continue
            nodes = [n for n, _ in walk(rhs)]
            if any(n.get('kind') in ('MemberExpr', 'ArraySubscriptExpr') for n in nodes):continue
            operators = [n for n in nodes if n.get('kind') in ('BinaryOperator', 'UnaryOperator')]
            if len(operators) > 2 or any(n.get('opcode') in ('/', '%') for n in operators):continue
            dependencies = {ref(n) for n in nodes if ref(n)}
            expected = flow.reads(first, identifier)
            if not expected or len(expected) != 1 or not flow.exclusive_reads(first, identifier, expected):continue
            use = self.nodes[next(iter(expected))]
            if any(n.get('id') == use['id'] for n in self.writes(identifier)):continue
            valid = identifier not in dependencies
            for key in dependencies:
                dependency = self.nodes.get(key, {})
                if dependency.get('kind') == 'EnumConstantDecl':
                    valid &= not any(n.get('name') == dependency.get('name') and n.get('id') != key for n in declarations)
                    continue
                valid &= bool(dependency.get('kind') in ('VarDecl', 'ParmVarDecl')
                              and integer(dependency.get('type')) and not dependency.get('storageClass')
                              and not any(a.get('kind') == 'CleanupAttr' for a in dependency.get('inner', []))
                              and any(p.get('id') == fn['id'] for p in self.parents.get(key, ()))
                              and names[dependency.get('name')] == 1 and not self.escapes(key)
                              and flow.definitely_defined(first, key, dependency.get('kind') == 'ParmVarDecl')
                              and flow.stable_until_reads(first, identifier, key, expected))
            if not valid:continue
            parents = self.parents.get(use['id'], ())
            if (not self.editable(use) or not any(p.get('kind') in ('ForStmt', 'WhileStmt', 'DoStmt') for p in parents)
                    or any(p.get('kind') in ('UnaryExprOrTypeTraitExpr', 'GenericSelectionExpr', 'ChooseExpr', 'TypeTraitExpr') for p in parents)):
                continue
            replacement = self.converted_text(rhs, decl); span = self.statement_span(first)
            if not replacement or not span:continue
            copied = {t.group() for t in TOKEN.finditer(replacement)}
            original = {t.group() for t in TOKEN.finditer(self.text(rhs))}
            if copied & macros or any(names[name] for name in copied - original):continue
            if any(names[d['name']] != 1 or not visible(d, rhs) or not visible(d, use)
                   for d in declarations if d['name'] in copied):continue
            empty = ';' if position[-1].get('kind') != 'CompoundStmt' else ''
            group = self.group('local_value_forwarding', fn, [[*span, empty], [*self.span(use), replacement]],
                               'Small scalar invariant; one syntactic loop read; stable private dependencies; complete reaching version and lexical-name coverage; original conversion retained')
            group.update(value_identifier=identifier, requires_complete_refs=True)
            groups.append(group)
        return groups

    def forward_array_values(self, fn, nodes):
        from refactor_c_cleanup import assignment, ref, canonical, constant
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or self.cpp_records_present():
            return []
        arrays = {}; declarations = {}
        for declaration, _ in walk(root):
            identifier = declaration.get('id'); spelling = canonical(declaration)
            if (declaration.get('kind') != 'VarDecl' or spelling.count('[') != 1
                    or not re.search(r'\[\s*\d+\s*\]$', spelling) or not self.declaration_edit(identifier)):
                continue
            count = int(re.search(r'\[\s*(\d+)\s*\]$', spelling)[1])
            lanes = {}; valid = True
            for use in self.refs[identifier]:
                parents = list(self.parents[use['id']])
                while parents and parents[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):parents.pop()
                array = parents.pop() if parents else {}
                if (array.get('kind') != 'ArraySubscriptExpr' or ref(array['inner'][0]) != identifier
                        or constant(array['inner'][1]) is None or not 0 <= constant(array['inner'][1]) < count
                        or not integer(array.get('type'))):
                    valid = False;break
                while parents and parents[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):parents.pop()
                if parents and parents[-1].get('kind') == 'UnaryOperator' and parents[-1].get('opcode') == '&':
                    valid = False;break
                lanes.setdefault(constant(array['inner'][1]), []).append(array)
            if valid and lanes:
                arrays[identifier] = lanes;declarations[identifier] = declaration
        edits = []; occupied = []
        for block, _ in walk(root):
            if block.get('kind') != 'CompoundStmt':continue
            statements = block.get('inner', [])
            for first, second in zip(statements, statements[1:]):
                pair = assignment(first); observer = assignment(second)
                if len(pair) != 2 or len(observer) != 2:continue
                lhs = unwrap(pair[0])
                if lhs.get('kind') != 'ArraySubscriptExpr':continue
                identifier = ref(lhs['inner'][0]); lane = constant(lhs['inner'][1])
                uses = arrays.get(identifier, {}).get(lane, [])
                if len(uses) != 2 or not self.arithmetic_pure(pair[1]):continue
                if any(ref(n) in declarations for n, _ in walk(pair[1])):continue
                reads = [n for n, _ in walk(observer[1]) if n.get('id') in {u['id'] for u in uses}]
                if len(reads) != 1 or reads[0]['id'] == lhs['id']:continue
                if (not self.stable_lvalue(observer[0]) or not self.arithmetic_pure(observer[1])
                        or any(ref(n) == identifier for n, _ in walk(observer[0]))):continue
                a = self.statement_span(first); b = self.span(reads[0])
                replacement = self.converted_text(pair[1], lhs)
                if not a or not b or not replacement or not self.editable(second):continue
                if any(x < d and c < y for x,y in (a,b) for c,d in occupied):continue
                edits.extend([[*a, ''], [*b, replacement]]);occupied.extend((a,b))
        removable = {identifier for identifier in declarations if self.refs[identifier] and all(
            self.span(use) and any(a <= self.span(use)[0] < self.span(use)[1] <= b for a,b,_ in edits)
            for use in self.refs[identifier])}
        for identifier in removable:
            edit = self.declaration_edit(identifier, removable)
            if edit and edit not in edits:edits.append(edit)
        return [self.group('local_array_forwarding', fn, edits,
            'Adjacent private constant-index scalar versions; one complete lane observer; preserve conversion, alias order and remaining array uses; no address loans or inserted array dependencies')] if edits else []

    def forward_value_versions(self, fn, nodes):
        from refactor_c_cleanup import assignment, ref, canonical
        from refactor_c_flow import ValueFlow
        flow = self.value_flow(fn)
        groups = []
        flags = self.config.get('arguments', []) + [a for profile in self.config.get('configurations', {}).values() for a in profile]
        cpp = self.source.suffix.lower() in ('.cpp', '.cc', '.cxx', '.hpp') or any('c++' in flag for flag in flags)
        if self.forwarding_has_opaque_control(fn):
            return groups
        for index, first in enumerate(nodes):
            pair = assignment(first)
            initialized = False
            if not cpp and first.get('kind') == 'DeclStmt' and len(first.get('inner', [])) == 1:
                candidate = first['inner'][0]
                children = candidate.get('inner', [])
                if (candidate.get('kind') == 'VarDecl' and candidate.get('init')
                        and len(children) == 1 and not candidate.get('storageClass')
                        and not re.search(r'\b(?:const|volatile|restrict|_Atomic)\b', canonical(candidate))):
                    pair = [candidate, children[0]]
                    initialized = True
            if len(pair) != 2 or not self.forwarding_editable(first):
                continue
            identifier = pair[0]['id'] if initialized else ref(pair[0])
            declaration = self.statement_span(first) if initialized else self.declaration_edit(identifier)
            if not declaration and not cpp:
                candidate = self.nodes.get(identifier, {})
                parents = self.parents.get(identifier, ())
                statement = parents[-1] if parents else {}
                if (candidate.get('kind') == 'VarDecl' and candidate.get('init')
                        and len(candidate.get('inner', [])) == 1 and not candidate.get('storageClass')
                        and statement.get('kind') == 'DeclStmt' and len(statement.get('inner', [])) == 1
                        and not re.search(r'\b(?:const|volatile|restrict|_Atomic)\b', canonical(candidate))):
                    declaration = self.statement_span(statement)
            if not declaration or self.escapes(identifier):
                self.relay_deferrals[fn['name'], identifier].add('declaration_or_address_escape')
                continue
            decl = self.nodes[identifier]
            if not integer(decl.get('type')) and not canonical(decl).endswith('*'):
                continue
            rhs = unwrap(pair[1]); core = rhs
            while core.get('kind') == 'CStyleCastExpr':core = unwrap(core['inner'][0])
            reviewed = self.forwarding_expression(pair[1], effects=True)
            call = core.get('kind') == 'CallExpr' and not reviewed
            if not reviewed and not call:
                self.relay_deferrals[fn['name'], identifier].add('unreviewed_producer_or_expression')
                continue
            if call and (not integer(rhs.get('type')) and not canonical(rhs).endswith('*')):
                continue
            dependencies = {ref(n) for n, _ in walk(rhs) if ref(n)}
            if identifier in dependencies:
                self.relay_deferrals[fn['name'], identifier].add('self_dependent_value')
                continue
            use = None; barriers = []
            for other in nodes[index + 1:]:
                op = assignment(other)
                if len(op) == 2 and ref(op[0]) == identifier:
                    break
                uses = [n for n, _ in walk(other) if n.get('kind') == 'DeclRefExpr' and ref(n) == identifier]
                if uses:
                    if use is not None or len(uses) != 1 and not (self.pure(rhs) and not call):
                        use = None;break
                    use = (other, uses, list(barriers))
                    break
                elif use is None:
                    barriers.append(other)
            if use is None:
                self.relay_deferrals[fn['name'], identifier].add('no_straight_line_consumer')
                continue
            single = len(self.refs[identifier]) == 2
            bypass = any(n.get('kind') in ('BreakStmt', 'ContinueStmt') for statement in nodes for n, _ in walk(statement))
            if not flow.valid and not single and bypass:
                continue
            requires_complete = True
            other, occurrences, between = use
            occurrence = occurrences[0]
            if flow.valid:
                if (flow.reads(first, identifier) != {n['id'] for n in occurrences}
                        or not flow.exclusive_reads(first, identifier, {n['id'] for n in occurrences})):
                    self.relay_deferrals[fn['name'], identifier].add('other_cfg_reads_or_definitions')
                    continue
                requires_complete = False
            op = assignment(other)
            if other.get('kind')=='CompoundAssignOperator':op=other.get('inner',[])
            if len(op) == 2:
                if any(ref(n) == identifier for n, _ in walk(op[0])) or not self.stable_lvalue(op[0]):
                    self.relay_deferrals[fn['name'], identifier].add('unstable_or_dependent_destination')
                    continue
                expression = op[1]
            elif other.get('kind') == 'CallExpr':
                expression = other
            elif not cpp and other.get('kind') == 'DeclStmt' and len(other.get('inner', [])) == 1:
                receiver = other['inner'][0]
                if (receiver.get('kind') != 'VarDecl' or not receiver.get('init')
                        or len(receiver.get('inner', [])) != 1 or receiver.get('storageClass')
                        or not integer(receiver.get('type'))
                        or re.search(r'\b(?:const|volatile|restrict|_Atomic)\b', canonical(receiver))):
                    continue
                expression = receiver['inner'][0]
            elif other.get('kind') == 'IfStmt':
                expression = other['inner'][0]
                scope = self.span(expression)
                positions = [self.span(n) for n in occurrences]
                if not scope or any(not position or not scope[0] <= position[0] < position[1] <= scope[1]
                                    for position in positions):
                    continue
            elif other.get('kind') == 'ReturnStmt' and len(other.get('inner', [])) == 1:
                expression = other['inner'][0]
            else:
                self.relay_deferrals[fn['name'], identifier].add('unsupported_consumer_shape')
                continue
            if not self.editable(expression):
                continue
            if any(n.get('kind')=='CallExpr' for n,_ in walk(rhs)) and any(
                    not self.unconditional_occurrence(n,expression) for n in occurrences):continue
            if call and other.get('kind')=='CompoundAssignOperator':continue
            if call:
                callee=unwrap(other.get('inner',[{}])[0]) if other.get('kind')=='CallExpr' else {}
                direct_consumer=(not cpp and other.get('kind')=='CallExpr' and callee.get('kind')=='DeclRefExpr'
                                 and callee.get('referencedDecl',{}).get('kind')=='FunctionDecl')
                if between or len(op) != 2 and other.get('kind') not in ('IfStmt', 'ReturnStmt') and not direct_consumer or len(occurrences) != 1:
                    self.relay_deferrals[fn['name'], identifier].add('unknown_call_motion_or_multiple_reads')
                    continue
                if cpp and ref(expression)!=identifier:continue
                def call_local_leaf(node,allow_pointers=False):
                    value=unwrap(node)
                    if ref(value)==identifier:return True
                    if value.get('kind')=='IntegerLiteral':return True
                    if value.get('kind')=='DeclRefExpr':
                        key=ref(value);local=self.nodes.get(key,{})
                        return (local.get('kind')in('VarDecl','ParmVarDecl')and not local.get('storageClass')
                                and any(p.get('id')==fn['id']for p in self.parents.get(key,()))
                                and (integer(local.get('type')) or allow_pointers and canonical(local).endswith('*'))
                                and not self.escapes(key)and self.pure(value))
                    if value.get('kind')in('CStyleCastExpr','ImplicitCastExpr','ParenExpr'):
                        if allow_pointers and not (integer(value.get('type')) or canonical(value).endswith('*')):return False
                        return all(call_local_leaf(n,allow_pointers)for n in value.get('inner',[]))
                    if value.get('kind')=='BinaryOperator'and value.get('opcode')in('+','-','*','/','%','&','|','^','<<','>>','==','!=','<','>','<=','>='):
                        return all(call_local_leaf(n,allow_pointers)for n in value.get('inner',[]))
                    if value.get('kind')=='UnaryOperator'and value.get('opcode')in('+','-','~','!'):
                        return all(call_local_leaf(n,allow_pointers)for n in value.get('inner',[]))
                    return False
                if not (all(call_local_leaf(n,True) for n in expression.get('inner',[])[1:])
                        if direct_consumer else call_local_leaf(expression)):
                    self.relay_deferrals[fn['name'], identifier].add('unknown_call_vs_observer_order')
                    continue
                if len(op)==2 and unwrap(op[0]).get('kind') != 'DeclRefExpr':
                    anchor = self.storage(op[0])[0]
                    owner = self.nodes.get(anchor, {})
                    if (owner.get('kind') != 'ParmVarDecl' and not any(
                            parent.get('id') == fn['id'] for parent in self.parents.get(anchor, ()))):
                        continue
            else:
                observed = unwrap(expression)
                calls = [n for n, _ in walk(observed) if n.get('kind') == 'CallExpr']
                if (any(self.reviewed_call(n) and self.reviewed_call(n)['effect']=='isolated'
                        for n,_ in walk(rhs) if n.get('kind')=='CallExpr')
                        and any(self.reviewed_call(n) and self.reviewed_call(n)['effect']=='isolated' for n in calls)):
                    continue
                if calls and cpp:
                    continue
                if calls and self.forwarding_expression(expression,effects=True):calls = []
                if len(occurrences)>1 and calls:continue
                if calls and not self.single_call_argument_observer(expression, occurrences):
                    self.relay_deferrals[fn['name'], identifier].add('unreviewed_consumer_call_or_arguments')
                    continue
                if not calls and not self.forwarding_expression(expression,effects=True):
                    self.relay_deferrals[fn['name'], identifier].add('unreviewed_consumer_or_expression')
                    continue
            valid = True
            for barrier in between:
                if not cpp and barrier.get('kind') == 'DeclStmt':
                    locals_ = barrier.get('inner', [])
                    if locals_ and all(n.get('kind') == 'VarDecl' and not n.get('storageClass')
                            and (integer(n.get('type')) or canonical(n).endswith('*'))
                            and not re.search(r'\b(?:volatile|_Atomic)\b', canonical(n))
                            and n['id'] not in dependencies
                            and all(self.arithmetic_pure(child) or self.pure(child) for child in n.get('inner', []))
                            for n in locals_):
                        continue
                    valid = False;break
                part = assignment(barrier)
                if barrier.get('kind') == 'CompoundAssignOperator' and barrier.get('opcode') in ('+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>='):
                    part = barrier.get('inner', [])
                if (len(part) != 2 or not self.stable_lvalue(part[0])
                        or not (self.forwarding_expression(part[1]) or self.pure(part[1]))):
                    valid = False;break
                written = ref(part[0])
                if written:
                    target = self.nodes.get(written, {})
                    if (target.get('kind') != 'VarDecl' or target.get('storageClass') or self.escapes(written)
                            or written in dependencies or not any(p.get('id') == fn['id'] for p in self.parents.get(written, ()))):
                        valid = False;break
                elif not self.independent_vector_store(rhs, part[0]):
                    valid = False;break
            replacement = self.converted_text(pair[1], decl)
            if not valid:
                self.relay_deferrals[fn['name'], identifier].add('intervening_alias_effect_or_dependency')
            if not replacement:
                self.relay_deferrals[fn['name'], identifier].add('unsupported_value_conversion')
            if other.get('kind') == 'IfStmt':
                boolean = self.boolean_value_text(pair[1])
                if boolean:
                    replacement = '(' + boolean + ')'
            span = self.statement_span(first)
            if valid and replacement and span:
                empty = ';' if any(p.get('kind') == 'LabelStmt' for p in self.parents.get(first['id'], ())[-1:]) else ''
                group = self.group('local_value_forwarding', fn,
                    [[*span, empty]] + [[*self.span(n), replacement] for n in occurrences],
                    'Single value version; same explicit conversion; independent stores; effectful call remains adjacent direct RHS')
                group.update(value_identifier=identifier, requires_complete_refs=requires_complete)
                if initialized:
                    from refactor_source import TOKEN
                    if not any(t.lastgroup == 'comment' for t in TOKEN.finditer(self.text(first))):
                        name_end = decl.get('loc', {}).get('offset', -1) + len(decl.get('name', '').encode())
                        if span[0] < name_end < span[1]:
                            group['initialized_declaration'] = {'span': list(span),
                                'text': self.data[span[0]:name_end].decode() + ';'}
                    if 'initialized_declaration' not in group:group['requires_complete_refs'] = True
                groups.append(group)
        return groups

    def forward_shared_versions(self, fn, statements):
        """Forward one scalar load version to all its straight-line observations"""
        from refactor_c_cleanup import assignment, ref, canonical
        from refactor_c_flow import ValueFlow
        if self.source.suffix.lower() not in ('.c', '.h'):return []
        flow = self.value_flow(fn)
        if not flow.valid:return []
        groups = []
        for index, first in enumerate(statements):
            pair = assignment(first)
            initialized=False
            if first.get('kind')=='DeclStmt' and len(first.get('inner',[]))==1:
                declared=first['inner'][0]
                if (declared.get('kind')=='VarDecl' and declared.get('init')
                        and len(declared.get('inner',[]))==1 and not declared.get('storageClass')
                        and not re.search(r'\b(?:const|volatile|restrict|_Atomic)\b',canonical(declared))):
                    pair=[declared,declared['inner'][0]];initialized=True
            if len(pair) != 2:continue
            identifier = pair[0]['id'] if initialized else ref(pair[0]); declaration = self.nodes.get(identifier, {})
            if (not (self.statement_span(first) if initialized else self.declaration_edit(identifier)) or self.escapes(identifier)
                    or not integer(declaration.get('type')) or not self.pure(pair[1])):continue
            dependencies = {ref(n) for n, _ in walk(pair[1]) if ref(n)}
            if identifier in dependencies:continue
            expected = flow.reads(first, identifier)
            if not expected or len(expected) < 2 or not flow.exclusive_reads(first, identifier, expected):continue
            found = set(); uses = []; valid = True
            for other in statements[index + 1:]:
                op = assignment(other)
                declared=None
                if other.get('kind')=='CompoundAssignOperator':op=other.get('inner',[])
                if other.get('kind')=='DeclStmt':
                    locals_=other.get('inner',[])
                    if not all(n.get('kind')=='VarDecl' and not n.get('storageClass')
                               and n['id'] not in dependencies
                               and not re.search(r'\b(?:volatile|_Atomic)\b',canonical(n))
                               and all(self.arithmetic_pure(v) or self.pure(v) for v in n.get('inner',[])) for n in locals_):break
                    if len(locals_)==1 and locals_[0].get('init'):
                        declared=locals_[0];op=[declared,declared['inner'][0]]
                    elif not any(ref(n)==identifier for n,_ in walk(other)):
                        continue
                if len(op) != 2 or not (declared or self.stable_lvalue(op[0])):break
                if not declared and any(ref(n) == identifier for n, _ in walk(op[0])):break
                reads = [n for n, _ in walk(op[1]) if n.get('kind') == 'DeclRefExpr' and ref(n) == identifier]
                if not self.forwarding_expression(op[1],effects=True):break
                if reads:
                    if any(n['id'] not in expected for n in reads):valid = False;break
                    uses.extend(reads);found.update(n['id'] for n in reads)
                if found == expected:break
                written = declared['id'] if declared else ref(op[0])
                if written:
                    local = self.nodes.get(written, {})
                    if (written in dependencies or local.get('kind') != 'VarDecl'
                            or local.get('storageClass') or self.escapes(written)
                            or not any(p.get('id') == fn['id'] for p in self.parents.get(written, ()))):break
                elif not self.independent_vector_store(pair[1], op[0]):break
            if not valid or found != expected or not all(self.editable(n) for n in uses):continue
            replacement = self.converted_text(pair[1], declaration); span = self.statement_span(first)
            if not replacement or not span:continue
            group = self.group('local_value_forwarding', fn,
                [[*span, '']] + [[*self.span(n), replacement] for n in uses],
                'One complete scalar-load version across independent stores; all CFG observations covered without changing reads after writes or unknown calls')
            group.update(value_identifier=identifier, requires_complete_refs=False)
            if initialized:
                from refactor_source import TOKEN
                name_end=declaration.get('loc',{}).get('offset',-1)+len(declaration.get('name','').encode())
                if (span[0]<name_end<span[1]
                        and not any(t.lastgroup=='comment' for t in TOKEN.finditer(self.text(first)))):
                    group['initialized_declaration']={'span':list(span),'text':self.data[span[0]:name_end].decode()+';'}
                else:group['requires_complete_refs']=True
            groups.append(group)
        return groups

    def forward_stored_versions(self, fn, statements):
        """Reuse an existing same-width field store instead of retaining its snapshot"""
        from refactor_c_cleanup import assignment, ref
        from refactor_c_flow import ValueFlow
        if self.source.suffix.lower() not in ('.c', '.h'):return []
        flow = self.value_flow(fn)
        if not flow.valid:return []
        groups = []
        for index, (first, store) in enumerate(zip(statements, statements[1:])):
            pair, saved = assignment(first), assignment(store)
            if len(pair) != 2 or len(saved) != 2:continue
            identifier = ref(pair[0]); declaration = self.nodes.get(identifier, {})
            if (not self.declaration_edit(identifier) or self.escapes(identifier)
                    or ref(saved[1]) != identifier or not self.stable_lvalue(saved[0])
                    or unwrap(saved[0]).get('kind') not in ('MemberExpr', 'ArraySubscriptExpr')
                    or not self.forwarding_expression(pair[1], effects=True)):continue
            if any(ref(n) == identifier for n, _ in walk(pair[1])):continue
            src, dst = integer(declaration.get('type')), integer(saved[0].get('type'))
            if not src or not dst or src.bits != dst.bits:continue
            if src.signed != dst.signed and not self.config.get('twos_complement'):continue
            expected = flow.reads(first, identifier)
            stored_read = unwrap(saved[1]).get('id')
            if (not expected or stored_read not in expected or len(expected) < 2
                    or not flow.exclusive_reads(first,identifier,expected)):continue
            found = {stored_read}; uses = []; valid = True
            target = saved[0]; roots = {ref(n) for n, _ in walk(target) if ref(n)}
            for other in statements[index + 2:]:
                op = assignment(other)
                calls = [n for n, _ in walk(other) if n.get('kind') == 'CallExpr']
                reads = [n for n, _ in walk(other) if n.get('kind') == 'DeclRefExpr' and ref(n) == identifier]
                if len(op) == 2:
                    if any(ref(n) == identifier for n, _ in walk(op[0])) or not self.stable_lvalue(op[0]):break
                    expression = op[1]
                elif other.get('kind') == 'CallExpr':expression = other
                else:break
                if reads:
                    if any(n['id'] not in expected for n in reads):valid=False;break
                    # the only unknown call may consume these arguments after their reads
                    if calls and not self.forwarding_expression(expression):
                        if (len(calls) != 1 or not self.direct_call(expression)
                                or not all(self.forwarding_expression(n) for n in calls[0]['inner'][1:])):break
                    uses.extend(reads);found.update(n['id'] for n in reads)
                if found == expected:break
                if calls and not self.forwarding_expression(expression):break
                if not self.forwarding_expression(expression):break
                if len(op) != 2:break
                written = ref(op[0])
                if written:
                    local = self.nodes.get(written, {})
                    if (written in roots or local.get('kind') != 'VarDecl' or local.get('storageClass')
                            or self.escapes(written) or not any(p.get('id') == fn['id'] for p in self.parents.get(written, ()))):break
                elif not self.independent_vector_store(target, op[0]):break
            if not valid or found != expected or not all(self.editable(n) for n in uses):continue
            replacement = self.converted_text(target, declaration)
            value = self.converted_text(pair[1], declaration)
            a,b = self.statement_span(first),self.statement_span(store)
            if not replacement or not value or not a or not b:continue
            group = self.group('local_value_forwarding', fn,
                [[*a, self.text(target)+' = '+value+';'],[*b,'']]
                + [[*self.span(n),replacement] for n in uses],
                'Existing same-width field materializes the value at its producer; later reads reuse it only across independent stores; no new state or unknown-call motion')
            group.update(value_identifier=identifier,requires_complete_refs=False)
            groups.append(group)
        return groups

    def forward_sink_versions(self, fn, statements):
        """Advance an existing store while keeping its producer and call order"""
        from refactor_c_cleanup import assignment, ref
        from refactor_c_flow import ValueFlow
        if self.source.suffix.lower() not in ('.c', '.h'):return []
        flow = self.value_flow(fn)
        if not flow.valid:return []
        groups=[]
        for index, first in enumerate(statements):
            pair=assignment(first)
            if len(pair)!=2:continue
            identifier=ref(pair[0]);decl=self.nodes.get(identifier,{})
            if not self.declaration_edit(identifier) or self.escapes(identifier) or not integer(decl.get('type')):continue
            if any(ref(n)==identifier for n,_ in walk(pair[1])):continue
            rhs=unwrap(pair[1]);core=rhs
            while core.get('kind')=='CStyleCastExpr':core=unwrap(core['inner'][0])
            if not self.forwarding_expression(rhs,effects=True) and core.get('kind')!='CallExpr':continue
            for position, other in enumerate(statements[index+1:],index+1):
                uses=[n for n,_ in walk(other) if n.get('kind')=='DeclRefExpr' and ref(n)==identifier]
                if not uses:continue
                op=assignment(other)
                if (len(op)!=2 or len(uses)!=1 or not self.forwarding_expression(op[1])
                        or flow.reads(first,identifier)!={uses[0]['id']}
                        or not flow.exclusive_reads(first,identifier,{uses[0]['id']})
                        or unwrap(op[0]).get('kind') not in ('MemberExpr','ArraySubscriptExpr')
                        or not self.stable_lvalue(op[0])):break
                if not self.forwarding_expression(rhs,effects=True) and ref(op[1])!=identifier:break
                target=op[0];roots={ref(n) for n,_ in walk(target) if ref(n)}
                if any(not any(p.get('id')==fn['id'] for p in self.parents.get(key,()))
                       or self.nodes.get(key,{}).get('storageClass') or self.escapes(key) for key in roots):break
                roots.update(ref(n) for n,_ in walk(op[1]) if ref(n) and ref(n)!=identifier)
                valid=True
                for barrier in statements[index+1:position]:
                    part=assignment(barrier)
                    if (len(part)!=2 or not self.stable_lvalue(part[0])
                            or not self.forwarding_expression(part[1],effects=True)
                            or not self.independent_vector_store(part[1],target)):
                        valid=False;break
                    written=ref(part[0])
                    if written:
                        local=self.nodes.get(written,{})
                        if (written in roots or local.get('kind') not in ('VarDecl','ParmVarDecl') or local.get('storageClass')
                                or self.escapes(written) or not any(p.get('id')==fn['id'] for p in self.parents.get(written,()))):
                            valid=False;break
                    elif (not self.independent_vector_store(target,part[0])
                            or not self.independent_vector_store(op[1],part[0])):valid=False;break
                value=self.converted_text(pair[1],decl)
                a,b=self.statement_span(first),self.statement_span(other)
                if valid and value and a and b and self.editable(other):
                    expr=self.span(op[1]);use=self.span(uses[0])
                    if not expr or not use:break
                    expression=(self.data[expr[0]:use[0]].decode()+value+self.data[use[1]:expr[1]].decode())
                    group=self.group('local_value_forwarding',fn,
                        [[*a,self.text(target)+' = '+expression+';'],[*b,'']],
                        'Advance existing store across independently proved scalar accesses; producer and all call/RNG events retain order; no extra mutable owner')
                    group.update(value_identifier=identifier,requires_complete_refs=False);groups.append(group)
                break
        return groups

    def forward_equivalent_versions(self, fn):
        """Merge equal pure definitions at CFG joins when their memory stays unchanged"""
        from refactor_c_cleanup import assignment, ref, canonical
        from refactor_c_flow import ValueFlow
        if self.source.suffix.lower() not in ('.c','.h'):return []
        flow=self.value_flow(fn)
        if not flow.valid:return []
        definitions={}
        values={}
        for node in flow.nodes.values():
            pair=assignment(node)
            if len(pair)==2 and ref(pair[0]):
                definitions.setdefault(ref(pair[0]),[]).append(node);values[node['id']]=pair[1]
            elif node.get('kind')=='DeclStmt' and len(node.get('inner',[]))==1:
                decl=node['inner'][0]
                if decl.get('kind')=='VarDecl' and decl.get('init') and len(decl.get('inner',[]))==1:
                    definitions.setdefault(decl['id'],[]).append(node);values[node['id']]=decl['inner'][0]
        def shape(node):
            return (node.get('kind'),node.get('opcode'),node.get('castKind'),canonical(node),
                    ref(node),node.get('referencedMemberDecl'),node.get('value'),
                    tuple(shape(n) for n in node.get('inner',[])))
        groups=[]
        for identifier, producers in definitions.items():
            decl=self.nodes.get(identifier,{})
            initialized=decl.get('init') and len(producers)==1 and producers[0].get('kind')=='DeclStmt'
            if (not self.declaration_edit(identifier) and not initialized or self.escapes(identifier)
                    or not integer(decl.get('type')) or decl.get('storageClass')
                    or re.search(r'\b(?:const|volatile|restrict|_Atomic)\b',canonical(decl))):continue
            rhs=values[producers[0]['id']]
            if any(not self.statement_span(p) or not self.parents.get(p['id'])
                   or self.parents[p['id']][-1].get('kind') not in ('CompoundStmt','LabelStmt','CaseStmt','DefaultStmt')
                   for p in producers):continue
            if len(producers)==1 and not self.pure(rhs):continue
            if not self.arithmetic_pure(rhs) or any(ref(n)==identifier for n,_ in walk(rhs)):continue
            if any(shape(values[p['id']])!=shape(rhs) or not self.editable(p) for p in producers):continue
            lhs={unwrap(assignment(p)[0])['id'] for p in producers if len(assignment(p))==2}
            reads=[u for u in self.refs[identifier] if u['id'] not in lhs]
            # avoid duplicating a calculation; shared leaf loads are handled separately
            if not reads or len(reads)!=1 and not self.pure(rhs) or not all(self.editable(u) for u in reads):continue
            flow.exclusive_reads(producers[0],identifier,{reads[0]['id']})
            ids={p['id'] for p in producers};read_ids={u['id'] for u in reads}
            if any(not flow.reaching_cache[identifier].get(u['id'])
                   or not flow.reaching_cache[identifier][u['id']]<=ids for u in reads):continue
            dependencies={ref(n) for n,_ in walk(rhs) if ref(n)}
            valid=True;ids={p['id'] for p in producers}
            for producer in producers:
                pending=[(key,False) for key in flow.edges[producer['id']]];seen=set()
                while pending and valid:
                    key,dirty=pending.pop()
                    if (key,dirty) in seen:continue
                    seen.add((key,dirty));node=flow.nodes[key]
                    if key in ids:continue
                    observed=any(n.get('id') in read_ids for n,_ in walk(node)) if node.get('kind') not in ('LabelStmt','GotoStmt') else False
                    if observed:
                        if dirty:valid=False
                    part=assignment(node)
                    if len(part)==2:
                        written=ref(part[0]);local=self.nodes.get(written,{})
                        clean=self.forwarding_expression(part[1]) and self.stable_lvalue(part[0])
                        if written:
                            clean &= (written not in dependencies and local.get('kind')=='VarDecl'
                                      and not local.get('storageClass') and not self.escapes(written)
                                      and any(p.get('id')==fn['id'] for p in self.parents.get(written,())))
                        else:clean &= self.independent_vector_store(rhs,part[0])
                    elif node.get('kind')=='DeclStmt':
                        clean=all(n.get('kind')=='VarDecl' and not n.get('storageClass')
                                  and n.get('id') not in dependencies
                                  and all(self.forwarding_expression(v) for v in n.get('inner',[])) for n in node.get('inner',[]))
                    elif node.get('kind') in ('LabelStmt','GotoStmt'):clean=True
                    else:clean=self.forwarding_expression(node)
                    pending.extend((target,dirty or not clean) for target in flow.edges[key])
            if not valid:continue
            # moving into an expression with another unknown call could change a memory observation
            for use in reads:
                parents=self.parents[use['id']]
                statement=next((p for p in reversed(parents) if p.get('id') in flow.nodes),None)
                if not statement:valid=False;break
                pair=assignment(statement)
                if len(pair)==2 and not self.stable_lvalue(pair[0]):valid=False;break
                if statement.get('kind')=='DeclStmt':
                    receiver=next((p for p in reversed(parents) if p.get('kind')=='VarDecl' and p.get('init')),None)
                    if not receiver or not receiver.get('inner'):valid=False;break
                    expression=receiver['inner'][-1]
                else:expression=pair[1] if len(pair)==2 else statement
                if not self.forwarding_expression(expression):valid=False;break
            if not valid:continue
            replacement=self.converted_text(rhs,decl)
            if not replacement:continue
            group=self.group('local_value_forwarding',fn,
                [[*self.statement_span(p),';' if self.parents[p['id']][-1].get('kind') in ('LabelStmt','CaseStmt','DefaultStmt') else ''] for p in producers]+[[*self.span(u),replacement] for u in reads],
                'Identical typed pure definitions cover every incoming CFG path; source memory unchanged until the unique common observer')
            group.update(value_identifier=identifier,requires_complete_refs=True);groups.append(group)
        return groups

    def compound_updates(self, fn, nodes):
        from refactor_c_cleanup import assignment
        groups = []
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner'):
            return groups
        for statement, _ in walk(root):
            pair = assignment(statement)
            if (len(pair) != 2 or not self.editable(statement)
                    or not self.arithmetic_pure(pair[0], dereferences=True)):
                continue
            value = unwrap(pair[1]); typ = integer(pair[0].get('type'))
            if (not typ or typ.bits not in (8, 16, 32, 64) or value.get('kind') != 'BinaryOperator'
                    or value.get('opcode') not in ('|', '&', '^', '+', '-', '*', '/', '%', '<<', '>>')
                    or not self.arithmetic_pure(value, dereferences=True)):
                continue
            left, right = value['inner']; result = integer(value.get('type'))
            if not result or self.text(unwrap(left)) != self.text(pair[0]):
                continue
            member = unwrap(pair[0])
            if self.nodes.get(member.get('referencedMemberDecl'), {}).get('isBitfield'):
                continue
            groups.append(self.group('compound_update', fn,
                [[*self.span(statement), self.text(pair[0]) + ' ' + value['opcode'] + '= ' + self.text(right)]],
                'Ordinary integer lvalue with side-effect-free address and operands; identical binary operation, promotions and destination conversion'))
        if not groups:
            return []
        edits = [edit for group in groups for edit in group['edits']]
        return [self.group('compound_update', fn, edits,
            'Batch of ordinary integer updates; identical promoted operations, narrowing and statement order; no calls, volatile/atomic accesses or overloaded operators')]

    def guard_results(self, fn, nodes):
        from refactor_c_cleanup import assignment, ref
        groups = []
        for outer in nodes:
            children = outer.get('inner', [])
            if outer.get('kind') != 'IfStmt' or len(children) != 2 or children[1].get('kind') != 'CompoundStmt':
                continue
            body = children[1].get('inner', [])
            if len(body) != 2 or body[1].get('kind') != 'IfStmt' or len(body[1].get('inner', [])) != 2:
                continue
            pair = assignment(body[0]); condition, returned = body[1]['inner']
            if len(pair) != 2 or unwrap(pair[1]).get('kind') != 'CallExpr' or not self.arithmetic_pure(children[0]):
                continue
            identifier = ref(pair[0]); declaration = self.declaration_edit(identifier)
            if not declaration or len(self.refs[identifier]) != 2 or not integer(self.nodes[identifier].get('type')):
                continue
            if returned.get('kind') == 'CompoundStmt' and len(returned.get('inner', [])) == 1:
                returned = returned['inner'][0]
            if returned.get('kind') != 'ReturnStmt' or not self.editable(outer) or not self.arithmetic_pure(condition):
                continue
            uses = [n for n, _ in walk(condition) if n.get('kind') == 'DeclRefExpr' and ref(n) == identifier]
            if len(uses) != 1 or self.escapes(identifier):
                continue
            other_reads = [n for n, _ in walk(condition) if n.get('kind') == 'DeclRefExpr' and ref(n) != identifier]
            if other_reads or any(n.get('kind') in ('MemberExpr', 'ArraySubscriptExpr') for n, _ in walk(condition)):
                continue
            replacement = self.converted_text(pair[1], self.nodes[identifier])
            if not replacement:
                continue
            span = self.span(condition); use = self.span(uses[0]); text = self.text(condition)
            raw = self.data[span[0]:span[1]]
            text = (raw[:use[0]-span[0]] + replacement.encode() + raw[use[1]-span[0]:]).decode()
            groups.append(self.group('guarded_result_fold', fn,
                [declaration, [*self.span(outer), 'if ((' + self.text(children[0]) + ') && (' + text + ')) ' + self.text(returned) + ';']],
                'Nested guarded call and one signed/unsigned result test; explicit conversion and short circuit retained'))
        return groups

    def copy_loop(self, node):
        from refactor_c_cleanup import assignment, ref, constant
        children = node.get('inner', [])
        if node.get('kind') != 'ForStmt' or len(children) != 5 or children[1] or not self.editable(node):
            return None
        init, _, cond, inc, body = children
        first = assignment(init)
        if len(first) != 2 or constant(first[1]) != 0:
            return None
        index = ref(first[0])
        declaration=self.nodes.get(index,{})
        if (declaration.get('kind')!='VarDecl' or declaration.get('storageClass')
                or not any(p.get('kind')=='FunctionDecl' for p in self.parents.get(index,()))):
            return None
        if (not index or self.escapes(index) or cond.get('kind') != 'BinaryOperator' or cond.get('opcode') != '<'
                or ref(cond['inner'][0]) != index or inc.get('kind') != 'UnaryOperator'
                or inc.get('opcode') != '++' or ref(inc['inner'][0]) != index):
            return None
        count = constant(cond['inner'][1]); typ = integer(self.nodes[index].get('type'))
        if not count or count > 64 or not typ or count > typ.bounds[1]:
            return None
        if body.get('kind') == 'CompoundStmt' and len(body.get('inner', [])) == 1:
            body = body['inner'][0]
        pair = assignment(body)
        if len(pair) != 2:
            return None
        arrays = []
        for value in pair:
            value = unwrap(value)
            if value.get('kind') != 'ArraySubscriptExpr' or ref(value['inner'][1]) != index:
                return None
            arrays.append(unwrap(value['inner'][0]))
        if not all(self.pure(a) for a in arrays):
            return None
        return index, count, pair, arrays

    def storage(self, node):
        from refactor_c_cleanup import ref
        node = unwrap(node); path = []
        while node.get('kind') == 'MemberExpr':
            if node.get('name'):
                path.insert(0, node['name'])
            node = unwrap(node['inner'][0])
        return ref(node), self.layout_type(node).rstrip(' *'), '.'.join(path)

    def disjoint_storage(self, left, right):
        from refactor_c_cleanup import ref
        a, b = self.storage(left), self.storage(right)
        for pair in self.config.get('cleanup_layout', {}).get('disjoint', []):
            if any(a[1:] == tuple(x) and b[1:] == tuple(y) for x, y in (pair, pair[::-1])):
                return True
        # a nonescaping local array cannot alias an externally supplied pointer
        for node, other in ((left, right), (right, left)):
            identifier = ref(node); decl = self.nodes.get(identifier, {})
            if (decl.get('kind') == 'VarDecl' and not decl.get('storageClass') and '[' in self.type_name(decl)
                    and not self.escapes(identifier) and identifier != self.storage(other)[0]):
                uses = self.refs[identifier]
                if all(any(p.get('kind') == 'ArraySubscriptExpr' for p in self.parents.get(u['id'], ()))
                       and not any(p.get('kind') == 'UnaryOperator' and p.get('opcode') == '&' for p in self.parents.get(u['id'], ())) for u in uses):
                    return True
        return False

    def copy_chains(self, fn, nodes):
        from refactor_c_cleanup import ref, canonical
        groups = []
        if self.cpp_records_present():
            return groups
        for offset, (first, second) in enumerate(zip(nodes, nodes[1:])):
            a, b = self.copy_loop(first), self.copy_loop(second)
            if not a or not b or a[:2] != b[:2] or self.text(a[3][0]) != self.text(b[3][1]):
                continue
            identifier = ref(a[3][0]); declaration = self.declaration_edit(identifier)
            single = len(self.refs[identifier]) == 2
            following = self.copy_loop(nodes[offset+2]) if offset+2 < len(nodes) else None
            killed = bool(following and following[:2] == a[:2] and ref(following[3][0]) == identifier)
            end = self.span(second)[1]
            private = True
            for use in self.refs[identifier]:
                parents = list(self.parents[use['id']])
                while parents and parents[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):parents.pop()
                if not parents or parents[-1].get('kind') != 'ArraySubscriptExpr':
                    private = False;break
                array = parents.pop()
                while parents and parents[-1].get('kind') in ('ImplicitCastExpr', 'ParenExpr'):parents.pop()
                if parents and parents[-1].get('kind') == 'UnaryOperator' and parents[-1].get('opcode') == '&':
                    private = False;break
            no_later_observer = private and all(self.span(use) and self.span(use)[1] <= end for use in self.refs[identifier])
            if not declaration or not (single or killed or no_later_observer) or not self.disjoint_storage(a[3][1], b[3][0]):
                continue
            temporary = unwrap(a[2][0])
            if not self.same_conversion(a[2][1], temporary, b[2][0]):
                continue
            if any(self.storage(n)[0] == a[0] for n in (a[3][1], b[3][0])):
                continue
            groups.append(self.group('bounded_copy_chain', fn,
                ([declaration] if single else []) + [[*self.statement_span(first), ''], [*self.span(unwrap(b[2][1])), self.text(a[2][1])]],
                'Full bounded snapshot chain; per-element conversion composition; pinned disjoint endpoints'))
        for node in nodes:
            loop = self.copy_loop(node)
            if not loop:
                continue
            index, count, pair, arrays = loop
            independent=True
            for use in self.refs[index]:
                owner=next((p for p in reversed(self.parents.get(use['id'],())) if p.get('kind')=='ForStmt'),None)
                other=self.copy_loop(owner) if owner else None
                if not other or other[0]!=index:
                    independent=False;break
            if not independent:
                continue
            dest, src = arrays
            if not self.disjoint_storage(dest, src) or self.layout_type(dest) != self.layout_type(src):
                continue
            typ = self.layout_type(dest)
            if not re.search(r'\[\s*' + str(count) + r'\s*\]$', typ) or not integer(unwrap(pair[0]).get('type')):
                continue
            text = None
            dv, sv = self.vector_view(dest), self.vector_view(src)
            if dv and sv and dv[1] == sv[1] and count == len(self.config['cleanup_layout']['vectors'][dv[1]]['components']):
                text = dv[0] + ' = ' + sv[0] + ';'
            if dest.get('kind') == src.get('kind') == 'MemberExpr':
                d, s = unwrap(dest['inner'][0]), unwrap(src['inner'][0])
                layout = self.config.get('cleanup_layout', {}).get('vectors', {}).get(self.layout_type(d))
                if (text is None and layout and self.layout_type(d) == self.layout_type(s) and count == len(layout['components'])
                        and dest['name'] in layout['arrays'] and src['name'] == dest['name']):
                    text = self.text(d) + ' = ' + self.text(s) + ';'
            if text is None and count <= 3:
                name = self.nodes[index]['name']
                # use explicit tiny assignments instead of introducing a byte-copy call
                def at_lane(value, lane):
                    a,b=self.span(value);raw=self.data[a:b]
                    for n,_ in sorted(walk(value),key=lambda p:self.span(p[0])[0] if self.span(p[0]) else -1,reverse=True):
                        if n.get('kind')=='DeclRefExpr' and ref(n)==index:
                            x,y=self.span(n);raw=raw[:x-a]+str(lane).encode()+raw[y-a:]
                    return raw.decode()
                text='\n'.join(at_lane(pair[0],lane)+' = '+at_lane(pair[1],lane)+';' for lane in range(count))
            if (text is None and self.config.get('cleanup_layout', {}).get('standard_memcpy')
                    and re.search(rb'(?m)^\s*#\s*include\s*[<"]string\.h[>"]', self.data)
                    and not re.search(rb'(?m)^\s*#\s*define\s+memcpy\b', self.data)):
                text = 'memcpy(' + self.text(dest) + ', ' + self.text(src) + ', sizeof(' + self.text(dest) + '));'
            if text:
                edits = [[*self.statement_span(node), text]]
                a, b = self.span(node)
                if all(a <= self.span(u)[0] < b for u in self.refs[index]):
                    declaration = self.declaration_edit(index)
                    if not declaration:
                        continue
                    edits.insert(0, declaration)
                groups.append(self.group('bounded_copy_chain', fn, edits,
                    'Complete same-type fixed array copy; pinned non-overlap; aggregate representation contract or memcpy'))
        return groups

    def vector_components(self, fn, nodes):
        from refactor_c_cleanup import ref, constant, assignment
        from refactor_c_flow import ValueFlow
        root = next(n for n in fn.get('inner',[]) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or self.cpp_records_present():
            return []
        edits=[]; external_indices=set(); loop_spans=[]; flow=None
        for loop,_ in walk(root):
            children=loop.get('inner',[])
            if loop.get('kind')!='ForStmt' or len(children)!=5 or children[1] or not self.editable(loop):
                continue
            init,_,cond,inc,body=children
            local = init.get('kind')=='DeclStmt' and len(init.get('inner',[]))==1
            pair = assignment(init)
            if local:
                decl=init['inner'][0];identifier=decl.get('id')
                initial=decl.get('inner',[])[-1] if decl.get('inner') else {}
            elif len(pair)==2 and ref(pair[0]):
                identifier=ref(pair[0]);decl=self.nodes.get(identifier,{});initial=pair[1]
            else:continue
            typ=integer(decl.get('type'))
            if (not typ or typ.bounds[1] < 3 or constant(initial)!=0 or self.escapes(identifier) or decl.get('storageClass')
                    or not any(parent.get('id')==fn['id'] for parent in self.parents.get(identifier,()))
                    or re.search(r'\b(?:volatile|_Atomic)\b',self.type_name(decl))):
                continue
            if (cond.get('kind')!='BinaryOperator' or cond.get('opcode')!='<' or ref(cond['inner'][0])!=identifier
                    or constant(cond['inner'][1])!=3 or inc.get('kind')!='UnaryOperator' or inc.get('opcode')!='++' or ref(inc['inner'][0])!=identifier):
                continue
            statements=body.get('inner',[]) if body.get('kind')=='CompoundStmt' else [body]
            def expression_pure(value):
                value=unwrap(value)
                return (all(expression_pure(n)for n in value['inner'])
                        if value.get('kind')=='ConditionalOperator' else self.arithmetic_pure(value))
            if not statements or any(statement.get('kind') not in ('BinaryOperator','CompoundAssignOperator')
                    or statement.get('opcode') not in ('=','+=','-=','*=','&=','|=','^=')
                    or not all(expression_pure(c)for c in statement['inner']) for statement in statements):
                continue
            if not local:
                if flow is None:flow=self.value_flow(fn)
                observed=flow.reads(inc,identifier)
                region=self.span(loop)
                if observed is None or any(not self.span(self.nodes[key])
                        or not region[0]<=self.span(self.nodes[key])[0]<self.span(self.nodes[key])[1]<=region[1]
                        for key in observed):continue
            uses=[n for n,_ in walk(body) if n.get('kind')=='DeclRefExpr' and ref(n)==identifier]
            replacements=[];valid=bool(uses)
            for use in uses:
                chain=list(self.parents[use['id']])
                while chain and chain[-1].get('kind') in ('ImplicitCastExpr','ParenExpr'):
                    chain.pop()
                array=chain[-1] if chain else {}
                if array.get('kind')!='ArraySubscriptExpr' or ref(array['inner'][1])!=identifier:
                    valid=False;break
                base=unwrap(array['inner'][0]);view=self.vector_view(base)
                if not view:
                    private=(base.get('kind')=='DeclRefExpr' and self.nodes.get(ref(base),{}).get('kind')=='VarDecl'
                             and any(parent.get('id')==fn['id'] for parent in self.parents.get(ref(base),()))
                             and re.search(r'\[\s*3\s*\]$',self.layout_type(base)) and not self.escapes(ref(base)))
                    matrix=(base.get('kind')=='MemberExpr'
                            and [self.layout_type(unwrap(base['inner'][0])).rstrip(' *'),base.get('name')]
                            in self.config.get('cleanup_layout',{}).get('signed_arithmetic',{}).get('arrays',[]))
                    if not (private or matrix):valid=False;break
                    replacements.append((array,base,None,None,False));continue
                layout=self.config['cleanup_layout']['vectors'][view[1]]
                member=base.get('name')
                direct=layout['arrays'][0]==member or self.layout_type(unwrap(base['inner'][0])).rstrip(' *') not in self.config['cleanup_layout']['vectors']
                replacements.append((array,base,view,layout,direct))
            if not valid:
                continue
            a=self.span(statements[0])[0];last=self.statement_span(statements[-1])
            if not last:continue
            b=last[1];rendered=[]
            for lane in range(3):
                raw=self.data[a:b]
                for array,base,view,layout,direct in sorted(replacements,key=lambda row:self.span(row[0])[0],reverse=True):
                    x,y=self.span(array)
                    if direct:
                        value=(view[0][1:]+'->' if view[0].startswith('*') else view[0]+'.')+layout['components'][lane]
                    else:
                        value=self.text(base)+'['+str(lane)+']'
                    raw=raw[:x-a]+value.encode()+raw[y-a:]
                rendered.append(raw.decode())
            text='\n'.join(rendered)
            parent=self.parents[loop['id']][-1]
            if parent.get('kind') not in ('CompoundStmt','CaseStmt','DefaultStmt','LabelStmt'):
                text='{\n'+text+'\n}'
            edits.append([*self.statement_span(loop),text])
            loop_spans.append(self.span(loop))
            if not local:external_indices.add(identifier)
        removable={identifier for identifier in external_indices if all(self.span(use)
                   and any(a<=self.span(use)[0]<self.span(use)[1]<=b for a,b in loop_spans) for use in self.refs[identifier])}
        for identifier in removable:
            declaration=self.declaration_edit(identifier,removable)
            if declaration and declaration not in edits:edits.append(declaration)
        return [self.group('vector_components',fn,edits,'Fixed three-step pure vector statements; external index has no live-out value; preserve native component types and real array traversals')] if edits else []

    def c_syntax_identity_function(self, fn):
        key = id(fn)
        if key not in self._syntax_identity_cache:
            self._syntax_identity_cache[key] = (fn, self.uncached_c_syntax_identity_function(fn))
        return self._syntax_identity_cache[key][1]

    def uncached_c_syntax_identity_function(self, fn):
        from refactor_source import TOKEN
        flags = self.config.get('arguments', []) + [a for p in self.config.get('configurations', {}).values() for a in p]
        if self.source.suffix.lower() in ('.cpp', '.cc', '.cxx', '.hpp') or any('++' in a or a == '/TP' for a in flags):
            return False
        observers = {'typeof', '__typeof', '__typeof__', '__auto_type', '__LINE__', '__COUNTER__',
                     '__builtin_constant_p', '__builtin_object_size', '__builtin_dynamic_object_size',
                     '__builtin_LINE', '__builtin_COLUMN'}
        return not any(t.lastgroup == 'identifier' and t.group() in observers
                       for t in TOKEN.finditer(self.text(fn)))

    def syntax_identity_edit(self, node, replacement):
        from refactor_source import tokens
        span = self.span(node)
        if not span or not self.editable(node):return None
        old = self.text(node)
        if not old.isascii() or not replacement.isascii() or old == replacement:return None
        missing_lines = old.count('\n') - replacement.count('\n')
        if missing_lines < 0:return None
        replacement += '\n' * missing_lines
        a, b = span
        try:
            left = self.data[max(0, a - 3):a].decode('utf-8')
            right = self.data[b:b + 3].decode('utf-8')
        except UnicodeDecodeError:
            return None
        expected = tokens(left)[0] + tokens(replacement)[0] + tokens(right)[0]
        if tokens(left + replacement + right)[0] != expected:
            replacement = ' ' + replacement + ' '
            if tokens(left + replacement + right)[0] != expected:return None
        return [a, b, replacement]

    def pointer_identities(self, fn, nodes):
        from refactor_c_cleanup import canonical
        from refactor_source import tokens
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or not self.c_syntax_identity_function(fn):return []
        opaque = {'UnaryExprOrTypeTraitExpr', 'GenericSelectionExpr', 'ChooseExpr', 'TypeTraitExpr',
                  'TypeOfExprType', 'DecltypeType', 'StmtExpr'}
        primary = {'DeclRefExpr', 'MemberExpr', 'ArraySubscriptExpr', 'CallExpr', 'StringLiteral', 'CompoundLiteralExpr'}
        edits = []; occupied = []
        for node, parents in walk(root):
            if (node.get('kind') not in ('UnaryOperator', 'MemberExpr', 'BinaryOperator') or not self.editable(node)
                    or any(p.get('kind') in opaque for p in parents)
                    or any(re.search(r'\b(?:volatile|_Atomic)\b', canonical(n)) for n, _ in walk(node))):continue
            span = self.span(node)
            if any(a < span[1] and span[0] < b for a, b in occupied):continue
            target = None; prefix = None; suffix = None; member = None
            if node['kind'] == 'BinaryOperator' and node.get('opcode') in ('+', '-'):
                left, right = node['inner']; op = node['opcode']
                if unwrap(right).get('kind') == 'IntegerLiteral' and unwrap(right).get('value') == '0':
                    raw_target, zero = left, unwrap(right)
                elif op == '+' and unwrap(left).get('kind') == 'IntegerLiteral' and unwrap(left).get('value') == '0':
                    raw_target, zero = right, unwrap(left)
                else:continue
                typ = self.type_name(node)
                plain_type = re.sub(r'\b(?:const|restrict)\b', '', typ).replace(' ', '')
                if (not typ.endswith('*') or plain_type == 'void*' or '__attribute' in typ
                        or canonical(node) != canonical(raw_target)):continue
                if tokens(self.text(node))[0] != tokens(self.text(left))[0] + [op] + tokens(self.text(right))[0]:continue
                from refactor_source import TOKEN
                literal_tokens = list(TOKEN.finditer(self.text(zero)))
                if len(literal_tokens) != 1 or literal_tokens[0].lastgroup != 'number':continue
                target = unwrap(raw_target)
            elif node['kind'] == 'UnaryOperator' and node.get('inner'):
                inner = unwrap(node['inner'][0])
                if (inner.get('kind') != 'UnaryOperator' or not inner.get('inner')
                        or (node.get('opcode'), inner.get('opcode')) not in (('*', '&'), ('&', '*'))):continue
                target = unwrap(inner['inner'][0])
                if canonical(node) != canonical(target):continue
                if node['opcode'] == '*' and node.get('valueCategory') != target.get('valueCategory'):continue
                prefix = [node['opcode'], inner['opcode']]; suffix = []
            elif node['kind'] == 'MemberExpr' and node.get('name') and node.get('inner'):
                raw_base = node['inner'][0]; base = unwrap(raw_base)
                operator = '->' if node.get('isArrow') else '.'
                member = [operator, node['name']]
                if node.get('isArrow') and base.get('kind') == 'UnaryOperator' and base.get('opcode') == '&':
                    target = unwrap(base['inner'][0]); prefix = ['&']; member[0] = '.'
                elif not node.get('isArrow') and base.get('kind') == 'UnaryOperator' and base.get('opcode') == '*':
                    target = unwrap(base['inner'][0]); prefix = ['*']; member[0] = '->'
                    if target.get('kind') == 'UnaryOperator' and target.get('opcode') == '&':
                        target = unwrap(target['inner'][0]); prefix.append('&'); member[0] = '.'
                elif base.get('kind') in primary:
                    chain = raw_base; grouped = False
                    while chain.get('kind') in ('ParenExpr', 'ImplicitCastExpr') and chain.get('inner'):
                        grouped |= chain['kind'] == 'ParenExpr'; chain = chain['inner'][0]
                    if not grouped:continue
                    target = base; prefix = []
                else:continue
                suffix = [operator, node['name']]
            if target is None or not self.editable(target):continue
            a, b = self.span(target)
            if not span[0] <= a < b <= span[1]:continue
            before = [t for t in tokens(self.data[span[0]:a].decode())[0] if t not in ('(', ')')]
            after = [t for t in tokens(self.data[b:span[1]].decode())[0] if t not in ('(', ')')]
            if prefix is not None and (before != prefix or after != suffix):continue
            text = self.text(target)
            if target.get('kind') not in primary:text = '(' + text + ')'
            if member:text += ''.join(member)
            edit = self.syntax_identity_edit(node, text)
            if edit:edits.append(edit); occupied.append(span)
        return [self.group('pointer_identities', fn, edits,
            'Built-in C address/dereference, member receiver and object-pointer zero-offset identities; identical converted pointer type or leaf type/lvalue; operand evaluated once in place; macros, qualifiers, type observers and C++ retained')] if edits else []

    def discard_comma_constants(self, fn, nodes):
        from refactor_source import TOKEN, tokens
        root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
        if nodes is not root.get('inner') or not self.c_syntax_identity_function(fn):return []
        opaque = {'UnaryExprOrTypeTraitExpr', 'GenericSelectionExpr', 'ChooseExpr', 'TypeTraitExpr',
                  'TypeOfExprType', 'DecltypeType'}
        edits = []; occupied = []
        for node, parents in walk(root):
            if (node.get('kind') != 'BinaryOperator' or node.get('opcode') != ',' or len(node.get('inner', [])) != 2
                    or not parents or not self.discard_context(node, parents[-1])
                    or any(p.get('kind') in opaque for p in parents) or not self.editable(node)):continue
            left, right = node['inner']; literal = unwrap(right)
            if literal.get('kind') != 'IntegerLiteral' or not self.editable(left) or not self.editable(right):continue
            literal_tokens = list(TOKEN.finditer(self.text(literal)))
            if len(literal_tokens) != 1 or literal_tokens[0].lastgroup != 'number':continue
            if tokens(self.text(node))[0] != tokens(self.text(left))[0] + [','] + tokens(self.text(right))[0]:continue
            span = self.span(node)
            if any(a < span[1] and span[0] < b for a, b in occupied):continue
            edit = self.syntax_identity_edit(node, self.text(left))
            if edit:edits.append(edit); occupied.append(span)
        return [self.group('discarded_comma_constant', fn, edits,
            'Discarded built-in C comma result: retain complete left expression and effects; remove physical integer literal only; preserve observed returns/arguments/conditions, GNU value tails, macros and C++')] if edits else []

    def bounded_magnitudes(self, fn, nodes):
        from refactor_c_magnitude import bounded_magnitudes
        return bounded_magnitudes(self, fn, nodes)

    def word_magnitudes(self, fn, nodes):
        from refactor_c_magnitude import bounded_magnitudes
        return bounded_magnitudes(self, fn, nodes, word_mode=True)
