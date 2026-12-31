"""Verify reviewed resource reads spanning adjacent extracted ordinary files."""
import hashlib
import json

from overlay_gp import _digest, _owned


def validate_extent(root, review, extraction, overlay, index, lba, sectors, parent_sha256):
    binding = review.get('resource_byte_evidence', {})
    proof_path = _owned(root, binding.get('path'), 'status')
    if binding.get('sha256') != _digest(proof_path):
        raise ValueError('Stale resource byte evidence')
    proof = json.loads(proof_path.read_text(encoding='utf-8-sig'))
    if proof.get('image_sha256') != parent_sha256:
        raise ValueError('Resource extent evidence selects another parent image')
    rows = [r for r in proof.get('resources', []) if r.get('index') == index]
    if len(rows) != 1:
        raise ValueError('Missing unique resource extent evidence')
    row = rows[0]
    if (row.get('match') is not True or row.get('lba') != lba or
            row.get('sectors') != sectors or row.get('bytes') != sectors * 2048):
        raise ValueError('Resource extent differs from original descriptor')
    pieces = row.get('pieces', [])
    if len(pieces) < 2 or type(sectors) is not int or sectors <= 0:
        raise ValueError('Extended resource requires multiple bounded files')
    files = [f for disc in extraction['discs'] for f in disc['files']]
    cursor, remaining, payload = lba, sectors, bytearray()
    identities = []
    for number, piece in enumerate(pieces):
        path = _owned(root, 'bin/' + piece['path'], 'bin/DATA')
        matches = [f for f in files if (root / f['path']).resolve() == path]
        if len(matches) != 1:
            raise ValueError('Resource extent file is not uniquely extracted')
        file = matches[0]
        raw = path.read_bytes()
        if file.get('bytes') != len(raw) or file.get('sha256') != hashlib.sha256(raw).hexdigest():
            raise ValueError('Resource extent file identity changed')
        offset, count = piece.get('relative_sector'), piece.get('sectors')
        length = (len(raw) + 2047) // 2048
        if (type(offset) is not int or type(count) is not int or offset < 0 or count <= 0 or
                count > remaining or offset + count > length or file['lba'] + offset != cursor):
            raise ValueError('Resource extent has a gap, overlap or unbounded piece')
        if number == 0 and (path != overlay or offset != 0 or count != length):
            raise ValueError('Resource extent must start with the whole overlay file')
        padded = raw + bytes(length * 2048 - len(raw))
        payload.extend(padded[offset * 2048:(offset + count) * 2048])
        identities.append(dict(path=piece['path'], sha256=file['sha256'], sectors=count))
        cursor += count
        remaining -= count
    if remaining or hashlib.sha256(payload).hexdigest() != row.get('sha256'):
        raise ValueError('Resource extent bytes differ from reviewed original read')
    return dict(index=index, sectors=sectors, sha256=row['sha256'], pieces=identities,
                scope='Original read extent only; code/GP preservation is limited to declared CODE ranges')
