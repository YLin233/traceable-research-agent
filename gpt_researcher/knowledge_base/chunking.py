"""Preserve page, section and character offsets; bounded tokenizer windows."""
import hashlib
import re
from pathlib import Path

CHUNKER_VERSION = 'token400-overlap60-v2'


def parse_file(path):
    path = Path(path)
    if path.suffix.lower() == '.pdf':
        import pymupdf
        with pymupdf.open(path) as pdf:
            if pdf.needs_pass:
                raise ValueError('不支持加密 PDF，请先解密。')
            pages = [(i+1, page.get_text('text')) for i, page in enumerate(pdf)]
        if not any(text.strip() for _, text in pages):
            raise ValueError('PDF 没有可读取的文本层；扫描件需要先 OCR。')
        return pages
    raw = path.read_bytes()
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            text = raw.decode('gb18030')
        except UnicodeDecodeError as exc:
            raise ValueError('文本编码不支持，请转换为 UTF-8。') from exc
    if '\x00' in text or not text.strip():
        raise ValueError('文件为空或不是可读取的文本。')
    return [(None, text)]


def chunks(pages, tokenizer, size=400, overlap=60):
    rows = []
    for page, text in pages:
        offsets = tokenizer(text, add_special_tokens=False, return_offsets_mapping=True)['offset_mapping']
        pos = 0
        while pos < len(offsets):
            stop = min(pos + size, len(offsets))
            begin, end = offsets[pos][0], offsets[stop-1][1]
            # Prefer a paragraph boundary near the end when it does not split a
            # fenced code block. Very long blocks retain continuation metadata.
            boundary = text.rfind('\n\n', begin, end)
            prefix = text[:boundary] if boundary >= 0 else ''
            if stop < len(offsets) and boundary > begin + (end-begin)*.65 and prefix.count('```') % 2 == 0:
                while stop > pos+1 and offsets[stop-1][1] > boundary:
                    stop -= 1
                end = offsets[stop-1][1]
            headings = re.findall(r'^#{1,6}\s+(.+)$', text[:begin+1], re.M)
            content = text[begin:end]
            if content.strip():
                rows.append({'text': content, 'page': page, 'section': headings[-1] if headings else '',
                             'char_start': begin, 'char_end': end,
                             'continuation': text[:begin].count('```') % 2 == 1,
                             'content_hash': hashlib.sha256(content.encode()).hexdigest()})
            if stop == len(offsets):
                break
            pos = max(pos+1, stop-overlap)
    return rows
