"""Deterministic exclusion of known generated benchmark answers.

This is a provenance policy, NOT a truth detector or a prompt-injection detector.
Rules are deliberately narrow; ordinary GitHub repositories and papers remain
usable. See docs/source-policy.zh-CN.md for evidence, scope, and configuration.
"""

import hashlib
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit, urlunsplit

POLICY_VERSION = "known-answers-v1"
MODES = ("enforce", "audit", "off")
logger = logging.getLogger(__name__)

# Verified from the saved case-80 source, not from a benchmark reference answer.
# Require BOTH passages, so a title, a citation, or a topic mention is not enough.
CASE80_PASSAGES = (
    "Shoujo manga consumption significantly influences the pronoun use and "
    "sentence-ending particle choices of queer Japanese young adults by providing "
    "a culturally legitimized repertoire for gender-nonconforming speech",
    "The linguistic convergence between shoujo manga and queer speech is "
    "fundamentally asymmetrical, centering on feminine-assigned speakers adopting "
    "masculine-coded forms rather than reciprocal gender-fluidity",
)


def normalize_text(text):
    # Strip formatting, case and whitespace differences; no semantic matching.
    return "".join(c for c in unicodedata.normalize("NFKC", str(text)).casefold()
                   if c.isalnum())


_CASE80_NORMALIZED = tuple(normalize_text(p) for p in CASE80_PASSAGES)


def _url_parts(url):
    try:
        parts = urlsplit(str(url).strip())
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return None
        # Decode escaped path components without matching query/fragment text.
        path = unquote(parts.path)
        return parts.hostname.lower(), path
    except ValueError:
        return None


def _safe_url(url):
    """Logs do not need credentials, signed query strings, or fragments."""
    parts = _url_parts(url)
    if not parts:
        return "[non-http source]"
    return urlunsplit(("https", parts[0], parts[1], "", ""))


def validate_source_policy_config(cfg):
    mode = getattr(cfg, "source_policy", "enforce")
    if mode not in MODES:
        raise ValueError(f"SOURCE_POLICY must be one of {MODES}, got {mode!r}")
    prefixes = getattr(cfg, "source_blocked_url_prefixes", [])
    if not isinstance(prefixes, list) or any(
        not isinstance(p, str) or _url_parts(p) is None for p in prefixes
    ):
        raise ValueError("SOURCE_BLOCKED_URL_PREFIXES must be a list of HTTP(S) URL prefixes")
    engine = getattr(cfg, "source_policy_engine", "v1")
    if engine not in ("v1", "v2-b", "v2-c"):
        raise ValueError("SOURCE_POLICY_ENGINE must be v1, v2-b or v2-c")
    if engine != "v1" and mode != "off":
        if getattr(cfg, "source_policy_profile", "") != "benchmark_independence":
            raise ValueError("V2 requires explicit benchmark_independence profile")
        if not getattr(cfg, "source_policy_bundle", "") or not getattr(cfg, "source_policy_benchmark", ""):
            raise ValueError("V2 requires a bundle and target benchmark")
    return mode, prefixes


def source_rejection_reason(source, blocked_prefixes=()):
    """Return a stable rule id, or None. Does not mutate the source."""
    # Some retrievers use href, others use url; inspect both if they disagree.
    for url in (source.get("url"), source.get("href")):
        parts = _url_parts(url)
        if not parts:
            continue
        host, path = parts
        lower_path = path.casefold()
        # GitHub HTML, raw routes, branch/tag/commit refs and raw host variants.
        if host in ("github.com", "www.github.com", "raw.githubusercontent.com"):
            repo = "/adlik/zte-nebula-deepresearch/"
            tail = lower_path[len(repo):] if lower_path.startswith(repo) else ""
            if host == "raw.githubusercontent.com":
                is_report = bool(re.fullmatch(r".+/reports/80\.md/?", tail))
            else:
                is_report = bool(re.fullmatch(r"(?:blob|raw)/.+/reports/80\.md/?", tail))
            if is_report:
                return "known_generated_report_case80_url"
        for prefix in blocked_prefixes:
            prefix_host, prefix_path = _url_parts(prefix)
            base = prefix_path.rstrip("/")
            if host == prefix_host and (path == base or path.startswith(base + "/")):
                return "configured_url_prefix"

    # Do not use a URL mentioned in article text as evidence against that article.
    # Snippets may be checked too, but must contain both distinctive passages.
    for key in ("raw_content", "content", "body"):
        text = source.get(key)
        if isinstance(text, str) and text:
            normalized = normalize_text(text)
            if all(p in normalized for p in _CASE80_NORMALIZED):
                return "known_generated_report_case80_content"
    return None


async def _filter_sources_v1(researcher, sources, *, stage):
    """Filter page/result dictionaries and expose auditable rejection events.

    Emit even when verbose=False. Off is an explicit rollback; audit observes
    without removing anything. A broken UI connection cannot undo a decision.
    """
    mode, prefixes = validate_source_policy_config(researcher.cfg)
    if mode == "off":
        return sources
    kept = []
    for source in sources:
        reason = source_rejection_reason(source, prefixes)
        if reason is None:
            kept.append(source)
            continue
        text = source.get("raw_content") or source.get("content") or source.get("body") or ""
        event = {
            "at": datetime.now(timezone.utc).isoformat(),
            "policy_version": POLICY_VERSION,
            "mode": mode,
            "action": "blocked" if mode == "enforce" else "would_block",
            "stage": stage,
            "reason": reason,
            "url": _safe_url(source.get("url") or source.get("href")),
            "content_sha256": hashlib.sha256(str(text).encode("utf-8")).hexdigest() if text else None,
        }
        if not hasattr(researcher, "source_policy_events"):
            researcher.source_policy_events = []
        researcher.source_policy_events.append(event)
        logger.info("source_policy %s", json.dumps(event, ensure_ascii=False))
        from ..actions.utils import stream_output
        action = "已排除" if mode == "enforce" else "仅记录，未排除"
        try:
            await stream_output(
                "logs", "source_policy",
                f"来源检查：{action}已知答案来源（{stage} / {reason}）：{event['url']}",
                getattr(researcher, "websocket", None), metadata=event,
            )
        except Exception:
            logger.warning("Source-policy UI notification failed; decision retained")
        if mode == "audit":
            kept.append(source)
    return kept


async def filter_sources(researcher, sources, *, stage):
    mode, prefixes = validate_source_policy_config(researcher.cfg)
    engine = getattr(researcher.cfg, "source_policy_engine", "v1")
    if engine == "v1" or mode == "off":
        return await _filter_sources_v1(researcher, sources, stage=stage)

    from ..sources.decision import SourcePolicyV2, SourcePolicyError
    from ..actions.utils import stream_output
    from collections import OrderedDict
    from time import perf_counter

    signature = (engine, researcher.cfg.source_policy_bundle, researcher.cfg.source_policy_benchmark)
    if getattr(researcher, "_source_policy_signature", None) != signature:
        researcher._source_policy_signature = signature
        researcher._source_policy_cache = OrderedDict()
        try:
            researcher._source_policy_v2 = SourcePolicyV2(signature[1], engine=engine, benchmark=signature[2])
            researcher._source_policy_load_error = False
        except SourcePolicyError:
            researcher._source_policy_v2 = None
            researcher._source_policy_load_error = True
    policy = researcher._source_policy_v2
    kept = []
    if not hasattr(researcher, "source_policy_events"):
        researcher.source_policy_events = []
    for source in sources:
        started = perf_counter()
        cache_key = hashlib.sha256(json.dumps(source, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')).hexdigest()
        try:
            if researcher._source_policy_load_error:
                raise SourcePolicyError('Bundle unavailable')
            cached = researcher._source_policy_cache.get(cache_key)
            if cached is None:
                # Keep V1 rules as regression rules within the same DRB scope.
                reason = source_rejection_reason(source, prefixes) if signature[2] == 'deepresearch_bench_i' else None
                cached = {'decision':'block', 'reason':reason} if reason else policy.evaluate(source)
                researcher._source_policy_cache[cache_key] = cached
                if len(researcher._source_policy_cache) > 256:
                    researcher._source_policy_cache.popitem(last=False)
            decision = dict(cached)
        except Exception:
            # Never turn an index failure into silent allow, even when callers
            # catch broad exceptions. The writer also checks this run flag.
            researcher.source_policy_failed = True
            decision = {'decision':'quarantine', 'reason':'source_policy_error'}
        excluded = decision['decision'] != 'allow'
        text = source.get('raw_content') or source.get('content') or source.get('body') or ''
        event = {
            'at': datetime.now(timezone.utc).isoformat(),
            'policy_version': policy.version if policy else 'v2-invalid',
            'bundle_sha256': policy.bundle_hash if policy else None,
            'engine':engine, 'mode':mode, 'stage':stage, **decision,
            'action': ('blocked' if mode == 'enforce' else 'would_block') if excluded else 'allowed',
            'effective_action':'exclude_from_context' if excluded and mode == 'enforce' else 'keep',
            'url':_safe_url(source.get('url') or source.get('href')),
            'final_url':_safe_url(source.get('final_url')) if source.get('final_url') else None,
            'content_sha256':hashlib.sha256(str(text).encode('utf-8')).hexdigest() if text else None,
            'elapsed_ms':round((perf_counter()-started)*1000, 3),
        }
        researcher.source_policy_events.append(event)
        if excluded:
            # Private review store, never returned as research_sources/context.
            if not hasattr(researcher, '_source_policy_quarantine'):
                researcher._source_policy_quarantine = {}
            researcher._source_policy_quarantine[cache_key] = dict(source)
            logger.info('source_policy %s', json.dumps(event, ensure_ascii=False))
            try:
                await stream_output('logs', 'source_policy',
                    f"来源检查：{event['effective_action']} / {decision['reason']} / {event['url']}",
                    getattr(researcher, 'websocket', None), metadata=event)
            except Exception:
                logger.warning('Source-policy UI notification failed; decision retained')
        if not excluded or mode == 'audit':
            kept.append(source)
    return kept
