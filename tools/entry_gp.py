"""Validate a bounded executable entry GP initializer"""
import hashlib
from pathlib import Path


def validate(root, profile, evidence):
    load = profile['loads'][0]
    path = Path(root) / load['path']
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != evidence.get('original_sha256'):
        raise ValueError('Entry GP original hash mismatch')
    payload = raw[load.get('offset', 0):]
    base, entry = load['base'], profile['entry']
    site = evidence.get('site')
    if not isinstance(site, int) or entry % 4 or site % 4 or not base <= entry <= site < base + len(payload) - 7:
        raise ValueError('Entry GP initializer bounds invalid')
    if site - entry > 4096:
        raise ValueError('Entry GP initializer is not in the bounded entry prefix')
    words = [int.from_bytes(payload[o:o + 4], 'little') for o in range(entry - base, site - base + 8, 4)]
    for index, word in enumerate(words[:-2]):
        op, rs, rt, rd = word >> 26, (word >> 21) & 31, (word >> 16) & 31, (word >> 11) & 31
        # Reject escaping transfers and unsupported instructions before assignment
        if op == 0:
            if (word & 63) not in (0, 2, 3, 4, 6, 7, 32, 33, 34, 35, 36, 37, 38, 39, 42, 43) or 28 in (rs, rt, rd):
                raise ValueError('Entry GP prefix contains unsupported SPECIAL instruction')
        elif op in (4, 5, 6, 7):
            displacement = word & 0xffff
            displacement = displacement if displacement < 0x8000 else displacement - 0x10000
            target = entry + index * 4 + 4 + displacement * 4
            if rs == 28 or rt == 28 or not entry <= target <= site or index + 1 >= len(words) - 2 or words[index + 1] >> 26 in (1, 2, 3, 4, 5, 6, 7):
                raise ValueError('Entry GP branch escapes prefix or uses an unsupported delay slot')
        elif op not in (8, 9, 10, 11, 12, 13, 14, 15, 32, 33, 35, 36, 37, 40, 41, 43):
            raise ValueError('Entry GP prefix contains control flow or unsupported instruction')
        elif rt == 28 or rs == 28:
            raise ValueError('Entry GP prefix reads or writes GP before initializer')
    first, second = words[-2:]
    if first >> 16 != 0x3c1c or second >> 16 != 0x279c:
        raise ValueError('Entry GP initializer words mismatch')
    low = second & 0xffff
    value = (((first & 0xffff) << 16) + (low if low < 0x8000 else low - 0x10000)) & 0xffffffff
    if value != profile['gp'] or not value:
        raise ValueError('Entry GP value mismatch')
    prefix = payload[entry - base:site - base + 8]
    if hashlib.sha256(prefix).hexdigest() != evidence.get('entry_prefix_sha256'):
        raise ValueError('Entry GP prefix hash mismatch')
    from startup import runtime_gp_initializers
    candidates = runtime_gp_initializers(payload, base)
    if candidates != evidence.get('runtime_initializers'):
        raise ValueError('Entry GP initializer inventory mismatch')
    return {'gp': value, 'initializer': {'site': site, 'value': value},
            'entry_prefix_sha256': evidence['entry_prefix_sha256'],
            'other_initializers': [row for row in candidates if row['site'] != site],
            'scope': 'Executable entry default; local GP writes remain authoritative'}
