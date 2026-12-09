"""conservative structured control flow for local value-version liveness"""
from refactor_c_integer import walk, unwrap


class ValueFlow:
    def __init__(self, function):
        self.nodes = {}
        self.edges = {}
        self.valid = True
        self.cache = {}
        self.reaching_cache = {}
        self.defined_cache = {}
        self.version_write_cache = {}
        root = next(n for n in function['inner'] if n.get('kind') == 'CompoundStmt')
        self.labels = {n['declId']: self.add(n) for n, _ in walk(root)
                       if n.get('kind') == 'LabelStmt' and n.get('declId')}
        try:
            self.entry = self.build(root, None, None, None, None)
        except ValueError:
            self.valid = False

    def add(self, node):
        key = node.get('id') or 'flow-' + str(len(self.nodes))
        self.nodes[key] = node
        self.edges.setdefault(key, set())
        return key

    def link(self, key, *targets):
        self.edges[key].update(t for t in targets if t is not None)
        return key

    def build(self, node, after, stop, again, labels):
        kind = node.get('kind'); children = node.get('inner', [])
        if not kind:
            return after
        if kind == 'CompoundStmt':
            for child in reversed(children):
                after = self.build(child, after, stop, again, labels)
            return after
        if kind == 'IfStmt':
            if len(children) not in (2, 3):
                raise ValueError('unsupported conditional initializer')
            key = self.add(children[0])
            left = self.build(children[1], after, stop, again, labels)
            right = self.build(children[2], after, stop, again, labels) if len(children) == 3 else after
            return self.link(key, left, right)
        if kind in ('WhileStmt', 'DoStmt'):
            if len(children) != 2:
                raise ValueError('unsupported loop declaration')
            condition, body = children if kind == 'WhileStmt' else children[::-1]
            key = self.add(condition)
            start = self.build(body, key, after, key, labels)
            self.link(key, start, after)
            return key if kind == 'WhileStmt' else start
        if kind == 'ForStmt':
            if len(children) != 5 or children[1]:
                raise ValueError('unsupported for declaration')
            initial, _, condition, increment, body = children
            key = self.add(condition)
            step = self.link(self.add(increment), key) if increment else key
            start = self.build(body, step, after, step, labels)
            self.link(key, start, after)
            return self.build(initial, key, stop, again, labels)
        if kind == 'SwitchStmt':
            if len(children) != 2:
                raise ValueError('unsupported switch initializer')
            entries = []
            self.build(children[1], after, after, again, entries)
            key = self.add(children[0])
            self.link(key, *(entry for _, entry in entries))
            if not any(default for default, _ in entries):
                self.link(key, after)
            return key
        if kind in ('CaseStmt', 'DefaultStmt'):
            if labels is None:
                raise ValueError('unbound case')
            entry = self.build(children[-1], after, stop, again, labels)
            labels.append((kind == 'DefaultStmt', entry))
            return entry
        if kind == 'BreakStmt':
            return stop
        if kind == 'ContinueStmt':
            return again
        if kind == 'ReturnStmt':
            return self.add(node)
        if kind == 'LabelStmt':
            key = self.labels[node['declId']]
            return self.link(key, self.build(children[-1], after, stop, again, labels))
        if kind == 'GotoStmt':
            target = self.labels.get(node.get('targetLabelDeclId'))
            if target is None:
                raise ValueError('unbound goto')
            return self.link(self.add(node), target)
        if kind in ('IndirectGotoStmt', 'CXXTryStmt', 'CXXThrowExpr', 'CXXForRangeStmt'):
            raise ValueError('unmodelled control flow')
        if kind == 'AttributedStmt':
            return self.build(children[-1], after, stop, again, labels)
        if any(n.get('kind') in ('BreakStmt', 'ContinueStmt', 'ReturnStmt', 'GotoStmt', 'IndirectGotoStmt') for n, _ in walk(node)):
            raise ValueError('nested expression jump')
        return self.link(self.add(node), after)

    def exclusive_reads(self, definition, identifier, uses):
        """Every observer must receive this definition on all incoming CFG paths"""
        from refactor_c_cleanup import assignment, ref
        if not self.valid:return False
        if identifier not in self.reaching_cache:
            incoming = {self.entry: {None}}; pending = [self.entry]
            reads = {}
            while pending:
                key = pending.pop(); node = self.nodes[key]; before = incoming[key]
                if node.get('kind') in ('LabelStmt', 'GotoStmt'):
                    output = before
                else:
                    pair = assignment(node)
                    lhs = unwrap(pair[0]).get('id') if len(pair) == 2 and ref(pair[0]) == identifier else None
                    for use,_ in walk(node):
                        if use.get('kind') == 'DeclRefExpr' and ref(use) == identifier and use['id'] != lhs:
                            reads.setdefault(use['id'],set()).update(before)
                    defines = lhs is not None or any(n.get('kind') == 'VarDecl' and n.get('id') == identifier for n,_ in walk(node))
                    defines |= any(n.get('kind') == 'CompoundAssignOperator' and ref(n['inner'][0]) == identifier
                                   or n.get('kind') == 'UnaryOperator' and n.get('opcode') in ('++','--') and ref(n['inner'][0]) == identifier
                                   for n,_ in walk(node))
                    output = {key} if defines else before
                for target in self.edges[key]:
                    previous = incoming.setdefault(target,set())
                    if not output <= previous:
                        previous.update(output);pending.append(target)
            self.reaching_cache[identifier] = reads
        return all(self.reaching_cache[identifier].get(use) == {definition['id']} for use in uses)

    def reads(self, definition, identifier):
        from refactor_c_cleanup import assignment, ref
        cache_key = definition['id'], identifier
        if cache_key in self.cache:
            return self.cache[cache_key]
        if not self.valid or definition['id'] not in self.nodes:
            return None
        pending = list(self.edges[definition['id']]); visited = set(); uses = set()
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key); node = self.nodes[key]
            if node.get('kind') in ('LabelStmt', 'GotoStmt'):
                pending.extend(self.edges[key])
                continue
            pair = assignment(node)
            killed = len(pair) == 2 and ref(pair[0]) == identifier
            lhs = unwrap(pair[0]).get('id') if killed else None
            uses.update(n['id'] for n, _ in walk(node) if n.get('kind') == 'DeclRefExpr'
                        and ref(n) == identifier and n.get('id') != lhs)
            if not killed:
                pending.extend(self.edges[key])
        self.cache[cache_key] = uses
        return uses

    def node_writes(self):
        """Collect explicit scalar definitions, keeping label wrappers out of the graph"""
        from refactor_c_cleanup import ref
        if hasattr(self, '_node_writes'):
            return self._node_writes
        self._node_writes = {};self._node_ids = {}
        for key,node in self.nodes.items():
            children = [] if node.get('kind') in ('LabelStmt','GotoStmt') else [n for n,_ in walk(node)]
            writes = set()
            self._node_ids[key] = {n.get('id') for n in children}
            for n in children:
                if n.get('kind') == 'VarDecl':writes.add(n['id'])
                if (n.get('kind') == 'BinaryOperator' and n.get('opcode') == '='
                        or n.get('kind') == 'CompoundAssignOperator'
                        or n.get('kind') == 'UnaryOperator' and n.get('opcode') in ('++','--')):
                    identifier = ref(n['inner'][0])
                    if identifier:writes.add(identifier)
            self._node_writes[key] = writes
        return self._node_writes

    def definitely_defined(self, observation, identifier, parameter=False):
        """Prove initialization on every incoming path before a pure scalar observation"""
        from refactor_c_cleanup import assignment, ref
        if not self.valid or observation.get('id') not in self.nodes:return False
        cache_key = identifier, parameter
        if cache_key not in self.defined_cache:
            incoming = {};pending = [(self.entry, parameter)];seen = set()
            while pending:
                key,before = pending.pop()
                if (key,before) in seen:continue
                seen.add((key,before));incoming.setdefault(key,set()).add(before)
                node = self.nodes[key];after = before
                pair = assignment(node)
                if len(pair) == 2 and ref(pair[0]) == identifier:
                    after = before if any(ref(n) == identifier for n,_ in walk(pair[1])) else True
                elif node.get('kind') == 'DeclStmt':
                    for decl in node.get('inner',[]):
                        if decl.get('kind') == 'VarDecl' and decl.get('id') == identifier:
                            after = bool(decl.get('init') and not any(ref(n) == identifier for n,_ in walk(decl)))
                pending.extend((target,after) for target in self.edges[key])
            self.defined_cache[cache_key] = incoming
        return self.defined_cache[cache_key].get(observation['id']) == {True}

    def stable_until_reads(self, definition, identifier, dependency, uses):
        """Exclude writes only on this value version's producer-to-observer paths"""
        if not self.valid or definition.get('id') not in self.nodes or not uses:return False
        cache_key = definition['id'], identifier, frozenset(uses)
        if cache_key not in self.version_write_cache:
            writes = self.node_writes();reachable = set();edges = {}
            pending = list(self.edges[definition['id']])
            while pending:
                key = pending.pop()
                if key in reachable:continue
                reachable.add(key)
                edges[key] = set() if identifier in writes[key] else self.edges[key]
                pending.extend(edges[key])
            observed = set();targets = set();reverse = {}
            for key in reachable:
                matching = self._node_ids[key] & set(uses)
                if matching:observed.update(matching);targets.add(key)
                for target in edges[key]:reverse.setdefault(target,set()).add(key)
            if observed != set(uses):
                self.version_write_cache[cache_key] = None
            else:
                pending = list(targets);relevant = set()
                while pending:
                    key = pending.pop()
                    if key in relevant:continue
                    relevant.add(key);pending.extend(reverse.get(key,()))
                self.version_write_cache[cache_key] = set().union(*(writes[key] for key in relevant))
        changed = self.version_write_cache[cache_key]
        return changed is not None and dependency not in changed
