"""Download only BGE dense model files, pinned to an immutable HF revision."""
import hashlib
import json
import os
from pathlib import Path
import time
import requests
from dotenv import load_dotenv

REPO = Path(__file__).resolve().parents[1]
load_dotenv(REPO / '.env', override=False)
TARGET = Path(os.getenv('RAG_MODEL_PATH') or REPO / 'models/bge-m3')
if not TARGET.is_absolute():
    TARGET = REPO / TARGET
PINNED_REVISION = '5617a9f61b028005a4858fdac845db406aefb181'


def main():
    TARGET.mkdir(parents=True, exist_ok=True)
    manifest = TARGET / 'revision.json'
    if manifest.exists():
        info = json.loads(manifest.read_text(encoding='utf-8'))
        revision = info['revision']
    else:
        revision = PINNED_REVISION
        info = {'model': 'BAAI/bge-m3', 'revision': revision}
        manifest.write_text(json.dumps(info, indent=2), encoding='utf-8')
    files = ['config.json', 'tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json',
             'sentencepiece.bpe.model', 'pytorch_model.bin']
    for name in files:
        target = TARGET / name
        if target.exists():
            print('Present:', name, flush=True)
            continue
        partial = TARGET / (name + '.partial')
        for attempt in range(5):
            try:
                offset = partial.stat().st_size if partial.exists() else 0
                with requests.get(f'https://huggingface.co/BAAI/bge-m3/resolve/{revision}/{name}',
                                  headers={'Range': f'bytes={offset}-'} if offset else {},
                                  stream=True, timeout=(30, 120)) as response:
                    response.raise_for_status()
                    mode = 'ab' if offset and response.status_code == 206 else 'wb'
                    print('Downloading:', name, 'attempt', attempt+1, flush=True)
                    with partial.open(mode) as stream:
                        for block in response.iter_content(1024*1024):
                            stream.write(block)
                partial.replace(target)
                break
            except requests.RequestException:
                if attempt == 4:
                    raise
                time.sleep(2)
    hashes = {}
    for name in files:
        digest = hashlib.sha256()
        with (TARGET/name).open('rb') as stream:
            for block in iter(lambda: stream.read(1024*1024), b''):
                digest.update(block)
        hashes[name] = digest.hexdigest()
    # Published LFS object digest at the pinned revision used by this setup.
    metadata = requests.get(f'https://huggingface.co/api/models/BAAI/bge-m3/revision/{revision}?blobs=true', timeout=60)
    metadata.raise_for_status()
    expected = next(f['lfs']['sha256'] for f in metadata.json()['siblings'] if f['rfilename'] == 'pytorch_model.bin')
    if hashes['pytorch_model.bin'] != expected:
        raise RuntimeError('Official model SHA256 mismatch; do not load this download')
    (TARGET/'files.sha256.json').write_text(json.dumps(hashes, indent=2), encoding='utf-8')
    print('Model ready:', TARGET, revision, flush=True)


if __name__ == '__main__':
    main()
