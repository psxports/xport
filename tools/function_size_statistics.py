"""Measure overlay instruction sizes and bounded static control-flow indicators"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import statistics


def describe(rows):
    values = sorted(row['instructions'] for row in rows)
    if not values:
        return {'functions': 0}
    def percentile(fraction):
        return values[max(0, math.ceil(len(values) * fraction) - 1)]
    def portion(predicate):
        count = sum(predicate(row) for row in rows)
        return {'count': count, 'percent': round(count * 100 / len(rows), 2)}
    bins = {}
    for a, z in ((1, 16), (17, 32), (33, 64), (65, 128), (129, 256), (257, 512), (513, 10000000)):
        bins[str(a) + '-' + (str(z) if z < 10000000 else 'max')] = portion(lambda row: a <= row['instructions'] <= z)
    return {'functions': len(rows), 'instruction_words': sum(values), 'mean_instructions': round(statistics.mean(values), 2),
            'median_instructions': statistics.median(values), 'p75': percentile(.75), 'p90': percentile(.90), 'p95': percentile(.95),
            'maximum_instructions': max(values), 'bins': bins,
            'no_conditional_branch': portion(lambda row: row['conditional_branches'] == 0),
            'at_most_four_conditional_branches': portion(lambda row: row['conditional_branches'] <= 4),
            'has_local_backward_transfer': portion(lambda row: row['backward_transfers'] > 0),
            'has_indirect_transfer': portion(lambda row: row['indirect_transfers'] > 0),
            'small_bounded_control_candidate': portion(lambda row: row['instructions'] <= 64 and row['conditional_branches'] <= 4 and not row['backward_transfers'] and not row['indirect_transfers'])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--output', type=Path, default=Path('status/function-size-statistics.json'))
    args = parser.parse_args()
    root = args.project.resolve()
    config = json.loads((root / 'xport-project.json').read_text(encoding='utf-8-sig'))
    images = {row['image'] for row in config['analysis']['overlay_binary_aliases']}
    database = root / config['paths']['analysis_database']
    db = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    rows, chunks = {}, defaultdict(list)
    for image, address, name in db.execute('SELECT image,address,name FROM functions ORDER BY image,address'):
        if image in images:
            rows[(image, address)] = {'image': image, 'address': address, 'name': name, 'instructions': 0,
                                      'conditional_branches': 0, 'direct_calls': 0, 'indirect_transfers': 0, 'backward_transfers': 0}
    for image, function, a, z in db.execute('SELECT image,function,start,end FROM chunks'):
        if image in images:
            chunks[(image, function)].append((a, z))
    for image, function, address, word in db.execute('SELECT image,function,address,word FROM instructions'):
        identity = (image, function)
        if identity not in rows:
            continue
        row = rows[identity]
        row['instructions'] += 1
        word = int(word, 16)
        op, rs, rt, fn = word >> 26, word >> 21 & 31, word >> 16 & 31, word & 63
        destination = None
        if op in (1, 4, 5, 6, 7):
            constant = op in (4, 5) and rs == rt or op in (1, 6, 7) and rs == 0
            row['conditional_branches'] += not constant
            low = word & 65535
            destination = address + 4 + (low - 65536 if low & 32768 else low) * 4
        elif op == 2:
            destination = ((address + 4) & 0xf0000000) | ((word & 0x3ffffff) << 2)
        elif op == 3:
            row['direct_calls'] += 1
        elif op == 0 and (fn == 9 or fn == 8 and rs != 31):
            row['indirect_transfers'] += 1
        if destination is not None and destination <= address and any(a <= destination < z for a, z in chunks[identity]):
            row['backward_transfers'] += 1
    representatives = {}
    for image, address, template in db.execute('SELECT image,address,template_id FROM function_template_members ORDER BY image,address'):
        if (image, address) in rows:
            rows[(image, address)]['template'] = template
            representatives.setdefault(template, rows[(image, address)])
    per_image = {}
    for image in sorted(images):
        members = [row for (owner, address), row in rows.items() if owner == image]
        per_image[image] = {'functions': len(members), 'instruction_words': sum(row['instructions'] for row in members)}
    values = list(rows.values())
    report = {'schema': 'xport-overlay-function-statistics-v1', 'original_occurrences': describe(values),
              'one_overlay_representative_per_active_template': describe(list(representatives.values())),
              'images': per_image, 'largest_functions': sorted(values, key=lambda row: -row['instructions'])[:20],
              'method': 'Indexed physical MIPS words including nop and delay slots; branch counts exclude syntactically constant conditions; local backward transfers are potential loops; indirect transfers exclude jr ra returns',
              'limitations': 'Size/control indicators do not prove simple C, loop behavior, nesting depth or callee complexity; discovered boundaries and missing functions remain outside semantic acceptance',
              'database_sha256': hashlib.sha256(database.read_bytes()).hexdigest(), 'functions': values}
    output = args.output if args.output.is_absolute() else root / args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('original_occurrences', 'one_overlay_representative_per_active_template')}))


if __name__ == '__main__':
    main()
