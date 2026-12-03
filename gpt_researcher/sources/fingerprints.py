"""Exact hashed token shingles and local overlap. Scores are not probabilities."""
import hashlib
import re
import unicodedata
from collections import defaultdict

TOKENIZER_VERSION = 'nfkc-word-han-v1'
_TOKENS = re.compile(r'[\u3400-\u9fff]|[^\W_]+', re.UNICODE)
_REFERENCE_HEADER = re.compile(r'^\s*#{1,6}\s+(?:\d+[.、:]?\s*)?(references|bibliography|参考文献|参考资料)\s*[:：]?\s*$', re.I)


def tokens(text):
    # Han runs must be split before matching non-Han words.
    text = unicodedata.normalize('NFKC', text).casefold()
    text = re.sub(r'([\u3400-\u9fff])', r' \1 ', text)
    return _TOKENS.findall(text)


def body_tokens(text):
    lines = []
    for line in text.splitlines():
        if _REFERENCE_HEADER.match(line):
            continue
        # A heading or quote marker is untrusted markup, not permission to
        # hide the following text. Only drop bibliographic list entries.
        if re.match(r'^\s*\[\d+\][.: ]', line) and re.search(r'https?://|doi:', line, re.I):
            continue
        # Ignore destinations of markdown links but preserve their visible text.
        line = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', line)
        lines.append(line)
    return tokens('\n'.join(lines))


def shingles(sequence, k):
    return [hashlib.blake2b('\x1f'.join(sequence[i:i+k]).encode('utf-8'), digest_size=16).digest()
            for i in range(max(0, len(sequence)-k+1))]


class FingerprintIndex:
    def __init__(self, references, *, k=5, window=160, min_shared=50, threshold=0.65):
        self.k, self.window, self.min_shared, self.threshold = k, window, min_shared, threshold
        self.documents = {}
        self.postings = defaultdict(set)
        for ref_id, text in references.items():
            values = set(shingles(body_tokens(text), k))
            self.documents[ref_id] = values
            for value in values:
                self.postings[value].add(ref_id)

    def compare(self, text):
        sequence = body_tokens(text)
        hashed = shingles(sequence, self.k)
        candidate = set(hashed)
        if not candidate:
            return None
        candidates = set()
        for value in candidate:
            candidates.update(self.postings.get(value, ()))
        best = None
        for ref_id in sorted(candidates):
            reference = self.documents[ref_id]
            shared = candidate & reference
            if len(shared) < self.min_shared:
                continue
            local_score, local_shared, local_start = 0.0, 0, 0
            # Half-overlapping windows plus the trailing window.
            starts = set(range(0, len(hashed), max(1, self.window // 2)))
            starts.add(max(0, len(hashed)-self.window))
            for start in sorted(starts):
                window_set = set(hashed[start:start+self.window])
                overlap = len(window_set & reference)
                if overlap >= self.min_shared and overlap / len(window_set) > local_score:
                    local_score, local_shared, local_start = overlap / len(window_set), overlap, start
            metrics = {
                'candidate_coverage': len(shared)/len(candidate),
                'reference_coverage': len(shared)/len(reference),
                'jaccard': len(shared)/len(candidate | reference),
                'max_window_coverage': local_score,
                'matched_unique_shingles': len(shared), 'window_shared': local_shared,
                'window_token_start': local_start, 'token_count': len(sequence),
            }
            score = max(metrics['candidate_coverage'], local_score)
            if score >= self.threshold and (best is None or score > best['score']):
                best = {'reference_id': ref_id, 'score': score, 'metrics': metrics}
        return best
