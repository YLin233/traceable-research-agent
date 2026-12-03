"""Immutable, checksummed policy bundle for benchmark source independence."""
import hashlib
import json
from pathlib import Path

from .fingerprints import FingerprintIndex, TOKENIZER_VERSION
from .provenance import match_channel

class SourcePolicyError(ValueError):
    pass

def checked_text(root, entry):
    path = (root / entry['path']).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise SourcePolicyError('Missing or out-of-bundle evidence/reference file')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != entry['sha256']:
        raise SourcePolicyError('Evidence/reference checksum mismatch')
    return raw.decode('utf-8')

class SourcePolicyV2:
    def __init__(self, bundle_path, *, engine='v2-c', benchmark='deepresearch_bench_i'):
        try:
            path = Path(bundle_path).resolve()
            raw = path.read_bytes()
            self.bundle_hash = hashlib.sha256(raw).hexdigest()
            data = json.loads(raw)
            if data['schema_version'] != 1 or data['tokenizer_version'] != TOKENIZER_VERSION:
                raise SourcePolicyError('Unsupported policy/index format')
            if data['benchmark_id'] != benchmark or engine not in ('v2-b', 'v2-c'):
                raise SourcePolicyError('Policy benchmark or engine mismatch')
            self.version, self.benchmark, self.engine = data['policy_version'], benchmark, engine
            self.channels = data['channels']
            for channel in self.channels:
                if channel['status'] != 'verified':
                    raise SourcePolicyError('Unverified channel cannot be executed')
                evidence = checked_text(path.parent, channel['evidence'])
                if channel['evidence']['excerpt'] not in evidence:
                    raise SourcePolicyError('Channel evidence excerpt missing')
                if not channel['directory'] or not channel['refs'] or not channel['repository']:
                    raise SourcePolicyError('Incomplete channel rule')
            params = data['parameters']
            if params['k'] not in (5, 9) or not 0 < params['threshold'] <= 1 or not 20 <= params['min_shared'] <= params['window']:
                raise SourcePolicyError('Invalid overlap parameters')
            refs = {}
            for entry in data['references']:
                if entry['benchmark_id'] != benchmark or entry['id'] in refs:
                    raise SourcePolicyError('Reference scope/id invalid')
                refs[entry['id']] = checked_text(path.parent, entry)
            if engine == 'v2-c' and not refs:
                raise SourcePolicyError('V2-C requires reference documents')
            self.index = FingerprintIndex(refs, **params) if engine == 'v2-c' else None
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise SourcePolicyError('Invalid source policy bundle: '+str(exc)) from exc

    def evaluate(self, source):
        channel = match_channel(source, self.channels, self.benchmark)
        if channel:
            return {'decision':'block', 'reason':'verified_answer_channel', 'channel_id':channel}
        if self.index:
            for key in ('raw_content', 'content', 'body'):
                body = source.get(key)
                if not isinstance(body, str) or not body:
                    continue
                if len(body) > 2_000_000:
                    return {'decision':'quarantine', 'reason':'body_exceeds_policy_budget'}
                match = self.index.compare(body)
                if match:
                    return {'decision':'quarantine', 'reason':'known_answer_overlap', **match}
        return {'decision':'allow', 'reason':'no_matching_evidence'}
