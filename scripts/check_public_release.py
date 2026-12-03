"""Check public files or Git index blobs without displaying secret values.

This is a conservative release helper, not a complete secret/PII detector.
With --staged, the actual index blobs are scanned, not working-tree replacements.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_DIRS = {'data', 'logs', 'outputs', 'models', 'rag-models', 'rag-runtime',
                'node_modules', '.venv', 'venv', '__pycache__', '.pytest_cache',
                '实习投递材料', '个人资料', 'source_policy_data'}
PRIVATE_SUFFIXES = {'.pem', '.key', '.p12', '.pfx', '.sqlite', '.sqlite3', '.db',
                    '.whl', '.safetensors', '.pt', '.pth'}
RULES = {
    'credential_token': re.compile(r'\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{24,}|tvly-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{35})\b'),
    'private_key': re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
    'credential_in_url': re.compile(r'https?://[^\s/:@]+:[^\s/@]+@'),
    'local_user_path': re.compile(r'(?i)[A-Z]:[\\/]+Users[\\/]+[A-Za-z0-9_.-]+'),
    'jwt_like_token': re.compile(r'\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\b'),
}


def inspect(name, raw):
    path = Path(name)
    findings = []
    if (any(part in PRIVATE_DIRS for part in path.parts)
            or path.suffix.lower() in PRIVATE_SUFFIXES
            or (path.name.startswith('.env') and path.name != '.env.example')
            or path.name in {'credentials.json', 'secrets.json'}
            or re.search(r'\.(?:db|sqlite3?)-(?:wal|shm|journal)$', path.name)):
        findings.append({'file': name, 'rule': 'private_path'})
    if len(raw) > 50 * 1024 * 1024:
        findings.append({'file': name, 'rule': 'large_file_review_required'})
    # Raw tokens may occur in otherwise binary content, so scan a decoded view too.
    text = raw.decode('utf-8', errors='replace')
    for line_no, line in enumerate(text.splitlines(), 1):
        for rule, pattern in RULES.items():
            matches = list(pattern.finditer(line))
            # This exact synthetic URL is used to test log redaction, not a credential.
            if rule == 'credential_in_url' and name.replace('\\', '/') == 'tests/test_source_policy.py':
                synthetic_url = 'https://' + 'user:password@'
                matches = [match for match in matches if match.group() != synthetic_url]
            if matches:
                findings.append({'file': name, 'line': line_no, 'rule': rule})
    return findings


def inputs(staged):
    if staged:
        if not (ROOT / '.git').exists():
            raise RuntimeError('--staged requires a Git repository in this directory')
        records = subprocess.check_output(['git', 'ls-files', '--stage', '-z'], cwd=ROOT)
        for record in records.split(b'\0'):
            if not record:
                continue
            metadata, encoded_name = record.split(b'\t', 1)
            mode, oid, stage = metadata.split()
            name = encoded_name.decode('utf-8')
            if stage != b'0' or mode not in {b'100644', b'100755'}:
                raise RuntimeError('Unmerged index, submodule or symbolic link requires review: '+name)
            yield name, subprocess.check_output(['git', 'cat-file', 'blob', oid.decode()], cwd=ROOT)
    elif (ROOT / '.git').exists():
        names = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'], cwd=ROOT).decode('utf-8').split('\0')
        for name in sorted(set(filter(None, names))):
            path = ROOT / name
            if path.is_symlink():
                raise RuntimeError('Symbolic link requires review: '+name)
            if path.is_file():
                yield name, path.read_bytes()
    else:
        for path in sorted(ROOT.rglob('*')):
            rel = path.relative_to(ROOT)
            if '.git' in rel.parts:
                continue
            if path.is_symlink():
                raise RuntimeError('Symbolic link requires review: '+rel.as_posix())
            if path.is_file():
                yield rel.as_posix(), path.read_bytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--staged', action='store_true')
    args = parser.parse_args()
    findings = []
    count = 0
    try:
        for name, raw in inputs(args.staged):
            count += 1
            findings.extend(inspect(name, raw))
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(json.dumps({'status': 'error', 'message': str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({'status': 'review_required' if findings else 'passed',
                      'scope': 'git_index' if args.staged else 'public_files',
                      'files_scanned': count, 'findings': findings}, ensure_ascii=False, indent=2))
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
