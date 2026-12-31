"""Resolve the online agent contract and report verified multiplayer milestones."""
import argparse
import json

from project_context import show
from xport_project import load_project


def progress(root, config):
    remaining = {f'online-{i:02}' for i in range(1, 11)}
    review = []
    after = ''
    while True:
        page = show(root, config, stage='online', subsystem='network', after=after, limit=32)
        for item in page['records']:
            key = item['key']
            if key not in remaining or item['kind'] != 'check' or not item['summary'].startswith('PASS '):
                continue
            if item['applicability'] == 'references_unchanged':
                remaining.remove(key)
            else:
                review.append(key)
        after = page['next']
        if not after:
            break
    percent = 100 - 10 * len(remaining)
    return {'percent': percent, 'title': f'online: {percent}%', 'remaining': sorted(remaining),
            'review': review}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--progress', action='store_true', help='Only report evidence-backed progress')
    args = parser.parse_args()
    root, config = load_project()
    result = progress(root, config)
    if not args.progress:
        result.update(command='online', project=str(root), document='docs/ONLINE.md', goal_required=True,
                      action='Read the full contract, create or resume one goal and implement multiplayer in this project',
                      terminal='Complete integration and verification. Report actual blockers and untested routes.')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
