"""Classify current cast-check failures without claiming producer or MIPS acceptance."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def failure_class(check):
    if check.get('state') != 'REJECTED':
        return 'UNRESOLVED_' + check.get('state', 'UNKNOWN')
    failures = [p['property'] for p in check.get('properties', []) if p.get('status') == 'FAILURE']
    if any(p.startswith('rewrite_check.assertion.') for p in failures):
        return 'VALUE_DIFFERENCE_WITH_CURRENT_INPUT_TYPES'
    if failures and all(p.startswith('rewrite_check.overflow.') for p in failures):
        return 'PRODUCER_RANGES_NEEDED_FOR_SIGNED_OVERFLOW'
    return 'PRODUCER_OR_OPERATION_DOMAIN_NEEDED'


def review(project, inventory, reports):
    project = Path(project).resolve()
    for row in inventory['files']:
        if sha256(project / row['source']) != row['sha256']:
            raise ValueError('Stale inventory source: ' + row['source'])
    checks = defaultdict(list)
    stale = []
    for name, report in reports:
        headers = report.get('configuration', {}).get('header_inputs', {})
        changed_headers = [p for p, expected in headers.items() if sha256(Path(p)) != expected]
        if changed_headers:
            stale.append({'report': name, 'changed_headers': changed_headers})
            continue
        for step in report['passes']:
            source = step['source']
            # Never transfer a proof through changed source or a source-changing pass
            if not (step['before_sha256'] == step['after_sha256'] == sha256(project / source)):
                stale.append({'report': name, 'source': source, 'pass': step['pass']})
                continue
            for profile, items in step['cbmc_checks'].items():
                for check in items:
                    checks[(source.replace('\\', '/'), check['cast_site'][0])].append({
                        'report': name, 'profile': profile, 'classification': failure_class(check),
                        'harness_sha256': check['harness_sha256'],
                        'properties': check.get('properties', []),
                    })
    entries = []
    for site in inventory['casts']:
        evidence = checks.get((site['source'].replace('\\', '/'), site['offset']), [])
        expected = {p['configuration'] for p in site['parsed']}
        observed = {p['profile'] for p in evidence}
        outcomes = {p['classification'] for p in evidence}
        if evidence and expected and expected <= observed and len(outcomes) == 1:
            state = next(iter(outcomes))
        elif evidence:
            state = 'PROFILE_OR_PROOF_CONSENSUS_NEEDED'
        elif site['state'] == 'RETAINED_FIXED32_MACRO_DEFINITION':
            state = 'EXISTING_MACRO_WIDTH_CONTRACT'
        else:
            state = 'NO_CURRENT_SCALAR_DELETION_PROOF'
        entries.append({k: site[k] for k in ('source', 'line', 'offset', 'target', 'context')} |
                       {'state': state, 'evidence': evidence})
    return {'state': 'INCOMPLETE_PRODUCER_AND_NUMERIC_REVIEW', 'physical_casts': len(entries),
            'counts': dict(Counter(e['state'] for e in entries)), 'entries': entries,
            'stale_passes_excluded': stale,
            'scope': 'Exact current source hashes and per-configuration scalar deletion checks only',
            'limitations': 'A failed deletion does not establish correct producer types. Overflow-only failures need producer ranges. No type, MIPS, ABI or gameplay acceptance is inferred.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--inventory', type=Path, required=True)
    parser.add_argument('--checks', type=Path, action='append', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = review(args.project, json.loads(args.inventory.read_text()),
                    [(str(p), json.loads(p.read_text())) for p in args.checks])
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'physical_casts': result['physical_casts'], 'counts': result['counts']}))


if __name__ == '__main__':
    main()
