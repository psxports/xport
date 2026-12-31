"""Compare independent PsyQ recognition with preserved Ghidra detector reports"""
import argparse
import json
from pathlib import Path

from psyq_analyzer import bind_inventory, compare, save_scan, scan
from psyq_catalog import file_sha
from xport_project import load_project


def project_cases(project, images=None):
    root, config = load_project(project)
    toolset = Path(config['toolset'])
    toolset = toolset.resolve() if toolset.is_absolute() else (root / toolset).resolve()
    if toolset != Path(__file__).resolve().parent:
        raise ValueError('Project selects another xport toolset')
    excluded = {row['image'] for row in config.get('analysis', {}).get('excluded_images', [])}
    cases = []
    for image in config['analysis']['images']:
        if image in excluded:
            continue
        if images is not None and image not in images:
            continue
        if Path(image).name != image:
            raise ValueError('Image identity must be a single filename')
        profile_path = root / config['paths']['ida_configs'] / (image + '.json')
        profile = json.loads(profile_path.read_text(encoding='utf-8-sig'))
        if profile.get('image') != image or len(profile['loads']) != 1:
            raise ValueError('Expected image-qualified single-load original profile')
        image_path = Path(profile['loads'][0]['path'])
        if not image_path.is_absolute():
            image_path = root / image_path
        possible = [root / 'orig/ghidra' / (image + '.json'),
                    root / 'status/ghidra/runs/startup-psyq-v1' / (image + '.json')]
        reports = [p for p in possible if p.is_file()]
        if len(reports) != 1:
            raise ValueError('Expected exactly one preserved detector baseline for ' + image)
        cases.append(dict(root=root, project=config['name'], image=image, image_path=image_path,
                          gp=profile.get('gp'), profile=profile_path, ghidra=reports[0],
                          inventory=root / config['paths']['ida_exports'] / image / 'functions',
                          status=root / config['paths']['status']))
    return cases


def benchmark(catalog, projects, run, output, images=None):
    if not run or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in run):
        raise ValueError('Run name must be a single safe directory name')
    output = Path(output)
    if output.exists():
        raise ValueError('Refusing to overwrite benchmark')
    if images is not None and (not images or any(Path(image).name != image for image in images)):
        raise ValueError('Selected images must be explicit image filenames')
    cases = [case for project in projects for case in project_cases(project, images)]
    if not cases or (images is not None and set(images) - {case['image'] for case in cases}):
        raise ValueError('Selected image is absent or excluded from the explicit projects')
    if len({(c['root'], c['image']) for c in cases}) != len(cases):
        raise ValueError('Duplicate benchmark image')
    for case in cases:
        case['output'] = case['status'] / 'psyq-analyzer' / run / case['image']
        if case['output'].exists():
            raise ValueError('Refusing to overwrite analysis: ' + str(case['output']))
    results = []
    for case in cases:
        report = scan(catalog, case['image_path'], case['image'], case['gp'])
        profile = json.loads(case['profile'].read_text(encoding='utf-8-sig'))
        if profile['loads'][0]['base'] != report['base'] or profile['loads'][0].get('offset') != 0x800:
            raise ValueError('Original executable does not match configured load profile')
        bind_inventory(report, case['inventory'])
        comparison = compare(report, case['ghidra'], case['inventory'])
        save_scan(report, case['output'])
        comparison_path = case['output'] / 'comparison.json'
        comparison_path.write_text(json.dumps(comparison, indent=2) + '\n', encoding='utf-8')
        row = dict(project=case['project'], project_path=str(case['root']), image=case['image'],
                   image_sha256=report['input_sha256'], profile=str(case['profile']),
                   profile_sha256=file_sha(case['profile']), report=str(case['output'] / 'report.json'),
                   report_sha256=file_sha(case['output'] / 'report.json'), comparison=str(comparison_path),
                   comparison_sha256=file_sha(comparison_path), ghidra=comparison['ghidra'],
                   analyzer=report['summary'], comparison_summary=comparison['summary'])
        results.append(row)
        print(json.dumps(row), flush=True)
    result = dict(schema='xport-psyq-benchmark-v1', catalog=str(Path(catalog).resolve()),
                  catalog_sha256=file_sha(catalog), runner_sha256=file_sha(__file__), results=results)
    if images is not None:
        result['selected_images'] = sorted(set(images))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--project', type=Path, action='append', required=True)
    parser.add_argument('--run', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--image', action='append', help='Explicitly select a configured, nonexcluded image; repeat as needed')
    args = parser.parse_args()
    benchmark(args.catalog, args.project, args.run, args.output, args.image)


if __name__ == '__main__':
    main()
