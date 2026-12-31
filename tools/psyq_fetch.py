"""Fetch SDK data tracks from remote ZIPs without downloading audio tracks"""
import argparse
import concurrent.futures
import io
import json
from pathlib import Path
import time
from urllib.request import Request, urlopen
import zipfile

from psyq_catalog import file_sha, sha, safe_name


class RemoteZip(io.RawIOBase):
    def __init__(self, url, size):
        self.url, self.size, self.position = url, size, 0

    def seekable(self):
        return True

    def readable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        self.position = offset if whence == 0 else self.position + offset if whence == 1 else self.size + offset
        if self.position < 0:
            raise ValueError('Negative remote ZIP offset')
        return self.position

    def read(self, size=-1):
        size = self.size - self.position if size < 0 else min(size, self.size - self.position)
        if size <= 0:
            return b''
        first = self.position
        if size > 8 * 1024 * 1024:
            spans = [(at, min(4 * 1024 * 1024, first + size - at))
                     for at in range(first, first + size, 4 * 1024 * 1024)]
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                blocks = list(pool.map(lambda span: self.read_range(*span), spans))
            self.position += size
            return b''.join(blocks)
        data = self.read_range(first, size)
        self.position += size
        return data

    def read_range(self, first, size):
        last = first + size - 1
        request = Request(self.url, headers={'Range': f'bytes={first}-{last}',
                                            'User-Agent': 'xport-psyq-catalog/1'})
        for attempt in range(3):
            try:
                with urlopen(request, timeout=45) as response:
                    expected = f'bytes {first}-{last}/{self.size}'
                    if response.status != 206 or response.headers.get('Content-Range') != expected:
                        raise ValueError('Server did not honor exact ZIP range: ' + str(response.headers))
                    data = response.read()
                if len(data) != size:
                    raise ValueError('Truncated remote ZIP range')
                return data
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(1 + attempt)


def fetch(url, size, output, expected_sha1=None):
    output = Path(output)
    if output.exists() or output.with_suffix('.source.json').exists():
        raise ValueError('Refusing to overwrite SDK download')
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix('.partial')
    if temporary.exists():
        raise ValueError('Partial SDK download already exists')
    temporary.open('xb').close()
    members = []
    try:
        with zipfile.ZipFile(RemoteZip(url, size)) as source:
            selected = [i for i in source.infolist() if '(track 1)' in i.filename.lower()
                        and i.filename.lower().endswith('.bin')]
            if not selected:
                candidates = [i for i in source.infolist() if i.filename.lower().endswith(('.bin', '.iso'))]
                if len(candidates) == 1:
                    selected = candidates
            if len(selected) != 1:
                raise ValueError('Expected exactly one SDK data track in remote ZIP')
            selected += [i for i in source.infolist() if i.filename.lower().endswith('.cue')]
            with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as compact:
                for entry in selected:
                    name = safe_name(entry.filename)
                    data = source.read(entry)
                    compact.writestr(name, data)
                    members.append(dict(path=name, bytes=len(data), sha256=sha(data),
                                        original_crc32=f'{entry.CRC:08x}', original_zip_crc_verified=True,
                                        original_compressed_bytes=entry.compress_size))
        provenance = dict(schema='xport-psyq-remote-subset-v1', url=url, remote_bytes=size,
                          expected_remote_sha1=expected_sha1, full_remote_hash_verified=False,
                          note='Only the original data track and CUE were fetched; CRC checked, SHA-256 recorded',
                          members=members, sha256=file_sha(temporary))
        temporary.rename(output)
        output.with_suffix('.source.json').write_text(json.dumps(provenance, indent=2) + '\n', encoding='utf-8')
        return provenance
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--size', type=int, required=True)
    parser.add_argument('--expected-sha1')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(fetch(args.url, args.size, args.output, args.expected_sha1)))


if __name__ == '__main__':
    main()
