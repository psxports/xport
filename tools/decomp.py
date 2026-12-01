"""Read the complete static game-function queue for the decomp agent task"""
import argparse
import json

from project_context import queue
from xport_project import load_project


def inventory(root, config, image=None, limit=8, after=None):
    result = queue(root, config, image=image, limit=limit, after=after, state='uncovered')
    if not result['available']:
        raise ValueError('Accepted analysis database missing; complete startup analysis first')
    counts = result.get('image_qualified_counts', result['counts'])
    done = counts['decompiled']
    total = done + counts['uncovered']
    percent = (200 * done + total) // (2 * total) if total else 100
    return dict(result, command='decomp', goal_required=True,
                document='docs/DECOMP.md', title=f'decomp: {percent}%',
                completed=done, total=total,
                terminal='Complete all selected bodies, integrate and pass required final checks')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image')
    parser.add_argument('--limit', type=int, default=8)
    parser.add_argument('--after')
    args = parser.parse_args()
    root, config = load_project()
    print(json.dumps(inventory(root, config, **vars(args)), ensure_ascii=False))


if __name__ == '__main__':
    main()
