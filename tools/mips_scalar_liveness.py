"""Conservative read-before-overwrite analysis for one incoming MIPS GPR."""
from collections import deque

from mips_equiv import decode


class ScalarLiveness:
    def __init__(self, images, parents=None, register=2, node_limit=50000, call_limit=64,
                 entry_kills=None):
        if type(register) is not int or not 1 <= register <= 31:
            raise ValueError('Scalar register must be a writable GPR')
        self.images = images
        self.parents = parents or {}
        self.register = register
        self.node_limit = node_limit
        self.call_limit = call_limit
        self.entry_kills = entry_kills or {}
        if any(not isinstance(contract, dict) or contract.get('register') != register
               for contract in self.entry_kills.values()):
            raise ValueError('Entry result contracts must name the tracked register')
        self.cache = {}
        self.active = set()

    def resolve(self, image, target):
        if target in self.images.get(image, {}):
            return image
        parent = self.parents.get(image)
        if target in self.images.get(parent, {}):
            return parent
        return None

    @staticmethod
    def control(word):
        opcode, rs, rt, function = word >> 26, word >> 21 & 31, word >> 16 & 31, word & 63
        if opcode == 3:
            return 'call'
        if opcode == 2:
            return 'jump'
        if opcode == 0 and function in (8, 9):
            return 'return' if function == 8 and rs == 31 else 'indirect'
        if opcode in (4, 5, 6, 7) or opcode == 1 and rt in (0, 1):
            return 'branch'
        return None

    @staticmethod
    def effects(word):
        opcode, rs, rt, rd, function = (word >> 26, word >> 21 & 31,
                                       word >> 16 & 31, word >> 11 & 31, word & 63)
        if opcode == 0 and function in (8, 9):
            return {rs}, ({rd} if function == 9 else set()), False
        if opcode == 3:
            return set(), {31}, False
        if opcode == 8 or opcode == 0 and function in (32, 34):
            return None
        decoded = decode(word)
        if decoded is None:
            return None
        reads, writes, unused, delayed = decoded
        if opcode in (4, 5) and rs == rt:
            reads = ()
        return set(reads), set(writes), delayed

    def instruction(self, image, pc, pending, *, delay_slot=False):
        word = self.images.get(image, {}).get(pc)
        if word is None:
            return 'UNKNOWN', False, 'missing instruction'
        if delay_slot and self.control(word):
            return 'UNKNOWN', False, 'control transfer in delay slot'
        effects = self.effects(word)
        if effects is None:
            return 'UNKNOWN', False, 'unsupported instruction'
        reads, writes, delayed = effects
        if self.register in reads:
            return 'READ', False, 'incoming scalar read before overwrite'
        if pending:
            return 'KILL', False, 'previous delayed load completes after this instruction'
        if self.register in writes:
            if delayed:
                return None, True, None
            return 'KILL', False, 'immediate overwrite before read'
        return None, False, None

    def analyze(self, image, entry, pending=False):
        key = image, entry, pending
        if key in self.cache:
            return self.cache[key]
        if key in self.active or len(self.active) >= self.call_limit:
            return {'UNKNOWN': {'image': image, 'site': entry, 'reason': 'recursive/call-depth boundary'}}
        self.active.add(key)
        queue = deque([(image, entry, pending)])
        visited = set()
        outcomes = {}

        def finish(kind, current_image, site, reason, **extra):
            outcomes.setdefault(kind, dict(image=current_image, site=site, reason=reason, **extra))

        try:
            while queue:
                current_image, pc, delayed = queue.popleft()
                state = current_image, pc, delayed
                if state in visited:
                    continue
                if len(visited) >= self.node_limit:
                    finish('UNKNOWN', current_image, pc, 'node limit')
                    break
                visited.add(state)
                boundary = self.entry_kills.get((current_image, pc))
                if boundary is not None:
                    finish('KILL', current_image, pc, 'reviewed entry kills incoming scalar',
                           boundary=boundary)
                    continue
                outcome, next_pending, reason = self.instruction(current_image, pc, delayed)
                if outcome:
                    finish(outcome, current_image, pc, reason)
                    continue
                word = self.images[current_image][pc]
                control = self.control(word)
                if control is None:
                    queue.append((current_image, pc + 4, next_pending))
                    continue
                outcome, slot_pending, reason = self.instruction(
                    current_image, pc + 4, next_pending, delay_slot=True)
                if outcome:
                    finish(outcome, current_image, pc + 4, reason, transfer_site=pc)
                    continue
                if control == 'return':
                    finish('RETURN_PENDING' if slot_pending else 'RETURN', current_image, pc,
                           'ordinary return preserving scalar', delay_site=pc + 4)
                    continue
                if control == 'indirect':
                    finish('UNKNOWN', current_image, pc, 'unresolved indirect transfer')
                    continue
                if control in ('call', 'jump'):
                    target = ((pc + 4) & 0xF0000000) | ((word & 0x3FFFFFF) << 2)
                    selected = self.resolve(current_image, target)
                    if selected is None:
                        finish('UNKNOWN', current_image, pc, 'unresolved direct target', target=target)
                    elif control == 'jump':
                        queue.append((selected, target, slot_pending))
                    else:
                        child = self.analyze(selected, target, slot_pending)
                        for kind, witness in child.items():
                            if kind in ('RETURN', 'RETURN_PENDING'):
                                queue.append((current_image, pc + 8, kind == 'RETURN_PENDING'))
                            else:
                                finish(kind, current_image, pc, 'direct callee scalar flow',
                                       target=target, target_image=selected, callee_witness=witness)
                    continue
                opcode, rs, rt = word >> 26, word >> 21 & 31, word >> 16 & 31
                displacement = word & 65535
                if displacement & 32768:
                    displacement -= 65536
                target = pc + 4 + displacement * 4
                directions = (False, True)
                if opcode in (4, 5) and rs == rt:
                    directions = (opcode == 4,)
                elif rs == 0 and opcode in (1, 6, 7):
                    directions = (rt == 1 if opcode == 1 else opcode == 6,)
                for taken in directions:
                    queue.append((current_image, target if taken else pc + 8, slot_pending))
            if not outcomes:
                finish('NO_OBSERVER_LOOP', image, entry, 'closed known control graph without read/return')
            self.cache[key] = outcomes
            return outcomes
        finally:
            self.active.remove(key)
