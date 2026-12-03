"""Match verified GitHub artifact channels without blocking whole hosts."""
import re
from urllib.parse import unquote, urlsplit


def github_identity(url, refs):
    try:
        parsed = urlsplit(str(url))
        if parsed.scheme not in ('http', 'https'):
            return None
        host = (parsed.hostname or '').lower()
        segments = unquote(parsed.path).strip('/').split('/')
        if any(s in ('.', '..', '') for s in segments):
            return None
        if host in ('github.com', 'www.github.com'):
            if len(segments) < 5 or segments[2] not in ('blob', 'raw'):
                return None
            repo, tail = '/'.join(segments[:2]).lower(), '/'.join(segments[3:])
        elif host == 'raw.githubusercontent.com':
            if len(segments) < 4:
                return None
            repo, tail = '/'.join(segments[:2]).lower(), '/'.join(segments[2:])
        else:
            return None
        # Slash-containing refs are ambiguous: only explicitly declared refs
        # (longest first), or full commit ids, are parsed. Never guess a ref.
        choices = sorted(set(refs), key=len, reverse=True)
        if re.match(r'^[0-9a-fA-F]{40}/', tail):
            choices.insert(0, tail.split('/')[0])
        for ref in choices:
            if tail.startswith(ref + '/'):
                return repo, tail[len(ref) + 1:]
    except ValueError:
        pass
    return None


def match_channel(source, channels, benchmark):
    for channel in channels:
        if channel['status'] != 'verified' or channel['benchmark_id'] != benchmark:
            continue
        for field in ('url', 'href', 'final_url'):
            identity = github_identity(source.get(field), channel['refs'])
            if identity is None or identity[0] != channel['repository'].lower():
                continue
            path = identity[1]
            if path.startswith(channel['directory'].rstrip('/') + '/'):
                filename = path[len(channel['directory'].rstrip('/')) + 1:]
                if re.fullmatch(r'[0-9]+\.md', filename):
                    return channel['channel_id']
    return None
