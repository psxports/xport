"""Normalize bounded captured magnitudes without adding calls or evaluations"""
import re

from refactor_c_integer import Analyzer, I32, U32, Value, convert, integer, physical_span, unwrap, walk
from refactor_source import TOKEN


class CapturedReadBounds(Analyzer):
    """Use scalar read types only after the unchanged producer returns"""
    def value(self, node, removed=frozenset()):
        typ = integer(node.get('type'))
        if node.get('kind') == 'ArraySubscriptExpr' and typ and typ.bits <= 32:
            return Value(typ, typ.bounds, ('captured_read', physical_span(node, self.source), typ.bits, typ.signed))
        if node.get('kind') == 'BinaryOperator' and node.get('opcode') in ('&', '|', '^') and typ in (I32, U32):
            parts = [self.value(n, removed) for n in node['inner']]
            if all(p and p.safe and p.bounds[0] == p.bounds[1] for p in parts):
                left, right = [convert(p, typ, self.twos) for p in parts]
                a, b = left.bounds[0], right.bounds[0]
                result = a & b if node['opcode'] == '&' else a | b if node['opcode'] == '|' else a ^ b
                return Value(typ, (result, result), ('constant', result), left.safe and right.safe,
                             left.warnings | right.warnings)
        return super().value(node, removed)


def bounded_magnitudes(ctx, fn, nodes, *, word_mode=False):
    from refactor_c_cleanup import ref

    root = next(n for n in fn.get('inner', []) if n.get('kind') == 'CompoundStmt')
    if (nodes is not root.get('inner') or not ctx.config.get('twos_complement')
            or 'cleanup_macro_names' not in ctx.config
            or not ctx.c_syntax_identity_function(fn)
            or any(n.get('kind') in ('GCCAsmStmt', 'MSAsmStmt', 'AsmStmt') for n, _ in walk(root))):
        return []
    macros = set(ctx.config['cleanup_macro_names'])
    function_names = {t.group() for t in TOKEN.finditer(ctx.text(fn)) if t.lastgroup == 'identifier'}
    opaque = {'UnaryExprOrTypeTraitExpr', 'GenericSelectionExpr', 'ChooseExpr', 'TypeTraitExpr',
              'TypeOfExprType', 'DecltypeType', 'StmtExpr'}

    def word(node):
        while node.get('kind') in ('ParenExpr', 'ImplicitCastExpr', 'CStyleCastExpr'):
            children = node.get('inner', [])
            if len(children) != 1:
                return None
            outer, inner = integer(node.get('type')), integer(children[0].get('type'))
            if not outer or not inner or outer.bits != 32 or inner.bits != 32:
                return None
            node = children[0]
        return node

    def local(node):
        node = word(node)
        if not node or node.get('kind') != 'DeclRefExpr':
            return None
        identifier = ref(node)
        decl = ctx.nodes.get(identifier, {})
        if (decl.get('kind') not in (('VarDecl', 'ParmVarDecl') if word_mode else ('VarDecl',))
                or decl.get('storageClass') or integer(decl.get('type')) not in ((I32, U32) if word_mode else (I32,))
                or not any(p.get('id') == fn['id'] for p in ctx.parents.get(identifier, ()))
                or re.search(r'\b(?:volatile|_Atomic|const)\b', ctx.type_name(decl))):
            return None
        return identifier

    def flatten(node):
        node = unwrap(node)
        if node.get('kind') == 'BinaryOperator' and node.get('opcode') == ',':
            return flatten(node['inner'][0]) + flatten(node['inner'][1])
        return [node]

    def assignment(node):
        node = word(node)
        return node if node and node.get('kind') == 'BinaryOperator' and node.get('opcode') == '=' else None

    edits, occupied, removed = [], [], set()
    engine = ctx.numeric_engine()
    for node, parents in walk(root):
        if (node.get('kind') != 'BinaryOperator' or node.get('opcode') != ',' or not ctx.editable(node)
                or any(p.get('kind') in opaque for p in parents)
                or any(re.search(r'\b(?:volatile|_Atomic)\b', ctx.type_name(n)) for n, _ in walk(node))):
            continue
        span = ctx.span(node)
        if any(a < span[1] and span[0] < b for a, b in occupied):
            continue
        if any(t.lastgroup == 'identifier' and t.group() in macros for t in TOKEN.finditer(ctx.text(node))):
            continue
        parts = flatten(node)
        if len(parts) not in ((2, 3) if word_mode else (3,)):
            continue
        capture = assignment(parts[0]) if len(parts) == 3 else None
        sign_store = assignment(parts[-2])
        if not sign_store or len(parts) == 3 and not capture:
            continue
        sign_id = local(sign_store['inner'][0])
        shift = word(sign_store['inner'][1])
        if (not shift or shift.get('kind') != 'BinaryOperator' or shift.get('opcode') != '>>'
                or integer(shift['inner'][0].get('type')) != I32):
            continue
        value_id = local(shift['inner'][0])
        if (not value_id or not sign_id or value_id == sign_id
                or capture and local(capture['inner'][0]) != value_id):
            continue
        if word_mode:
            sign_decl = ctx.nodes[sign_id]
            if (sign_decl.get('kind') != 'VarDecl' or sign_decl.get('init')
                    or not ctx.declaration_edit(sign_id)):
                continue
        amount = unwrap(shift['inner'][1])
        if amount.get('kind') != 'IntegerLiteral' or amount.get('value') != '31':
            continue
        xor = word(parts[-1])
        if not xor or xor.get('kind') != 'BinaryOperator' or xor.get('opcode') != '^':
            continue
        left, right = xor['inner']
        if local(right) != sign_id:
            continue
        addition = word(left)
        if (not addition or addition.get('kind') != 'BinaryOperator' or addition.get('opcode') != '+'
                or {local(n) for n in addition['inner']} != {value_id, sign_id}
                or integer(addition.get('type')) not in (I32, U32) or integer(xor.get('type')) not in (I32, U32)):
            continue
        name = ctx.nodes[value_id]['name']
        if word_mode:
            spellings = ctx.config.get('type_spellings', {})
            signed, unsigned = spellings.get('signed32'), spellings.get('unsigned32')
            def trusted(spelling, expected):
                if not spelling:
                    return False
                names = {t.group() for t in TOKEN.finditer(spelling) if t.lastgroup == 'identifier'}
                if not hasattr(ctx, '_magnitude_typedefs'):
                    ctx._magnitude_typedefs = {}
                    for declaration in ctx.nodes.values():
                        if declaration.get('kind') == 'TypedefDecl':
                            ctx._magnitude_typedefs.setdefault(declaration.get('name'), set()).add(integer(declaration.get('type')))
                keywords = {'signed', 'unsigned', 'char', 'short', 'int', 'long', '__int32', '__int64'}
                return (not names & macros and names <= function_names
                        and all(ctx._magnitude_typedefs.get(name) == {expected} for name in names - keywords)
                        and integer({'qualType': ctx.type_name({'type': {'qualType': spelling}})}) == expected)
            if not trusted(signed, I32) or not trusted(unsigned, U32):
                continue
            expression = '(' + signed + ')' if integer(xor.get('type')) == I32 else ''
            expression += '((' + signed + ')' + name + ' < 0 ? -(' + unsigned + ')' + name + ' : (' + unsigned + ')' + name + ')'
        else:
            value = engine.value(capture['inner'][1])
            if value is None:
                if not hasattr(ctx, '_captured_read_bounds'):
                    ctx._captured_read_bounds = CapturedReadBounds(ctx.tree, ctx.data, ctx.source, ctx.config)
                value = ctx._captured_read_bounds.value(capture['inner'][1])
            value = convert(value, I32, engine.twos) if value else None
            if not value or not value.safe or value.bounds[0] <= I32.bounds[0] or value.bounds[1] > I32.bounds[1]:
                continue
            name = ctx.nodes[value_id]['name']
            expression = '(' + name + ' < 0 ? -' + name + ' : ' + name + ')'
            if integer(xor.get('type')) == U32:
                spelling = ctx.config.get('type_spellings', {}).get('unsigned32', 'unsigned int')
                spelling_names = {t.group() for t in TOKEN.finditer(spelling) if t.lastgroup == 'identifier'}
                if (spelling_names & macros or integer({'qualType': ctx.type_name({'type': {'qualType': spelling}})}) != U32
                        or integer({'qualType': spelling}) != U32 and not spelling_names <= function_names):
                    continue
                expression = '(' + spelling + ')' + expression
        third_span, xor_span = ctx.span(parts[-1]), ctx.span(xor)
        if not third_span or not xor_span or not third_span[0] <= xor_span[0] < xor_span[1] <= third_span[1]:
            continue
        third = (ctx.data[third_span[0]:xor_span[0]].decode('utf-8') + expression
                 + ctx.data[xor_span[1]:third_span[1]].decode('utf-8'))
        allowed = (ctx.span(sign_store), xor_span)
        private_sign = all(ctx.span(use) and any(a <= ctx.span(use)[0] < ctx.span(use)[1] <= b for a, b in allowed)
                           for use in ctx.refs[sign_id])
        leaves = [ctx.text(parts[0])] if capture else []
        if not private_sign:
            leaves.append(ctx.text(sign_store))
        leaves.append(third)
        edit = ctx.syntax_identity_edit(node, '(' + ', '.join(leaves) + ')')
        if edit:
            edits.append(edit)
            occupied.append(span)
            if private_sign:
                removed.add(sign_id)
    for identifier in removed:
        declaration = ctx.declaration_edit(identifier, removed)
        if declaration and declaration not in edits:
            line_start = ctx.data.rfind(b'\n', 0, declaration[0]) + 1
            if not declaration[2].strip() and not ctx.data[line_start:declaration[0]].strip():
                declaration[0] = line_start
            old = ctx.data[declaration[0]:declaration[1]].decode('utf-8')
            declaration[2] += '\n' * (old.count('\n') - declaration[2].count('\n'))
            edits.append(declaration)
    edits.sort(key=lambda edit: (edit[0], edit[1], edit[2]))
    if not edits:
        return []
    group = ctx.group('word_magnitude' if word_mode else 'bounded_magnitude', fn, edits,
        'Exact fixed32 sign-mask magnitude; retain source assignment and result type, including INT_MIN; no calls or repeated producers' if word_mode else
        'Captured signed32 input has a safe interval excluding INT32_MIN; conditional magnitude preserves fixed32 result/outer casts and producer point; remove only private covered sign stores; no helper call or repeated producer')
    group['preserve_line_counts'] = True
    return [group]
