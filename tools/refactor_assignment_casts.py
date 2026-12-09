"""Plan destination integer-cast cleanup with a bounded syntax AST and explicit types

This frontend never compiles or executes C. Callers supply actual function text,
fixed integer aliases, visible macro names and reviewed direct-call return types.
Unknown pointer/record/SDK types and preprocessing bodies remain unsupported.
"""
import re
from pycparser import CParser, c_ast

INTEGER_TYPES = {'uint8': (8, False), 'sint8': (8, True),
                 'uint16': (16, False), 'sint16': (16, True),
                 'uint32': (32, False), 'sint32': (32, True),
                 'uint64': (64, False), 'sint64': (64, True)}
NONCODE = re.compile(r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\])*"|\'(?:\\[\s\S]|[^\'\\])*\'')
BUILTIN_INTS = {'char', 'signed', 'unsigned', 'short', 'int', 'long', '_Bool'}
INTEGER_CONSTANTS = {'char', 'int', 'unsigned int', 'long int', 'unsigned long int',
                     'long long int', 'unsigned long long int'}


def identifiers(node):
    result = set()
    if node is not None:
        if isinstance(node, c_ast.ID): result.add(node.name)
        for _, child in node.children(): result.update(identifiers(child))
    return result


def code_mask(text):
    return NONCODE.sub(lambda m: ''.join('\n' if c == '\n' else ' ' for c in m[0]), text)


def clean_comments(text):
    return NONCODE.sub(lambda m: ''.join('\n' if c == '\n' else ' ' for c in m[0])
                       if m[0].startswith('/') else m[0], text)


def spelling(node):
    if isinstance(node, c_ast.Typename): node = node.type
    if isinstance(node, c_ast.TypeDecl) and isinstance(node.type, c_ast.IdentifierType):
        return ' '.join(node.type.names)
    return None


def plan_function(source, type_names=(), macros=(), function_returns=None,
                  integer_types=None, twos_complement=False):
    """Return prefix-only edits; expression tokens/parentheses stay unchanged"""
    integers = dict(INTEGER_TYPES if integer_types is None else integer_types)
    macros = set(macros)
    if macros & set(integers):
        return {'status': 'unsupported', 'reason': 'Integer alias is a macro', 'edits': []}
    masked = code_mask(source)
    if re.search(r'(?m)^\s*#', masked) or re.search(r'\\\r?\n', source):
        return {'status': 'unsupported', 'reason': 'Preprocessing or line-splice body', 'edits': []}
    names = sorted(set(type_names) | set(integers))
    stub = ''.join('typedef int ' + name + ';\n' for name in names)
    try:
        parsed = CParser().parse(stub + clean_comments(source))
        if len(parsed.ext) != len(names) + 1:
            return {'status': 'unsupported', 'reason': 'One complete function required', 'edits': []}
        tree = parsed.ext[-1]
    except Exception as error:
        return {'status': 'unsupported', 'reason': str(error), 'edits': []}
    if not isinstance(tree, c_ast.FuncDef):
        return {'status': 'unsupported', 'reason': 'One complete function required', 'edits': []}
    if tree.decl.name in macros:
        return {'status': 'unsupported', 'reason': 'Function name is a macro', 'edits': []}
    shadows = []
    def shadow_check(node):
        if isinstance(node, c_ast.Typedef) and node.name in integers: shadows.append(node.name)
        for _, child in node.children(): shadow_check(child)
    shadow_check(tree)
    if shadows:
        return {'status': 'unsupported', 'reason': 'Local integer typedef shadow', 'edits': []}
    scopes = [{}]
    returns = dict(function_returns or {})
    return_type = tree.decl.type.type
    edits, excluded = [], []
    line_starts = [0]
    for match in re.finditer('\n', source): line_starts.append(match.end())
    stub_lines = len(names)

    def lookup(name):
        for scope in reversed(scopes):
            if name in scope: return scope[name]
        return None

    def resolved_type(node):
        if isinstance(node, c_ast.ID): return lookup(node.name)
        if isinstance(node, c_ast.ArrayRef):
            base = resolved_type(node.name)
            return base.type if isinstance(base, (c_ast.PtrDecl, c_ast.ArrayDecl)) else None
        if isinstance(node, c_ast.UnaryOp) and node.op == '*':
            base = resolved_type(node.expr)
            return base.type if isinstance(base, c_ast.PtrDecl) else None
        return None

    def integer_type(node):
        name = spelling(node)
        return name in integers or (name is not None and set(name.split()) <= BUILTIN_INTS)

    def integer_expr(node):
        if node is None: return False
        if isinstance(node, c_ast.Constant): return node.type in INTEGER_CONSTANTS
        if isinstance(node, (c_ast.ID, c_ast.ArrayRef)):
            return integer_type(resolved_type(node))
        if isinstance(node, c_ast.Cast): return integer_type(node.to_type)
        if isinstance(node, c_ast.UnaryOp):
            if node.op in ('sizeof', '_Alignof', '!', 'alignof', '__alignof', '__alignof__'): return True
            if node.op == '*': return integer_type(resolved_type(node))
            return node.op in ('+', '-', '~', 'p++', 'p--', '++', '--') and integer_expr(node.expr)
        if isinstance(node, c_ast.BinaryOp):
            if node.op in ('==', '!=', '<', '<=', '>', '>=', '&&', '||'): return True
            return integer_expr(node.left) and integer_expr(node.right)
        if isinstance(node, c_ast.TernaryOp):
            return integer_expr(node.iftrue if node.iftrue is not None else node.cond) and integer_expr(node.iffalse)
        if isinstance(node, c_ast.ExprList): return bool(node.exprs) and integer_expr(node.exprs[-1])
        if isinstance(node, c_ast.Assignment): return integer_type(resolved_type(node.lvalue))
        if isinstance(node, c_ast.FuncCall) and isinstance(node.name, c_ast.ID):
            name = node.name.name
            local = lookup(name)
            if local is not None:
                if isinstance(local, c_ast.PtrDecl): local = local.type
                return isinstance(local, c_ast.FuncDecl) and integer_type(local.type)
            return returns.get(name) in integers
        return False

    def candidate(node, destination, context):
        target = spelling(destination)
        if target not in integers or not isinstance(node, c_ast.Cast): return
        if identifiers(node) & macros:
            excluded.append({'reason': 'Macro in candidate expression', 'context': context}); return
        while isinstance(node, c_ast.Cast):
            cast = spelling(node.to_type)
            if cast not in integers: break
            if not (cast == target or (twos_complement and integers[cast][0] >= integers[target][0])):
                excluded.append({'reason': 'Intermediate narrowing must remain', 'context': context}); break
            if not integer_expr(node.expr):
                excluded.append({'reason': 'Pointer/opaque/noninteger source', 'context': context}); break
            line = node.coord.line - stub_lines
            at = line_starts[line - 1] + node.coord.column - 1
            prefix = re.match(r'\(\s*(?:(?:const|volatile)\s+)*' + re.escape(cast) + r'\s*\)', masked[at:])
            if prefix is None:
                raise ValueError('Cast coordinate/type mismatch at ' + str((line, node.coord.column)))
            if '/' in source[at:at+prefix.end()]:
                excluded.append({'reason': 'Comment in cast prefix', 'context': context}); break
            edits.append({'start': at, 'before': source[at:at+prefix.end()], 'after': '',
                          'cast_type': cast, 'destination_type': target, 'context': context,
                          'rule': 'Same conversion at destination' if cast == target else 'Final low-bit congruence on fixed two-complement types'})
            node = node.expr

    def visit(node):
        if node is None: return
        if isinstance(node, c_ast.Compound):
            scopes.append({})
            for child in node.block_items or []: visit(child)
            scopes.pop(); return
        if isinstance(node, c_ast.For):
            scopes.append({})
            visit(node.init); visit(node.cond); visit(node.next); visit(node.stmt)
            scopes.pop(); return
        if isinstance(node, c_ast.Decl):
            if node.name:
                scopes[-1][node.name] = node.type
                if node.name not in macros: candidate(node.init, node.type, 'initializer:' + node.name)
            visit(node.init); return
        if isinstance(node, c_ast.Assignment):
            if node.op == '=':
                if not (identifiers(node.lvalue) & macros): candidate(node.rvalue, resolved_type(node.lvalue), 'assignment')
            visit(node.lvalue); visit(node.rvalue); return
        if isinstance(node, c_ast.Return):
            candidate(node.expr, return_type, 'return')
            visit(node.expr); return
        for _, child in node.children(): visit(child)
    for param in tree.decl.type.args.params if tree.decl.type.args else []:
        if isinstance(param, c_ast.Decl): scopes[0][param.name] = param.type
    visit(tree.body)
    distinct = {edit['start']: edit for edit in edits}
    if len(distinct) != len(edits):
        raise ValueError('Overlapping cast planning contexts')
    return {'status': 'planned', 'edits': sorted(edits, key=lambda e:e['start'], reverse=True),
            'excluded': excluded, 'qualification': 'Explicit fixed aliases/local scopes only; opaque fields/globals/SDK returns retained; no arithmetic operand rewrites or compiler claims'}
