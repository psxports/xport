"""Resolve explicit runtime marker labels to original analysis image identities"""
import json


def aliases(root, config=None):
    if config is None:
        path = root / 'xport-project.json'
        config = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    analysis = config.get('analysis', {})
    mapping = analysis.get('marker_image_aliases', {})
    images = set(analysis.get('images', []))
    if not isinstance(mapping, dict) or len(set(mapping.values())) != len(mapping):
        raise ValueError('Marker aliases require one explicit label per analysis image')
    for label, image in mapping.items():
        if not isinstance(label, str) or not label or image not in images or label in images and label != image:
            raise ValueError('Invalid or conflicting marker image alias')
    return mapping


def normalize(markers, mapping):
    return [(address, mapping.get(image, image)) for address, image in markers]


def canonicalize(root, functions):
    mapping = aliases(root)
    for function in functions:
        function['marker_labels'] = function['markers']
        function['markers'] = normalize(function['markers'], mapping)
    return functions
