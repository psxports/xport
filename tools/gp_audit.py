"""Audit translated C addresses against gp-relative MIPS memory operands"""
import argparse
import difflib
import json
from pathlib import Path
import re
import sqlite3

from xport_project import artifact_path, load_project


GP_MEMORY = re.compile(r'\b(?:lb|lbu|lh|lhu|lw|lwl|lwr|sb|sh|sw|swl|swr)\s+\$[A-Za-z0-9]+,\s*(-?0x[0-9A-Fa-f]+|-?\d+)\(\$gp\)')
MEMORY_LITERAL = re.compile(r'\b(?:byte_|word_|dword_)\(\s*(0x[0-9A-Fa-f]+)u?')
RAW_INSTRUCTIONS = re.compile(r'^\s*[0-9A-Fa-f]{8}\s+((?:[0-9A-Fa-f]{2}\s+)+)')
GP_MEMORY_OPCODES = {32, 33, 34, 35, 36, 37, 38, 40, 41, 42, 43, 46,
                     48, 49, 50, 51, 56, 57, 58, 59}


def listing_gp_offsets(listing):
    offsets = set()
    for line in listing.splitlines():
        raw = RAW_INSTRUCTIONS.match(line)
        if raw:
            data = bytes.fromhex(raw.group(1))
            if len(data) % 4:
                raise ValueError('Listing instruction bytes are not complete MIPS words')
            for index in range(0, len(data), 4):
                word = int.from_bytes(data[index:index + 4], 'little')
                if word >> 26 in GP_MEMORY_OPCODES and (word >> 21) & 31 == 28:
                    offsets.add(signed_offset(hex(word & 0xffff)))
        else:
            offsets.update(signed_offset(match.group(1)) for match in GP_MEMORY.finditer(line))
    return sorted(offsets)



def signed_offset(text):
    value = int(text, 0)
    if value >= 0x8000:
        value -= 0x10000
    if not -0x8000 <= value <= 0x7fff:
        raise ValueError('GP displacement is outside signed 16-bit range')
    return value


def literal_count(source, address):
    return len(re.findall(rf'0x0*{address:X}u?\b', source, re.IGNORECASE))


def constant_gp_expressions(source, gp):
    """Recognize only an isolated immutable local GP used by scalar accessors"""
    from source_index import mask_c
    if re.search(r'^\s*#', source, re.MULTILINE):
        return []
    source = mask_c(source)
    declaration = list(re.finditer(r'\bconst\s+uint32\s+gp\s*=\s*(0x[0-9a-fA-F]+)[uU]?\s*;', source))
    if len(declaration) != 1:
        return []
    declaration = declaration[0]
    if int(declaration.group(1), 16) != gp:
        return []
    prefix = source[:declaration.start()]
    if prefix.count('{') != 1 or '}' in prefix:
        return []
    pattern = re.compile(r'\b(r_[us](?:8|16|32|64)|w_u(?:8|16|32|64)|psx_addr)\s*\(\s*'
                         r'(?P<expression>gp\s*(?P<sign>[+-])\s*(?P<offset>0x[0-9a-fA-F]+|[0-9]+)[uU]?)\s*(?=[,)])')
    expressions = list(pattern.finditer(source))
    permitted = [(declaration.start(), declaration.end())]
    permitted += [match.span('expression') for match in expressions]
    if any(not any(start <= match.start() < end for start, end in permitted)
           for match in re.finditer(r'\bgp\b', source)):
        return []
    result = []
    for match in expressions:
        # larger unsuffixed integer types and octal expressions remain unresolved
        spelling = match.group('offset')
        if spelling.startswith('0') and not spelling.lower().startswith('0x') and len(spelling) > 1:
            continue
        offset = int(spelling, 16 if spelling.lower().startswith('0x') else 10)
        if offset > 0xffffffff:
            continue
        value = gp + offset if match.group('sign') == '+' else gp - offset
        result.append({'expression': match.group('expression'), 'accessor': match.group(1),
                       'start_offset': match.start('expression'), 'end_offset': match.end('expression'),
                       'expected_address': value & 0xffffffff})
    return result


def literal_gp_expressions(source, gp):
    from source_index import mask_c
    if re.search(r'^\s*#', source, re.MULTILINE):
        return []
    pattern = re.compile(r'\b(r_[us](?:8|16|32|64)|w_u(?:8|16|32|64)|psx_addr)\s*\(\s*'
                         r'(?P<expression>(?P<base>0x[0-9a-fA-F]+)[uU]?\s*(?P<sign>[+-])\s*'
                         r'(?P<offset>0x[0-9a-fA-F]+|[0-9]+)[uU]?)\s*(?=[,)])')
    result = []
    for match in pattern.finditer(mask_c(source)):
        spelling = match.group('offset')
        if int(match.group('base'), 16) != gp:
            continue
        if spelling.startswith('0') and not spelling.lower().startswith('0x') and len(spelling) > 1:
            continue
        offset = int(spelling, 16 if spelling.lower().startswith('0x') else 10)
        if offset > 0xffffffff:
            continue
        value = gp + offset if match.group('sign') == '+' else gp - offset
        result.append({'expression': match.group('expression'), 'accessor': match.group(1),
                       'start_offset': match.start('expression'), 'end_offset': match.end('expression'),
                       'expected_address': value & 0xffffffff})
    return result


def sole_wrapper_name(source):
    from source_index import mask_c, matching
    if re.search(r'^\s*#', source, re.MULTILINE):
        return None
    masked = mask_c(source)
    body = masked[masked.find('{') + 1:masked.rfind('}')].strip()
    marker = re.match(r'FUNCTION_MARKER\s*\(', body)
    if not marker:
        return None
    closing = matching(body, body.find('('), '(', ')')
    rest = body[closing + 1:].lstrip()
    if not rest.startswith(';'):
        return None
    rest = rest[1:].strip()
    call = re.match(r'(?:return\s+)?(\w+)\s*\(', rest)
    if not call:
        return None
    closing = matching(rest, rest.find('('), '(', ')')
    return call.group(1) if rest[closing + 1:].strip() == ';' else None


def static_helper_index(source, path, include_public=False):
    from source_index import functions, mask_c
    indexed = {}
    macros = set(re.findall(r'^\s*#\s*define\s+(\w+)', source, re.MULTILINE))
    for item in functions(source, path):
        indexed.setdefault(item['name'], []).append(item)
    result = {}
    for name, matches in indexed.items():
        if len(matches) != 1 or name in macros or name.startswith('sub_'):
            continue
        item = matches[0]
        text = source[item['start']:item['end']]
        masked = mask_c(text)
        is_static = bool(re.search(r'\bstatic\b', masked.split('{', 1)[0]))
        if not is_static and not include_public:
            continue
        if re.search(r'\bFUNCTION_MARKER\s*\(', masked) or re.search(r'^\s*#', text, re.MULTILINE):
            continue
        result[name] = dict(item, text=text, helper_kind='static' if is_static else 'sole_wrapper')
    return result


def reachable_static_helpers(source, helpers):
    """Follow bounded direct same-file helper calls without crossing original bodies"""
    from source_index import mask_c, matching
    result = []
    seen = set()
    wrapper = sole_wrapper_name(source)
    pending = [(source, [])]
    while pending:
        text, chain = pending.pop()
        if len(chain) >= 8 or len(seen) >= 64 or re.search(r'^\s*#', text, re.MULTILINE):
            continue
        masked = mask_c(text)
        opening = masked.find('{')
        if opening < 0:
            continue
        body = masked[opening + 1:]
        unevaluated = []
        for match in re.finditer(r'\b(?:sizeof|_Alignof|decltype|typeof|noexcept)\s*\(', body):
            start = body.find('(', match.start())
            end = matching(body, start, '(', ')')
            if end is not None:
                unevaluated.append((start, end))
        for name, helper in helpers.items():
            if name in seen:
                continue
            if helper['helper_kind'] == 'sole_wrapper' and (chain or name != wrapper):
                continue
            uses = list(re.finditer(r'\b'+re.escape(name)+r'\b', body))
            if not uses:
                continue
            valid = True
            for use in uses:
                tail = body[use.end():]
                prefix = body[:use.start()].rstrip()
                previous = re.search(r'\b(\w+)$', prefix)
                if (not tail.lstrip().startswith('(') or prefix.endswith(('.', '->'))
                        or (previous and previous.group(1) not in ('return', 'else'))
                        or any(start < use.start() < end for start, end in unevaluated)):
                    valid = False
                    break
            if not valid:
                continue
            seen.add(name)
            path = chain + [name]
            result.append(dict(helper, call_path=path))
            pending.append((helper['text'], path))
    return result


def selected_rows(rows, images=None, addresses=None):
    images, addresses = set(images or []), set(addresses or [])
    selected = [row for row in rows if (not images or row[0] in images)
                and (not addresses or row[1] in addresses)]
    if images - {row[0] for row in selected} or addresses - {row[1] for row in selected}:
        raise ValueError('Requested GP audit selection contains unavailable bindings')
    return selected


def complete_binding_rows(root, config, images=None, addresses=None, *, retired_translations=None):
    from contextlib import closing
    from project_context import (connect, decompilation_exclusions, reference,
                                 source_body, translation_state)
    database = root/config['paths']['analysis_database']
    rows = []
    cache = {}
    saved = connect(root, config)
    if saved is None:
        raise ValueError('Complete translation database is unavailable')
    with closing(saved), closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as originals:
        originals.row_factory = sqlite3.Row
        retired = {}
        exclusions = config.get('analysis', {}).get('decompilation_exclusions')
        if exclusions:
            validated = decompilation_exclusions(root, config, originals)
            document = json.loads(reference(root, exclusions).read_text(encoding='utf-8'))
            retired = {(entry['image'], entry['address']): entry
                       for entry in document.get('native_replacements', [])
                       if entry.get('native_retirement') is not None
                       and (entry['image'], entry['address']) in validated}
        bindings = saved.execute('SELECT * FROM translations ORDER BY image,address').fetchall()
        for binding in selected_rows(bindings, images, addresses):
            replacement = retired.get((binding['image'], binding['address']))
            if replacement is not None:
                historical = {'original_sha256': 'sha256', 'source': 'source',
                              'symbol': 'symbol', 'body_sha256': 'source_body_sha256'}
                if any(binding[key] != replacement[field] for key, field in historical.items()):
                    raise ValueError(f"Stale retired translation binding: {binding['image']}:{binding['address']:08X}")
                if retired_translations is not None:
                    retired_translations.append(dict(binding))
                continue
            original = originals.execute('SELECT * FROM functions WHERE image=? AND address=?',
                                         (binding['image'], binding['address'])).fetchone()
            if original is None or not translation_state(root, original, binding, cache, config=config)['decompiled']:
                raise ValueError(f"Stale complete translation binding: {binding['image']}:{binding['address']:08X}")
            body = source_body(root, binding['source'], binding['symbol'], cache,
                               image=binding['image'], address=binding['address'])
            rows.append((binding['image'], binding['address'], binding['source'], body['start'], body['end']))
    return rows


def audit(root, config, suspect_bases, complete_bindings=False, images=None, addresses=None):
    database = root/config['paths']['analysis_database']
    retired_translations = []
    if complete_bindings:
        rows = complete_binding_rows(root, config, images, addresses,
                                     retired_translations=retired_translations)
    else:
        with sqlite3.connect(database.as_uri()+'?mode=ro', uri=True) as db:
            rows = db.execute("""SELECT image,address,source_path,start_offset,end_offset
                             FROM implementations WHERE mapping_status='mapped' ORDER BY image,address""").fetchall()
        rows = selected_rows(rows, images, addresses)
    from ida_index import index_profile
    with sqlite3.connect(database.as_uri()+'?mode=ro', uri=True) as db:
        columns = {row[1] for row in db.execute('PRAGMA table_info(functions)')}
        indexed_listings = ({(image, address): listing for image, address, listing in
                             db.execute('SELECT image,address,listing FROM functions')}
                            if 'listing' in columns else {})
    profile_cache = {}
    from function_entry_bindings import reviewed_entries
    entry_bindings = reviewed_entries(root, config)
    source_cache = {}
    helper_cache = {}
    functions = []
    candidate_bases = {}
    inferred_bases = {}
    totals = {'mapped': len(rows), 'with_gp_memory': 0, 'operands': 0, 'wrong_literals': 0,
              'unresolved_operands': 0, 'ambiguous_literals': 0, 'constant_expression_operands': 0,
              'static_helper_operands': 0, 'wrapper_helper_operands': 0}
    for image, address, source_path, start, end in rows:
        indexed = indexed_listings.get((image, address))
        listing_path = ((root / indexed).resolve() if indexed else
                        root/config['paths'].get('ida_exports', 'orig/images')/image/'functions'/f'{address:08X}.lst')
        if not listing_path.resolve().is_relative_to(root.resolve()):
            raise ValueError('Indexed GP listing escapes the project')
        if not listing_path.is_file():
            continue
        listing = listing_path.read_text(encoding='utf-8', errors='replace')
        entry = entry_bindings.get((image, address))
        if entry and entry.get('kind') == 'code_prefix':
            prefix = bytes.fromhex(entry['prefix_code'])
            listing = f'{entry["native_entry"]:08X}  {prefix.hex(" ")} verified_prefix\n' + listing
        if entry and entry.get('kind') == 'code_suffix':
            suffix_address = address + entry['original_size']
            suffix = bytes.fromhex(entry['suffix_code'])
            listing += f'\n{suffix_address:08X}  {suffix.hex(" ")} verified_continuation\n'
        offsets = listing_gp_offsets(listing)
        if not offsets:
            continue
        totals['with_gp_memory'] += 1
        totals['operands'] += len(offsets)
        if image not in profile_cache:
            profile_cache[image] = json.loads(index_profile(root, config, image).read_text(encoding='utf-8'))
        gp = profile_cache[image].get('gp')
        if type(gp) is not int or not 0 < gp <= 0xffffffff:
            raise ValueError('Missing reviewed runtime GP for '+image)
        if source_path not in source_cache:
            path = root/source_path
            source_cache[source_path] = (path.read_text(encoding='utf-8-sig') if complete_bindings
                                         else path.read_bytes().decode('utf-8-sig'))
        from source_index import mask_c
        raw_source = source_cache[source_path][start:end]
        source = mask_c(raw_source)
        constant_expressions = constant_gp_expressions(raw_source, gp) + literal_gp_expressions(raw_source, gp)
        if source_path not in helper_cache:
            helper_cache[source_path] = static_helper_index(source_cache[source_path], source_path, include_public=True)
        helpers = reachable_static_helpers(raw_source, helper_cache[source_path])
        expected_addresses = {(gp+offset) & 0xffffffff for offset in offsets}
        memory_literals = [int(match.group(1), 16) for match in MEMORY_LITERAL.finditer(source)]
        listing_absolutes = {int(value, 16) for value in re.findall(r'\b0x(8[0-9A-Fa-f]{7})\b', listing)}
        for offset in offsets:
            for literal in memory_literals:
                base = (literal-offset) & 0xffffffff
                if 0x80000000 <= base < 0x80200000:
                    candidate_bases[base] = candidate_bases.get(base, 0)+1
        operands = []
        for offset in offsets:
            expected = (gp+offset) & 0xffffffff
            expected_count = literal_count(source, expected)
            expressions = [item for item in constant_expressions if item['expected_address'] == expected]
            helper_occurrences = []
            for helper in helpers:
                count = literal_count(mask_c(helper['text']), expected)
                helper_expressions = [item for item in constant_gp_expressions(helper['text'], gp) + literal_gp_expressions(helper['text'], gp)
                                      if item['expected_address'] == expected]
                if count or helper_expressions:
                    helper_occurrences.append({'symbol': helper['name'], 'body_sha256': helper['sha256'],
                                               'helper_kind': helper['helper_kind'],
                                               'call_path': helper['call_path'], 'expected_occurrences': count,
                                               'constant_expressions': helper_expressions})
            wrong = []
            for base in suspect_bases:
                candidate = (base+offset) & 0xffffffff
                direct_count = literal_count(source, candidate)
                helper_counts = [{'symbol': helper['name'], 'body_sha256': helper['sha256'],
                                  'occurrences': literal_count(mask_c(helper['text']), candidate)}
                                 for helper in helpers]
                helper_counts = [item for item in helper_counts if item['occurrences']]
                count = direct_count + sum(item['occurrences'] for item in helper_counts)
                if count and candidate not in expected_addresses:
                    direct = bool(re.search(rf'(?:0x|_){candidate:08X}\b', listing, re.IGNORECASE))
                    wrong.append({'base': base, 'address': candidate, 'occurrences': count,
                                  'direct_occurrences': direct_count, 'helpers': helper_counts,
                                  'also_direct_absolute_in_listing': direct})
                    if direct:
                        totals['ambiguous_literals'] += count
                    else:
                        totals['wrong_literals'] += count
            if not expected_count and expressions:
                totals['constant_expression_operands'] += 1
            static_matches = [item for item in helper_occurrences if item['helper_kind'] == 'static']
            wrapper_matches = [item for item in helper_occurrences if item['helper_kind'] == 'sole_wrapper']
            if not expected_count and not expressions and static_matches:
                totals['static_helper_operands'] += 1
            if not expected_count and not expressions and not static_matches and wrapper_matches:
                totals['wrapper_helper_operands'] += 1
            if not expected_count and not expressions and not helper_occurrences and not wrong:
                totals['unresolved_operands'] += 1
            operands.append({'offset': offset, 'expected_address': expected,
                             'expected_occurrences': expected_count,
                             'constant_expressions': expressions, 'static_helpers': static_matches,
                             'wrapper_helpers': wrapper_matches, 'wrong': wrong})
        unresolved = [row['offset'] for row in operands if not row['expected_occurrences']
                      and not row['constant_expressions'] and not row['static_helpers']
                      and not row['wrapper_helpers'] and not row['wrong']]
        inferred = {}
        for offset in unresolved:
            for literal in set(memory_literals)-expected_addresses-listing_absolutes:
                base = (literal-offset) & 0xffffffff
                if 0x80000000 <= base < 0x80200000:
                    inferred.setdefault(base, set()).add(offset)
        inferred = sorted(inferred.items(), key=lambda item: (-len(item[1]), item[0]))
        inferred_rows = [{'base': base, 'matched_offsets': len(found)} for base, found in inferred[:8]]
        if inferred and len(inferred[0][1]) >= 2 and (len(inferred) == 1 or len(inferred[0][1]) > len(inferred[1][1])):
            base = inferred[0][0]
            entry = inferred_bases.setdefault(base, {'functions': 0, 'matched_offsets': 0})
            entry['functions'] += 1;entry['matched_offsets'] += len(inferred[0][1])
        functions.append({'image': image, 'address': address, 'source': source_path,
                          'start_offset': start, 'end_offset': end,
                          'gp': gp, 'operands': operands, 'inferred_base_candidates': inferred_rows})
    ranked = sorted(candidate_bases.items(), key=lambda item: (-item[1], item[0]))[:32]
    inferred_ranked = sorted(inferred_bases.items(), key=lambda item: (-item[1]['matched_offsets'], item[0]))
    return {'schema': 1, 'source_scope': 'complete_bindings' if complete_bindings else 'derived_implementations',
            'selection': {'images': sorted(set(images or [])), 'addresses': sorted(set(addresses or []))},
            'retired_translations': retired_translations,
            'suspect_bases': suspect_bases, 'totals': totals,
            'candidate_bases': [{'base': base, 'pair_count': count} for base, count in ranked],
            'inferred_bases': [{'base': base, **counts} for base, counts in inferred_ranked],
            'functions': functions}


def correction_patch(root, result):
    edits = {}
    for function in result['functions']:
        mapping = {}
        for operand in function['operands']:
            for wrong in operand['wrong']:
                if wrong['also_direct_absolute_in_listing']:
                    continue
                mapping.setdefault(wrong['address'], set()).add(operand['expected_address'])
        mapping = {wrong: values for wrong, values in mapping.items() if len(values) == 1}
        if mapping:
            edits.setdefault(function['source'], []).append((function['start_offset'], function['end_offset'],
                {wrong: next(iter(expected)) for wrong, expected in mapping.items()}))
    chunks = ['*** Begin Patch']
    for relative, functions in sorted(edits.items()):
        path = root/relative
        old = path.read_text(encoding='utf-8')
        new = old
        for start, end, mapping in sorted(functions, reverse=True):
            body = new[start:end]
            for wrong, expected in mapping.items():
                pattern = re.compile(rf'(\b(?:byte_|word_|dword_)\(\s*)0x{wrong:08X}(u?\b)', re.IGNORECASE)
                body = pattern.sub(rf'\g<1>0x{expected:08X}\g<2>', body)
            new = new[:start]+body+new[end:]
        if new == old:
            continue
        diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm=''))
        chunks.append('*** Update File: '+str(path))
        chunks.extend('@@' if line.startswith('@@ ') else line for line in diff[2:])
    chunks.append('*** End Patch')
    return '\n'.join(chunks)+'\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suspect-base', action='append', default=[], type=lambda value: int(value, 0))
    parser.add_argument('--report', type=Path)
    parser.add_argument('--emit-patch', action='store_true')
    parser.add_argument('--strict', action='store_true')
    parser.add_argument('--image', action='append', help='Audit only selected images; repeatable')
    parser.add_argument('--address', action='append', type=lambda value: int(value, 0),
                        help='Audit only selected addresses within the image selection; repeatable')
    parser.add_argument('--complete-bindings', action='store_true',
                        help='Read current audited project bindings without creating a native source index')
    args = parser.parse_args()
    root, config = load_project()
    result = audit(root, config, args.suspect_base, args.complete_bindings, args.image, args.address)
    if args.emit_patch:
        print(correction_patch(root, result), end='')
        return 0
    if args.report:
        artifact_path(args.report).write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({'totals': result['totals'], 'report': str(args.report) if args.report else None}))
    problems = result['totals']['wrong_literals']+result['totals']['unresolved_operands']
    return 1 if args.strict and problems else 0


if __name__ == '__main__':
    raise SystemExit(main())
