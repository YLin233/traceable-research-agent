"""Resumable HTTP range downloader for public large artifacts."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import argparse
import requests
import time


def download(url, target, workers=24):
    target = Path(target)
    if target.exists() and target.stat().st_size:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    probe = requests.get(url, headers={'Range': 'bytes=0-0'}, timeout=60)
    probe.raise_for_status()
    if probe.status_code != 206:
        raise RuntimeError('Range downloads unsupported')
    total = int(probe.headers['Content-Range'].split('/')[-1])
    size = 8*1024*1024
    parts = target.with_suffix(target.suffix + '.parts')
    parts.mkdir(exist_ok=True)
    def fetch(index):
        begin, end = index*size, min(total, (index+1)*size)-1
        part = parts / str(index)
        if part.exists() and part.stat().st_size == end-begin+1:
            return
        for attempt in range(5):
            try:
                # Cache-busting query distinguishes range requests at proxies.
                join = '&' if '?' in url else '?'
                response = requests.get(url + join + f'download_range={begin}',
                                        headers={'Range': f'bytes={begin}-{end}'}, timeout=120)
                response.raise_for_status()
                if response.status_code != 206 or len(response.content) != end-begin+1 or not response.headers.get('Content-Range', '').startswith(f'bytes {begin}-{end}/'):
                    raise RuntimeError('Unexpected range response')
                part.write_bytes(response.content)
                if index % 16 == 0:
                    print('Part', index, '/', (total+size-1)//size, flush=True)
                return
            except (requests.RequestException, RuntimeError):
                if attempt == 4:
                    raise
                time.sleep(1)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(fetch, range((total+size-1)//size)))
    temporary = target.with_suffix(target.suffix+'.assembling')
    with temporary.open('wb') as stream:
        for index in range((total+size-1)//size):
            stream.write((parts/str(index)).read_bytes())
    temporary.replace(target)
    # Only delete the exact part files created above, never a recursive path.
    for index in range((total+size-1)//size):
        (parts/str(index)).unlink()
    parts.rmdir()
    print('Downloaded', target.name, total, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('url'); parser.add_argument('output')
    args = parser.parse_args()
    download(args.url, args.output)
