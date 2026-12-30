"""Select accepted supplemental IDA inputs without replacing canonical exports"""

import hashlib
import json
from pathlib import Path


def _read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _owned(root, value):
    if not isinstance(value, str) or not value:
        raise ValueError('Missing IDA index path')
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ValueError('IDA index path escapes project')
    return path


def zero_filled_reservations(root, project):
    reference = project.get('analysis', {}).get('decompilation_exclusions')
    if reference is None:
        return {}
    document = _read(_owned(root, reference))
    result = {}
    for row in document.get('removals', []):
        if row.get('accounting_kind') != 'zero_filled_overlay_reservation':
            continue
        if row.get('reason') != 'user_removal' or not row.get('authorization', '').strip() or not row.get('evidence'):
            raise ValueError('Reservation correction requires explicit authorization and evidence')
        for item in row['evidence']:
            if _digest(_owned(root, item['path'])) != item['sha256']:
                raise ValueError('Reservation correction evidence changed')
        key = row['image'], row['address']
        if key in result:
            raise ValueError('Duplicate zero-filled reservation')
        result[key] = row
    return result


def validate_zero_filled_reservation(function, review):
    instructions = function.get('raw_instructions', [])
    body = b''.join(bytes.fromhex(row['bytes']) for row in instructions)
    addresses = [address for start, end in function.get('chunks', []) for address in range(start, end, 4)]
    if (not body or any(body) or function.get('sha256') != review.get('sha256') or
            len(body) != function.get('size') or not addresses or
            addresses != [row['address'] for row in instructions] or
            any(len(bytes.fromhex(row['bytes'])) != 4 for row in instructions) or
            hashlib.sha256(body).hexdigest() != function['sha256']):
        raise ValueError('Reservation correction does not match a complete zero-filled original body')


def validate_nop_chunk_normalization(original, current, raw, load, review, image):
    """Validate unchanged body coverage around an entry's unreachable NOP gap"""
    if (review.get('schema') != 1 or review.get('kind') != 'unreachable_nop_chunk_gap' or
            review.get('image') != image or review.get('address') != original['address'] or
            review.get('function_sha256') != original['sha256'] or
            review.get('before_chunks') != original['chunks'] or
            review.get('after_chunks') != current['chunks'] or not review.get('reason')):
        raise ValueError('Unbound original chunk normalization review')
    if any(current.get(key) != original.get(key) for key in ('address', 'sha256', 'size', 'end')):
        raise ValueError('Chunk normalization changes original body identity')
    old_words = [(w['address'], w['bytes'], w['word']) for w in original['raw_instructions']]
    new_words = [(w['address'], w['bytes'], w['word']) for w in current['raw_instructions']]
    if old_words != new_words:
        raise ValueError('Chunk normalization changes original instruction coverage')
    entry, end = original['address'], original['end']

    def word(address):
        offset = address - load['base'] + load.get('offset', 0)
        if address % 4 or offset < load.get('offset', 0) or offset + 4 > len(raw):
            raise ValueError('Chunk normalization escapes original bytes')
        return int.from_bytes(raw[offset:offset + 4], 'little')

    high, low, jump, delay = [word(entry + n * 4) for n in range(4)]
    register = high >> 16 & 31
    if (high >> 26 != 15 or high >> 21 & 31 or not register or
            low >> 26 != 9 or low >> 21 & 31 != register or low >> 16 & 31 != register or
            jump != (register << 21 | 8) or delay != 0):
        raise ValueError('Chunk normalization lacks a resolved entry tail jump')
    immediate = low & 0xffff
    target = (((high & 0xffff) << 16) + (immediate - 0x10000 if immediate & 0x8000 else immediate)) & 0xffffffff
    prefix_end = entry + 16
    if (target % 4 or not prefix_end < target < end or
            original['chunks'] != [[entry, end]] or
            current['chunks'] != [[entry, prefix_end], [target, end]]):
        raise ValueError('Chunk normalization does not match the skipped gap')
    if any(word(address) != 0 for address in range(prefix_end, target, 4)):
        raise ValueError('Chunk normalization excludes non-NOP original bytes')
    addresses = list(range(entry, prefix_end, 4)) + list(range(target, end, 4))
    if addresses != [w[0] for w in old_words] or original['size'] != len(addresses) * 4:
        raise ValueError('Chunk normalization changes original recorded extent')


def validate_owner_extent_amendment(root, baseline, current, amendment, original_sha256, image):
    fields = ('sha256', 'chunks', 'size')
    if (amendment.get('address') != baseline['address'] or
            amendment.get('previous') != {key: baseline[key] for key in fields} or
            amendment.get('current') != {key: current[key] for key in fields}):
        raise ValueError('Owner extent amendment differs from exact original records')
    old_sites = {site for start, end in baseline['chunks'] for site in range(start, end, 4)}
    new_sites = {site for start, end in current['chunks'] for site in range(start, end, 4)}
    if (not old_sites < new_sites or current['size'] <= baseline['size'] or
            current['end'] != max(end for start, end in current['chunks'])):
        raise ValueError('Owner extent amendment must retain and extend the canonical prefix')
    for key in ('retained_input', 'review'):
        reference = amendment.get(key, {})
        path = _owned(root, reference.get('path'))
        if not path.is_relative_to(root / 'status') or _digest(path) != reference.get('sha256'):
            raise ValueError('Unbound owner extent review or full original listing')
    review = _read(_owned(root, amendment['review']['path']))
    owners = [row for row in review.get('functions', []) if row.get('image') == image and
              int(row.get('address', '0'), 16) == baseline['address']]
    if len(owners) != 1:
        raise ValueError('Missing unique owner original-body audit')
    owner = owners[0]
    if (owner.get('complete_mips_audit') is not True or owner.get('unresolved_semantics') != [] or
            owner.get('original_image_sha256') != original_sha256 or
            owner.get('original_function_sha256') != current['sha256'] or
            owner.get('instruction_count', 0) * 4 != current['size']):
        raise ValueError('Owner extent is not the complete reviewed original body')
    listing = _owned(root, amendment['retained_input']['path']).read_text(encoding='utf-8-sig')
    import re
    supplied = [(int(site, 16), data.lower()) for site, data in re.findall(
        r'^([0-9A-Fa-f]{8})\s+([0-9A-Fa-f]{8})\s', listing, re.M)]
    expected = [(word['address'], word['bytes'].lower()) for word in current['raw_instructions']]
    if supplied != expected:
        raise ValueError('Owner full MIPS listing differs from selected complete words')


def select_exports(root, project):
    """Return index inputs; original workflow consumers retain canonical inputs"""
    import startup

    root = Path(root).resolve()
    canonical = _owned(root, project['paths']['ida_exports'])
    exports = {path.name: path for path in sorted(canonical.iterdir())
               if path.is_dir() and (path / 'functions.json').is_file()}
    selected = set()
    for binding in project.get('analysis', {}).get('index_exports', []):
        image = binding.get('image')
        if image not in exports or image in selected:
            raise ValueError('IDA index selection requires a unique canonical image')
        selected.add(image)
        baseline_path = exports[image] / 'functions.json'
        if _digest(baseline_path) != binding.get('canonical_functions_sha256'):
            raise ValueError('Canonical IDA index baseline changed')
        receipt_path = _owned(root, binding.get('receipt'))
        if (not receipt_path.is_relative_to(root / 'status/ida/accepted') or
                _digest(receipt_path) != binding.get('receipt_sha256')):
            raise ValueError('Unbound IDA index acceptance receipt')
        receipt = _read(receipt_path)
        if (receipt.get('version') != 1 or
                receipt.get('role') != 'supplemental_original_analysis'):
            raise ValueError('IDA index selection requires an accepted supplemental snapshot')
        destination = _owned(root, receipt.get('destination'))
        if not destination.is_relative_to(root / 'status/ida/snapshots'):
            raise ValueError('IDA index selection is outside accepted snapshots')
        matches = [row for row in receipt.get('images', []) if row.get('image') == image]
        if len(matches) != 1:
            raise ValueError('Missing unique accepted IDA index image')
        accepted = matches[0]
        configs = startup._ida_config_directory(root, project, binding.get('config_root'))
        manifest = startup.verify_ida_image(root, destination, configs, image)
        for key in ('functions', 'config', 'config_sha256', 'files'):
            if manifest[key] != accepted.get(key):
                raise ValueError('Accepted IDA index artifact changed: ' + key)
        profile = _read(configs / (image + '.json'))
        folder = destination / image
        report = _read(folder / 'export-report.json')
        if profile.get('image') != image or report.get('gp') != profile.get('gp'):
            raise ValueError('IDA index image or GP differs from accepted profile')
        loads = profile.get('loads', [])
        if len(loads) != 1:
            raise ValueError('Supplemental IDA index requires one reviewed raw load')
        load = loads[0]
        original = _owned(root, load.get('path'))
        if _digest(original) != binding.get('original_sha256'):
            raise ValueError('Supplemental IDA index original input changed')
        raw = original.read_bytes()
        functions = _read(folder / 'functions.json')
        by_address = {row['address']: row for row in functions}
        if len(by_address) != len(functions):
            raise ValueError('Duplicate supplemental IDA index function')
        baseline = _read(baseline_path)
        if len({row['address'] for row in baseline}) != len(baseline):
            raise ValueError('Duplicate canonical IDA index function')
        normalizations = {}
        for item in binding.get('canonical_chunk_normalizations', []):
            path = _owned(root, item.get('review'))
            if (not path.is_relative_to(root / 'status') or
                    _digest(path) != item.get('review_sha256')):
                raise ValueError('Unbound canonical chunk normalization')
            review = _read(path)
            address = review.get('address')
            if type(address) is not int or address in normalizations:
                raise ValueError('Duplicate or invalid canonical chunk normalization')
            normalizations[address] = review
        amendments = {}
        if binding.get('reviewed_owner_extents') is True:
            provenance_path = folder / 'input-provenance.json'
            if 'input-provenance.json' not in {item['path'] for item in accepted['files']}:
                raise ValueError('Owner amendments are outside accepted artifact manifest')
            for amendment in _read(provenance_path).get('owner_extent_amendments', []):
                address = amendment.get('address')
                if type(address) is not int or address in amendments or address in normalizations:
                    raise ValueError('Invalid duplicate or conflicting owner extent amendment')
                amendments[address] = amendment
            if not amendments:
                raise ValueError('Missing opt-in reviewed owner extent amendments')
        used_amendments = set()
        used_normalizations = set()
        data_corrections = {}
        for item in binding.get('canonical_data_corrections', []):
            path = _owned(root, item.get('review'))
            if not path.is_relative_to(root / 'status') or _digest(path) != item.get('review_sha256'):
                raise ValueError('Unbound canonical SDK data correction')
            proof = _read(path)
            address = proof.get('address')
            if type(address) is not int or address in data_corrections or address in amendments or address in normalizations:
                raise ValueError('Invalid duplicate or conflicting canonical SDK data correction')
            data_corrections[address] = proof
        used_data_corrections = set()
        for row in baseline:
            current = by_address.get(row['address'])
            if current is None:
                proof = data_corrections.get(row['address'])
                if proof is None:
                    raise ValueError('Supplemental IDA index drops a canonical body')
                from sdk_data_corrections import validate
                validate(root, project, proof, image, binding['original_sha256'], row, raw, load, profile, functions)
                used_data_corrections.add(row['address'])
                continue
            if any(current[key] != row[key] for key in ('sha256', 'size', 'end')):
                amendment = amendments.get(row['address'])
                if amendment is None:
                    raise ValueError('Supplemental IDA index changes a canonical body')
                validate_owner_extent_amendment(root, row, current, amendment,
                                               binding['original_sha256'], image)
                used_amendments.add(row['address'])
                continue
            if current['chunks'] != row['chunks']:
                review = normalizations.get(row['address'])
                if review is None:
                    raise ValueError('Supplemental IDA index changes canonical chunks')
                validate_nop_chunk_normalization(row, current, raw, load, review, image)
                used_normalizations.add(row['address'])
        if used_amendments != set(amendments):
            raise ValueError('Unused owner extent amendment')
        if used_normalizations != set(normalizations):
            raise ValueError('Unused canonical chunk normalization')
        if used_data_corrections != set(data_corrections):
            raise ValueError('Unused canonical SDK data correction')
        for row in functions:
            words = row['raw_instructions']
            previous_end = -1
            for start, end in sorted(row['chunks']):
                if (type(start) is not int or type(end) is not int or
                        start % 4 or end % 4 or start >= end or start < previous_end):
                    raise ValueError('Invalid supplemental IDA index chunk')
                previous_end = end
            addresses = [address for start, end in row['chunks']
                         for address in range(start, end, 4)]
            if (addresses != [word['address'] for word in words] or
                    row['size'] != len(words) * 4):
                raise ValueError('Supplemental IDA index instruction/chunk mismatch')
            for word in words:
                offset = word['address'] - load['base'] + load.get('offset', 0)
                expected = bytes.fromhex(word['bytes'])
                if (len(expected) != 4 or offset < load.get('offset', 0) or
                        raw[offset:offset + 4] != expected or
                        int(word['word'], 16) != int.from_bytes(expected, 'little')):
                    raise ValueError('Supplemental IDA index instruction differs from original')
        exports[image] = folder
    for binding in additional_bindings(root, project):
        image, folder = validate_additional_export(root, binding)
        if image in exports:
            raise ValueError('Additional IDA image duplicates an existing index input')
        exports[image] = folder
    image_selection = project.get('analysis', {}).get('index_images')
    if image_selection is not None:
        if (not isinstance(image_selection, list) or not image_selection or
                any(not isinstance(image, str) for image in image_selection) or
                len(set(image_selection)) != len(image_selection)):
            raise ValueError('Original index image selection requires unique image names')
        missing = sorted(set(image_selection) - set(exports))
        if missing:
            raise ValueError('Selected original index images are missing: ' + ', '.join(missing))
        exports = {image: exports[image] for image in image_selection}
    return [exports[image] for image in sorted(exports)]


def pseudocode_paths(root, project, image, folder, functions):
    """preserve hash-bound canonical pseudocode when a supplemental rerun failed"""
    paths = {row['address']: folder / row['pseudocode'] if row.get('pseudocode') else None
             for row in functions}
    selected = [item for item in project.get('analysis', {}).get('index_exports', [])
                if item.get('image') == image and item.get('pseudocode_fallbacks')]
    if not selected:
        return paths
    if len(selected) != 1:
        raise ValueError('Duplicate pseudocode fallback selection')
    binding = selected[0]
    ref = binding['pseudocode_fallbacks']
    manifest = _owned(root, ref.get('path'))
    if not manifest.is_relative_to(root / 'status') or _digest(manifest) != ref.get('sha256'):
        raise ValueError('Pseudocode fallback manifest changed')
    canonical = _owned(root, project['paths']['ida_exports']) / image
    baseline = canonical / 'functions.json'
    if _digest(baseline) != binding.get('canonical_functions_sha256'):
        raise ValueError('Pseudocode fallback baseline changed')
    old = {row['address']: row for row in _read(baseline)}
    current = {row['address']: row for row in functions}
    seen = set()
    for row in _read(manifest):
        address = row['address']
        if address in seen or address not in old or address not in current:
            raise ValueError('Invalid pseudocode fallback identity')
        seen.add(address)
        if any(old[address][key] != current[address][key] for key in ('sha256', 'size', 'end', 'chunks')):
            raise ValueError('Pseudocode fallback original body changed')
        path = _owned(root, row.get('path'))
        if (not old[address].get('pseudocode') or path != (canonical / old[address]['pseudocode']).resolve()
                or _digest(path) != row.get('sha256')):
            raise ValueError('Pseudocode fallback artifact changed')
        if paths[address] is None:
            paths[address] = path
    return paths


def index_profile(root, project, image):
    """Resolve a retained additional image's original profile"""
    matches = [item for item in additional_bindings(Path(root).resolve(), project)
               if item.get('image') == image]
    if len(matches) > 1:
        raise ValueError('Duplicate additional IDA image profile')
    if matches:
        return _owned(Path(root).resolve(), matches[0].get('config'))
    selected = [item for item in project.get('analysis', {}).get('index_exports', [])
                if item.get('image') == image]
    if len(selected) > 1:
        raise ValueError('Duplicate supplemental IDA image profile')
    if selected and selected[0].get('config_root'):
        import startup
        return startup._ida_config_directory(Path(root).resolve(), project,
                                             selected[0]['config_root']) / (image + '.json')
    return _owned(Path(root).resolve(), project.get('paths', {}).get('ida_configs', 'tools/ida')) / (image + '.json')


def additional_bindings(root, project):
    """Read an optional hash-bound manifest of retained additional images"""
    value = project.get('analysis', {}).get('additional_index_exports', [])
    if isinstance(value, dict):
        path = _owned(root, value.get('path'))
        if not path.is_relative_to(root / 'status') or _digest(path) != value.get('sha256'):
            raise ValueError('Additional IDA index manifest changed')
        value = _read(path)
    if not isinstance(value, list):
        raise ValueError('Additional IDA index inputs must be a list')
    return value


def validate_additional_export(root, binding):
    """Verify retained image inputs without running analysis or changing snapshots"""
    root = Path(root).resolve()
    folder = _owned(root, binding.get('path'))
    config = _owned(root, binding.get('config'))
    review = _owned(root, binding.get('review'))
    if not folder.is_relative_to(root / 'status') or not review.is_relative_to(root / 'status'):
        raise ValueError('Additional IDA input must retain project status provenance')
    if _digest(config) != binding.get('config_sha256') or _digest(review) != binding.get('review_sha256'):
        raise ValueError('Additional IDA profile or review changed')
    files = binding.get('files', {})
    required = {'functions.json', 'export-report.json', 'symbols.json', 'data-xrefs.json',
                'decompilation-failures.json'}
    if not required <= files.keys():
        raise ValueError('Additional IDA inventory lacks required input hashes')
    for name, expected in files.items():
        path = _owned(root, (folder / name).relative_to(root).as_posix())
        if not path.is_relative_to(folder) or _digest(path) != expected:
            raise ValueError('Additional IDA export file changed: ' + name)
    profile, report = _read(config), _read(folder / 'export-report.json')
    image = binding.get('image')
    if not image or profile.get('image') != image or report.get('image') != image:
        raise ValueError('Additional IDA image identity mismatch')
    reported_profile = report.get('config')
    inherited_thread = profile.get('gp_evidence', {}).get('source') == 'inherited_thread_resource_loader'
    reviewed_overlay = profile.get('gp_evidence', {}).get('source') == 'inherited_reviewed_overlay'
    if (inherited_thread or reviewed_overlay) and isinstance(reported_profile, dict):
        reported_profile = json.loads(json.dumps(reported_profile))
        reported_profile.pop('output', None)
        reported_profile.pop('rebuild', None)
        for item in reported_profile.get('loads', []):
            item['path'] = _owned(root, item['path']).relative_to(root).as_posix()
        if reported_profile.get('external_symbols'):
            reported_profile['external_symbols'] = _owned(root, reported_profile['external_symbols']).relative_to(root).as_posix()
    if not profile.get('gp') or profile['gp'] != report.get('gp') or reported_profile != profile:
        raise ValueError('Additional IDA GP or original profile mismatch')
    loads = profile.get('loads', [])
    if len(loads) != 1:
        raise ValueError('Additional IDA input requires one retained image load')
    load = loads[0]
    original = _owned(root, load.get('path'))
    if _digest(original) != binding.get('original_sha256'):
        raise ValueError('Additional IDA original image changed')
    raw, seen = original.read_bytes(), set()
    if inherited_thread or reviewed_overlay:
        import startup
        startup.validate_gp_config(root, profile)
    else:
        initializers = profile.get('gp_evidence', {}).get('runtime_initializers', [])
        if len(initializers) != 1 or initializers[0].get('value') != profile['gp']:
            raise ValueError('Additional IDA input lacks one reviewed GP initializer')
        gp_offset = initializers[0]['site'] - load['base'] + load.get('offset', 0)
        high = int.from_bytes(raw[gp_offset:gp_offset + 4], 'little')
        low = int.from_bytes(raw[gp_offset + 4:gp_offset + 8], 'little')
        immediate = low & 0xffff
        value = (((high & 0xffff) << 16) + (immediate - 0x10000 if immediate & 0x8000 else immediate)) & 0xffffffff
        if gp_offset < load.get('offset', 0) or high >> 16 != 0x3c1c or low >> 16 != 0x279c or value != profile['gp']:
            raise ValueError('Additional IDA GP initializer differs from original bytes')
    for row in _read(folder / 'functions.json'):
        address = row['address']
        if address in seen:
            raise ValueError('Duplicate additional IDA function')
        seen.add(address)
        previous_end = -1
        for start, end in sorted(row['chunks']):
            offset = start - load['base'] + load.get('offset', 0)
            if (start % 4 or end % 4 or start >= end or start < previous_end or
                    offset < load.get('offset', 0) or offset + end - start > len(raw)):
                raise ValueError('Additional IDA chunk escapes original image')
            previous_end = end
        addresses = [site for start, end in row['chunks'] for site in range(start, end, 4)]
        words = row['raw_instructions']
        if addresses != [word['address'] for word in words] or len(words) * 4 != row['size']:
            raise ValueError('Additional IDA chunk/instruction mismatch')
        body = bytearray()
        for word in words:
            offset = word['address'] - load['base'] + load.get('offset', 0)
            expected = bytes.fromhex(word['bytes'])
            if (len(expected) != 4 or offset < load.get('offset', 0) or
                    raw[offset:offset + 4] != expected or
                    int(word['word'], 16) != int.from_bytes(expected, 'little')):
                raise ValueError('Additional IDA instruction differs from original')
            body.extend(expected)
        if hashlib.sha256(body).hexdigest() != row['sha256']:
            raise ValueError('Additional IDA function hash mismatch')
        required_paths = ['functions/%08X.lst' % address]
        if row.get('pseudocode'):
            required_paths.append(row['pseudocode'])
        if not set(required_paths) <= files.keys():
            raise ValueError('Additional IDA function lacks listing/pseudocode binding')
    return image, folder
