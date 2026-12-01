"""Independently reconstruct shared operand families from a common original skeleton"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sqlite3


MASKS = {'local_branch': 65535, 'local_jump': 0x3ffffff, 'direct_call': 0x3ffffff,
         'tail_call': 0x3ffffff, 'address_hi16': 65535, 'address_lo16': 65535,
         'gp_address': 65535, 'scalar_immediate': 65535, 'shift_amount': 0x7c0,
         'memory_field_offset': 65535}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def target_index(words, addresses, index):
    word, address = words[index], addresses[index]
    if word >> 26 in (1, 4, 5, 6, 7):
        low = word & 65535
        destination = address + 4 + (low - 65536 if low & 32768 else low) * 4
    else:
        destination = ((address + 4) & 0xf0000000) | ((word & 0x3ffffff) << 2)
    return addresses.index(destination) if destination in addresses else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--input', type=Path, required=True)
    args = parser.parse_args()
    root = args.project.resolve()
    directory = args.input if args.input.is_absolute() else root / args.input
    config = json.loads((root / 'xport-project.json').read_text(encoding='utf-8-sig'))
    parents = config['analysis'].get('resident_parents', {})
    report_path = directory / 'report.json'
    report = json.loads(report_path.read_text(encoding='utf-8-sig'))
    for artifact in report['artifacts'].values():
        if sha((directory / artifact['path']).read_bytes()) != artifact['sha256']:
            raise ValueError('Template artifact changed')
    families, shared = {}, {}
    for tier in report['tiers']:
        family = json.loads((directory / report['artifacts'][tier]['path']).read_text(encoding='utf-8-sig'))
        families[tier] = {unit: row['id'] for row in family['families'] for unit in row['exact_body_units']}
        shared[tier] = {row['id'] for row in family['families'] if row['shared_template']}
    database = root / config['paths']['analysis_database']
    if sha(database.read_bytes()) != report['inputs']['database_sha256']:
        raise ValueError('Analysis database changed')
    db = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    function_ids = set(db.execute('SELECT image,address FROM functions'))
    originals = {}
    for image, source, original_sha, base, offset, gp in db.execute('SELECT id,source,sha256,base,file_offset,gp FROM images'):
        path = Path(source)
        raw = (path if path.is_absolute() else root / path).read_bytes()
        if sha(raw) != original_sha:
            raise ValueError('Original changed')
        originals[image] = (raw, base, offset, gp)
    chunks = defaultdict(list)
    for image, function, a, z in db.execute('SELECT image,function,start,end FROM chunks ORDER BY image,function,start'):
        chunks[(image, function)].append((a, z))
    prototypes, seen = {}, set()
    stats = {tier: Counter() for tier in families}
    seen_families = {tier: set() for tier in families}
    original_cursor = iter(db.execute('SELECT image,function,address,word FROM instructions ORDER BY image,function,address'))
    next_original = next(original_cursor, None)
    total_words = 0
    with (directory / report['artifacts']['variants']['path']).open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            identity = (row['image'], row['address'])
            if identity in seen or identity not in function_ids:
                raise ValueError('Duplicate or foreign variant')
            seen.add(identity)
            words, addresses = [], []
            while next_original is not None and next_original[:2] == identity:
                addresses.append(next_original[2])
                words.append(int(next_original[3], 16))
                next_original = next(original_cursor, None)
            if len(words) != row['instruction_words'] or sha(b''.join(w.to_bytes(4, 'little') for w in words)) != row['original_words_sha256']:
                raise ValueError('Variant word inventory changed')
            raw, base, offset, gp = originals[identity[0]]
            covered = set()
            for address, word in zip(addresses, words):
                if raw[address - base + offset:address - base + offset + 4] != word.to_bytes(4, 'little'):
                    raise ValueError('Variant word differs from original')
                covered.update(range(address, address + 4))
            embedded = []
            for a, z in chunks[identity]:
                embedded.extend((address - identity[1], raw[address - base + offset]) for address in range(a, z) if address not in covered)
            metadata = (gp, [(a - identity[1], z - identity[1]) for a, z in chunks[identity]], embedded)
            for tier, variant in row['tiers'].items():
                family = families[tier][row['exact_body_unit']]
                if family not in shared[tier]:
                    continue
                params = variant['parameters']
                descriptors = [(param['index'], param['role']) for param in params]
                skeleton = list(words)
                flow = {}
                for param in params:
                    index, role, bits = param['index'], param['role'], param['value_bits']
                    mask = MASKS[role]
                    if bits & ~mask:
                        raise ValueError('Parameter bits escape their operand field')
                    skeleton[index] &= ~mask
                    if role in ('local_branch', 'local_jump'):
                        flow[index] = target_index(words, addresses, index)
                        if flow[index] is None:
                            raise ValueError('Shared template has an external local target')
                    if role in ('direct_call', 'tail_call'):
                        destination = ((addresses[index] + 4) & 0xf0000000) | ((words[index] & 0x3ffffff) << 2)
                        binding = param['binding']
                        if (binding['address'] != destination or (binding['image'], destination) not in function_ids
                                or binding['image'] not in (identity[0], parents.get(identity[0]))):
                            raise ValueError('Shared template call binding invalid')
                        flow[index] = 'self' if destination == identity[1] else 'external'
                key = (tier, family)
                if key not in prototypes:
                    prototypes[key] = (skeleton, descriptors, flow, metadata)
                template, schema, expected_flow, expected_metadata = prototypes[key]
                if schema != descriptors or flow != expected_flow or metadata != expected_metadata:
                    raise ValueError('Shared family has inconsistent operand schema, flow or embedded data')
                reconstructed = list(template)
                for param in params:
                    reconstructed[param['index']] |= param['value_bits']
                if reconstructed != words:
                    raise ValueError('Common family skeleton does not reconstruct a variant')
                stats[tier]['occurrences_reconstructed_from_common_skeleton'] += 1
                stats[tier]['instruction_words_reconstructed_from_common_skeleton'] += len(words)
                seen_families[tier].add(family)
            total_words += len(words)
    if seen != function_ids or next_original is not None:
        raise ValueError('Verification does not cover all functions')
    for tier in families:
        if seen_families[tier] != shared[tier]:
            raise ValueError('Missing shared family verification')
        stats[tier]['shared_families_verified'] = len(seen_families[tier])
    output = {'status': 'pass', 'functions_original_bytes_verified': len(seen), 'instruction_words_original_bytes_verified': total_words,
              'shared_family_proofs': {tier: dict(counts) for tier, counts in stats.items()},
              'report_sha256': sha(report_path.read_bytes()), 'scope': 'Lossless instruction-template specialization, not native C semantic acceptance'}
    (directory / 'verification.json').write_text(json.dumps(output, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(output))


if __name__ == '__main__':
    main()
