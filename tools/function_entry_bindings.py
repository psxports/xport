"""Validate reviewed code entries with exact prefixes or executable continuations."""
import hashlib
import json
from pathlib import Path
import struct


def reviewed_entries(root, config):
    relative = config.get('analysis', {}).get('reviewed_function_entries')
    if not relative:
        return {}
    root = Path(root).resolve()

    def local(value):
        path = (root / value).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError('Missing project entry-binding evidence: ' + value)
        return path

    manifest = local(relative)
    document = json.loads(manifest.read_text(encoding='utf-8-sig'))
    if document.get('schema') != 'xport-function-entries-v1':
        raise ValueError('Unsupported function entry binding schema')
    result, destinations, files = {}, set(), {}
    for row in document['entries']:
        identity = (row['image'], int(row['inventory_address'], 16))
        entry = int(row['entry_address'], 16)
        destination = (row['image'], entry)
        if identity in result or destination in destinations:
            raise ValueError('Duplicate function entry binding')
        kind = row.get('kind', 'data_prefix')
        if kind not in ('data_prefix', 'code_prefix', 'code_suffix'):
            raise ValueError('Unsupported function entry binding kind')
        code_prefix = kind == 'code_prefix'
        code_suffix = kind == 'code_suffix'
        extension = bytes.fromhex(row['suffix_code'] if code_suffix else
                                  row['prefix_code'] if code_prefix else row['prefix_data'])
        size = row['original_size']
        expected_entry = (identity[1] if code_suffix else identity[1] - len(extension)
                          if code_prefix else identity[1] + len(extension))
        if (not extension or len(extension) % 4 or size <= 0 or size % 4 or
                (not code_prefix and not code_suffix and size <= len(extension)) or entry != expected_entry):
            raise ValueError('Invalid reviewed prefix entry range')
        path = local(row['image_path'])
        if path not in files:
            files[path] = path.read_bytes()
        image = files[path]
        if hashlib.sha256(image).hexdigest() != row['image_sha256']:
            raise ValueError('Changed original entry-binding image')
        image_format = row.get('image_format', 'psx_exe')
        if image_format == 'raw_overlay':
            load_address = int(row['load_address'], 16)
            configured_images = config.get('analysis', {}).get('images', [])
            overlay_identity = identity[0].startswith('OVL_') or (identity[0].endswith(('.OVR', '.OVL')) and identity[0] in configured_images)
            if not overlay_identity or load_address < 0x80000000 or load_address > 0xFFFFFFFF or load_address % 4:
                raise ValueError('Invalid raw-overlay entry-binding load address')
            first = 0
        elif image_format == 'psx_exe':
            if len(image) < 0x800 or image[:8] != b'PS-X EXE':
                raise ValueError('Changed original entry-binding image')
            first = 0x800
            load_address = struct.unpack_from('<I', image, 0x18)[0]
        else:
            raise ValueError('Unsupported entry-binding image format')
        offset = first + (entry if code_prefix else identity[1]) - load_address
        span_size = size + len(extension) if code_prefix or code_suffix else size
        if offset < first or offset + span_size > len(image):
            raise ValueError('Entry binding outside original image')
        span = image[offset:offset + span_size]
        original = span[:size] if code_suffix else span[len(extension):] if code_prefix else span
        code = span if code_prefix or code_suffix else span[len(extension):]
        actual_extension = span[size:] if code_suffix else span[:len(extension)]
        if (hashlib.sha256(original).hexdigest() != row['original_sha256'] or
                actual_extension != extension or
                hashlib.sha256(code).hexdigest() != row['code_sha256']):
            raise ValueError('Changed original entry range or prefix')
        review = local(row['review']['path'])
        if hashlib.sha256(review.read_bytes()).hexdigest() != row['review']['sha256']:
            raise ValueError('Changed function entry review')
        if not row.get('reason'):
            raise ValueError('Function entry binding requires a reviewed reason')
        result[identity] = dict(row, native_entry=entry,
                                evidence=[relative, row['image_path'], row['review']['path']])
        destinations.add(destination)
    return result


def marker_binding(root, config, image, address, original, body, *, reviewed=None):
    from marker_names import aliases, normalize
    markers = normalize(body['markers'], aliases(root, config))
    row = (reviewed_entries(root, config) if reviewed is None else reviewed).get((image, address))
    if not row and (address, image) in markers:
        return None
    if not row or not markers:
        from shared_function_bindings import binding
        shared = binding(root, config, image, address, original, body)
        if shared:
            if row and row['original_sha256'] != original['sha256']:
                raise ValueError('Shared entry original hash differs')
            return dict(row or {}, **shared)
    if (not row or row['original_sha256'] != original['sha256'] or
            markers != [(row['native_entry'], image)]):
        raise ValueError('Translation requires its exact image-qualified FUNCTION_MARKER or reviewed code entry')
    return row
