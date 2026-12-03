"""Portable, single-worker entry point for the local RAG application."""
import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--api-only', action='store_true')
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error('port must be between 1 and 65535')
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=False)
    config_path = ROOT / 'config.deepseek.rag.json'
    config = json.loads(config_path.read_text(encoding='utf-8'))
    os.environ['CONFIG_PATH'] = str(config_path)
    for name in ('FAST_LLM', 'SMART_LLM', 'STRATEGIC_LLM', 'CONTEXT_FILTER'):
        os.environ.setdefault(name, config[name])
    os.environ.setdefault('LLM_KWARGS', json.dumps(config['LLM_KWARGS']))
    for name, fallback in (('RAG_MODEL_PATH', ROOT / 'models/bge-m3'),
                           ('RAG_DATA_PATH', ROOT / 'data/knowledge')):
        os.environ[name] = str(Path(os.environ.get(name) or fallback).resolve())
    for name, value in {'SOURCE_POLICY': 'enforce', 'SOURCE_POLICY_ENGINE': 'v1',
                        'SOURCE_POLICY_PROFILE': 'general', 'TOKENIZERS_PARALLELISM': 'false',
                        'LANGCHAIN_TRACING_V2': 'false', 'LANGSMITH_TRACING': 'false'}.items():
        os.environ.setdefault(name, value)
    os.environ['SERVE_FRONTEND'] = str(not args.api_only).lower()
    if not os.environ.get('DEEPSEEK_API_KEY'):
        parser.exit(2, 'Missing DEEPSEEK_API_KEY. Copy .env.example to .env and configure it locally.\n')
    if not (Path(os.environ['RAG_MODEL_PATH']) / 'files.sha256.json').is_file():
        parser.exit(2, 'BGE model is not ready. Run python scripts/setup_rag.py first.\n')
    import torch
    import transformers
    import qdrant_client
    if args.check_only:
        print('Local preflight passed. No network or model-generation check was performed.')
        return
    import uvicorn
    uvicorn.run('main:app', host='127.0.0.1', port=args.port, workers=1)


if __name__ == '__main__':
    main()
