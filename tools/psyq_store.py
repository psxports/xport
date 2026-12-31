"""Preserve SDK libraries, headers and source evidence in xport/psyq/VERSION"""
import argparse
import json
from pathlib import Path
import shutil
import time

from psyq_catalog import archive_files, canonical, file_sha, safe_name, sha


def store_source(version, source_id, archive, store, url=None, executable=None):
    for value in (version, source_id):
        if not value or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._' for c in value) or value in ('.', '..'):
            raise ValueError('Unsafe version or source ID')
    archive, store = Path(archive).resolve(), Path(store).resolve()
    destination = store / version / 'sources' / source_id
    if destination.exists():
        raise ValueError('Refusing to overwrite preserved source')
    stage = destination.with_name(source_id + '.building')
    stage.mkdir(parents=True, exist_ok=False)
    try:
        rows = []
        for name, data in archive_files(archive, executable, include_headers=True):
            relative = safe_name(name.split('!/', 1)[-1]).removeprefix('./')
            output = stage / 'sdk' / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            if output.exists() and output.read_bytes() != data:
                raise ValueError('Conflicting SDK output path: ' + relative)
            output.write_bytes(data)
            rows.append(dict(original_path=name, path='sdk/' + relative, bytes=len(data), sha256=sha(data)))
        if not rows:
            raise ValueError('No SDK libraries or headers found')
        source_hash = (sha(canonical([(n, sha(d)) for n, d in archive_files(archive, executable)]).encode())
                       if archive.is_dir() else file_sha(archive))
        sidecar = archive.with_suffix('.source.json')
        upstream = json.loads(sidecar.read_text(encoding='utf-8')) if sidecar.is_file() else {}
        if upstream and upstream.get('sha256') != source_hash:
            raise ValueError('Upstream source hash mismatch')
        manifest = dict(schema='xport-psyq-preserved-source-v1', version=version, source_id=source_id,
                        source_path=str(archive), source_sha256=source_hash, source_url=url,
                        upstream=upstream, extractor_sha256=file_sha(__file__),
                        catalog_parser_sha256=file_sha(Path(__file__).with_name('psyq_catalog.py')),
                        files=sorted(rows, key=lambda r: r['path']))
        (stage / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        sdk_hash = sha(canonical([(n, sha(d)) for n, d in archive_files(stage / 'sdk')]).encode())
        (stage / 'sdk.source.json').write_text(json.dumps(dict(
            schema='xport-psyq-directory-source-v1', sha256=sdk_hash, source_url=url,
            manifest_sha256=file_sha(stage / 'manifest.json'), upstream=upstream,
            original_source_sha256=source_hash), indent=2) + '\n', encoding='utf-8')
        for attempt in range(5):
            try:
                stage.rename(destination)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
        return dict(version=version, source_id=source_id, directory=str((destination / 'sdk').relative_to(store)).replace('\\', '/'),
                    files=len(rows), manifest=str((destination / 'manifest.json').relative_to(store)).replace('\\', '/'),
                    manifest_sha256=file_sha(destination / 'manifest.json'))
    except BaseException:
        # The verified staging path belongs only to this extraction
        if stage.resolve().is_relative_to(store) and stage.name == source_id + '.building':
            shutil.rmtree(stage)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', required=True)
    parser.add_argument('--source-id', required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--url')
    parser.add_argument('--sevenzip')
    args = parser.parse_args()
    print(json.dumps(store_source(args.version, args.source_id, args.archive, args.store, args.url, args.sevenzip)))


if __name__ == '__main__':
    main()
