"""Task-level output requirements. No network, model calls or code execution.

This deliberately supports a small, documented grammar rather than claiming to
understand every natural-language instruction. Source content is never parsed
as user instructions.
"""
import ast
import re
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit, urlunsplit


URL = re.compile(r"https?://[^\s<>\[\]\"'\)]+")
FENCE = re.compile(r'^(`{3,}|~{3,})([^\n]*)\n(.*?)^\1\s*$', re.M | re.S)
HAN = re.compile(r'[\u3400-\u9fff]')
# Explicitly maintained registry, not a guess based on a search-result title.
OFFICIAL_DOCS = {'python': ('docs.python.org',), 'postgresql': ('www.postgresql.org',),
                 'react': ('react.dev',)}

REFERENCE_GUIDANCE = (
    'Preserve source titles, author names and organization names in their original language as supplied '
    'by the evidence; do not translate bibliographic metadata to match the prose language. '
    'A Chinese source title may remain Chinese. Do not invent an English title for a Chinese page. '
    'Use the actual source title as the link label, never placeholders such as "url website". '
    'Include publication dates only when explicitly supported by source metadata; the current year, '
    'access date and copyright year are not publication dates. If metadata is unavailable, omit it '
    'and use a descriptive link grounded in the evidence.'
)


def report_body(report):
    """Exclude a final bibliography from prose-language checks, not length checks."""
    return re.split(r'^#{1,6}\s*(?:参考文献|参考资料|参考来源|引用|References|Sources|Bibliography)\s*[:：]?\s*$',
                    report, maxsplit=1, flags=re.M | re.I)[0]


@dataclass(frozen=True)
class ReportContract:
    language: str
    max_length: int | None = None
    length_unit: str = 'characters'
    allowed_hosts: tuple[str, ...] = ()
    official_requested: bool = False
    python_example: bool = False
    active: bool = False

    def as_dict(self):
        return asdict(self)

    def instructions(self):
        parts = [f'Write the explanatory prose in {self.language}. Keep code identifiers unchanged.']
        parts.append(REFERENCE_GUIDANCE)
        if self.max_length:
            parts.append(f'Hard maximum: {self.max_length} {self.length_unit} in the entire report, '
                         'including title, code, and reference labels. URL destinations and Markdown '
                         f'formatting are excluded. For a multi-part explanation, aim for roughly '
                         f'{int(self.max_length * .80)}–{int(self.max_length * .95)} {self.length_unit} '
                         'when supported by the evidence. This is a soft target, not a minimum: '
                         'honor explicit requests for brevity and never pad or invent facts. '
                         'Use the space to answer every requested part, explain relationships and '
                         'causal reasoning, and include relevant caveats rather than merely listing definitions.')
        if self.allowed_hosts:
            parts.append('Cite only these exact source hosts: ' + ', '.join(self.allowed_hosts) +
                         '. Include an in-text source link in the explanatory body. Use only URLs '
                         'present in the evidence. Never rewrite a mirror URL into an official URL.')
        if self.official_requested and not self.allowed_hosts:
            parts.append('Official source identity has not been configured; do not claim it is verified.')
        if self.python_example:
            parts.append('Include a complete syntactically valid example in a fenced python code block. '
                         'Explain expected output. Syntax validation does not verify runtime semantics.')
        return '\n'.join(parts)


def resolve_contract(query, default_language='english'):
    query = str(query or '')
    # Last explicit language instruction wins; otherwise use query language.
    explicit = list(re.finditer(r'(?:用|使用|以)\s*(中文|英文|英语)|(?:in|answer in|write in)\s+(Chinese|English)', query, re.I))
    if explicit:
        value = (explicit[-1].group(1) or explicit[-1].group(2)).lower()
        language = 'chinese' if value in ('中文', 'chinese') else 'english'
    else:
        language = 'chinese' if len(HAN.findall(query)) >= 4 else default_language
    limits = []
    for pattern in (r'(?:不超过|最多|至多|控制在|限制在)\s*(\d+)\s*(字|词|words?|characters?)',
                    r'(\d+)\s*(字|词|words?|characters?)\s*(?:以内|以下)',
                    r'(?:at most|no more than|under|within)\s+(\d+)\s+(words?|characters?)'):
        limits.extend(re.findall(pattern, query, re.I))
    maximum, unit = (None, 'characters')
    if limits:
        number, raw_unit = min(limits, key=lambda x: int(x[0]))
        maximum = max(1, int(number))
        unit = 'words' if raw_unit.lower().startswith('word') or raw_unit == '词' else 'characters'
    official = bool(re.search(r'官方(?:文档|资料|来源|网站)|official\s+(?:docs?|documentation|sources?|website)', query, re.I))
    hosts = []
    if official:
        for name, domains in OFFICIAL_DOCS.items():
            if re.search(r'(?<![a-z0-9_])' + name + r'(?![a-z0-9_])', query, re.I):
                hosts.extend(domains)
    # Generic explicit restriction: only cite docs.example.org / 仅引用 docs.example.org.
    for match in re.finditer(r'(?:仅引用|仅使用|只引用|只使用|only cite|only use)\s*(?:https?://)?([a-z0-9.-]+\.[a-z]{2,})(?=[\s/，。；,;]|$)', query, re.I):
        hosts.append(match.group(1).lower())
    python_example = bool(re.search(r'(?<![a-z0-9_])python(?![a-z0-9_])|asyncio', query, re.I) and
                          re.search(r'示例|例子|代码|example|code', query, re.I))
    return ReportContract(language, maximum, unit, tuple(sorted(set(hosts))), official,
                          python_example, bool(explicit or len(HAN.findall(query)) >= 4 or limits or hosts or official or python_example))


def allowed_url(url, hosts):
    try:
        parsed = urlsplit(str(url))
        return (parsed.scheme in ('http', 'https') and not parsed.username and not parsed.password
                and parsed.hostname in hosts and parsed.port in (None, 80, 443))
    except ValueError:
        return False


def urls(text):
    return {u.rstrip('.,;，。；') for u in URL.findall(str(text))}


def base_url(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, p.query, ''))


def visible_text(report):
    text = re.sub(r'!?\[([^\]]*)\]\([^\n]*?\)', r'\1', report)
    text = URL.sub('', text)
    text = re.sub(r'^\s*\[[^\]]+\]:.*$', '', text, flags=re.M)
    text = re.sub(r'^\s*(?:`{3,}|~{3,})[^\n]*$', '', text, flags=re.M)
    return re.sub(r'[#*`_>|]', '', text)


def validate_report(report, contract, context, *, language_sample=None):
    errors = []
    if not isinstance(report, str) or not report.strip():
        return {'passed': False, 'errors': ['empty_report'], 'length': 0}
    visible = visible_text(report)
    count = (len(re.findall(r'[\u3400-\u9fff]|[\w]+', visible)) if contract.length_unit == 'words'
             else len(re.sub(r'\s', '', visible)))
    if contract.max_length and count > contract.max_length:
        errors.append('length_exceeded')
    prose = visible_text(FENCE.sub('', report_body(report if language_sample is None else language_sample)))
    han, latin = len(HAN.findall(prose)), len(re.findall(r'[a-zA-Z]', prose))
    if contract.language.lower() in ('chinese', 'zh', '中文') and (not han or han / max(1, han + latin) < .2):
        errors.append('language_mismatch')
    if contract.language.lower() in ('english', 'en') and han / max(1, han + latin) > .2:
        errors.append('language_mismatch')
    blocks = list(FENCE.finditer(report))
    if len(re.findall(r'^\s*(?:`{3,}|~{3,})', report, re.M)) != len(blocks) * 2:
        errors.append('unclosed_code_fence')
    python_blocks = [b.group(3) for b in blocks if b.group(2).strip().lower() in ('python', 'py', 'python3')]
    if contract.python_example and not python_blocks:
        errors.append('missing_python_example')
    for block in python_blocks:
        try:
            ast.parse(block)
        except (SyntaxError, ValueError):
            errors.append('python_syntax_error')
    if contract.official_requested and not contract.allowed_hosts:
        errors.append('official_hosts_unresolved')
    if contract.allowed_hosts:
        cited = urls(FENCE.sub('', report))
        if not cited:
            errors.append('missing_citation')
        if any(not allowed_url(url, contract.allowed_hosts) for url in cited):
            errors.append('non_allowed_citation')
        evidence = {base_url(u) for u in urls(context) if allowed_url(u, contract.allowed_hosts)}
        if not evidence:
            errors.append('no_official_evidence')
        if any(base_url(u) not in evidence for u in cited):
            errors.append('citation_not_in_context')
        body = report_body(report)
        # Reference definitions alone are not in-text citations.
        body = re.sub(r'^\s*\[[^\]]+\]:.*$', '', body, flags=re.M)
        if not any(allowed_url(u, contract.allowed_hosts) for u in urls(FENCE.sub('', body))):
            errors.append('missing_body_citation')
    return {'passed': not errors, 'errors': list(dict.fromkeys(errors)), 'length': count,
            'length_unit': contract.length_unit, 'python_blocks_checked': len(python_blocks),
            'code_executed': False}
