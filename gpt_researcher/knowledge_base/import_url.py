"""Controlled official documentation imports; arbitrary URL fetching is excluded."""
from urllib.parse import urljoin, urlsplit
import hashlib
import requests
from bs4 import BeautifulSoup
from ..utils.report_contract import OFFICIAL_DOCS, allowed_url


def import_official(service, kb, url):
    hosts = tuple(h for group in OFFICIAL_DOCS.values() for h in group)
    original = url
    for _ in range(4):
        if not allowed_url(url, hosts) or urlsplit(url).scheme != 'https':
            raise ValueError('仅支持登记的官方文档 HTTPS 域名，跳转也必须属于登记域名')
        with requests.get(url, timeout=(10, 30), allow_redirects=False, stream=True) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, response.headers.get('Location', ''))
                continue
            response.raise_for_status()
            data = bytearray()
            for part in response.iter_content(65536):
                data.extend(part)
                if len(data) > 5*1024*1024:
                    raise ValueError('官方文档页面超过5MB，请选择具体章节')
            if 'html' not in response.headers.get('Content-Type', ''):
                raise ValueError('官方 URL 导入当前仅支持 HTML 文档页')
            html = bytes(data).decode(response.encoding if response.encoding and response.encoding != 'ISO-8859-1' else 'utf-8', errors='replace')
        soup = BeautifulSoup(html, 'html.parser')
        title = soup.title.get_text(' ', strip=True) if soup.title else urlsplit(url).path
        for tag in soup(['script', 'style', 'nav', 'header', 'footer']):
            tag.decompose()
        article = soup.find('main') or soup.find('article') or soup
        text = '# ' + title + '\n\n' + article.get_text('\n', strip=True)
        content = text.encode('utf-8')
        key = hashlib.sha256(original.encode()).hexdigest()[:16]
        raw_hash = hashlib.sha256(data).hexdigest()
        # Retain exact fetched bytes separately from the searchable text snapshot.
        (service.files / (raw_hash + '.html')).write_bytes(data)
        return service.upload(kb, f'official-{key}.md', content, provenance={
            'source_type': 'official_snapshot', 'provenance_status': 'verified_fetch',
            'origin_url': original, 'final_url': url, 'source_title': title,
            'raw_snapshot_sha256': raw_hash})
    raise ValueError('重定向次数过多')
