"""Turn a fetched page into clean, structured fields."""
import hashlib
import json
import re
from urllib.parse import urldefrag, urljoin, urlsplit

import trafilatura

from .config import settings

SKIP_EXT = re.compile(r"\.(jpe?g|png|gif|webp|svg|ico|pdf|zip|gz|rar|7z|mp[34]|avi|mov|webm|woff2?|ttf|css|js|xml|json)$", re.I)


def normalize_url(url: str) -> str:
    url, _ = urldefrag(url.strip())
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    port = f":{parts.port}" if parts.port and parts.port not in (80, 443) else ""
    path = parts.path or "/"
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.scheme.lower()}://{host}{port}{path}{query}"


def registrable(host: str) -> str:
    host = (host or "").lower().removeprefix("www.")
    bits = host.split(".")
    # good enough without a public-suffix list: keep 3 labels for xx.co.uk style hosts
    return ".".join(bits[-3:]) if len(bits) > 2 and len(bits[-2]) <= 3 and len(bits[-1]) == 2 else ".".join(bits[-2:])


def apply_selectors(page, selectors: dict) -> dict:
    """{"price": ".price::text", "images": "img::attr(src)[]", "body": "article"}"""
    out = {}
    for field, sel in (selectors or {}).items():
        if not isinstance(sel, str) or not sel.strip():
            continue
        many = sel.endswith("[]")
        sel = sel[:-2] if many else sel
        try:
            if "::" in sel:
                out[field] = page.css(sel).getall() if many else page.css(sel).get()
            else:
                nodes = page.css(sel)
                texts = [str(n.get_all_text(separator=" ", strip=True)) for n in nodes]
                out[field] = texts if many else (texts[0] if texts else None)
        except Exception as e:  # bad selector -> report instead of failing the page
            out[field] = None
            out.setdefault("_selector_errors", {})[field] = str(e)[:200]
    return out


def page_meta(page) -> dict:
    def first(sel):
        v = page.css(sel).get()
        return str(v).strip() if v else None

    meta = {
        "description": first('meta[name="description"]::attr(content)'),
        "canonical": first('link[rel="canonical"]::attr(href)'),
        "og_title": first('meta[property="og:title"]::attr(content)'),
        "og_image": first('meta[property="og:image"]::attr(content)'),
        "og_type": first('meta[property="og:type"]::attr(content)'),
        "published": first('meta[property="article:published_time"]::attr(content)'),
    }
    ld = []
    for raw in page.css('script[type="application/ld+json"]::text').getall()[:10]:
        try:
            ld.append(json.loads(str(raw)))
        except ValueError:
            continue
    if ld:
        meta["json_ld"] = ld
    return {k: v for k, v in meta.items() if v}


def links(page, base_url: str) -> list[str]:
    seen, out = set(), []
    for href in page.css("a::attr(href)").getall():
        href = str(href).strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        url = normalize_url(urljoin(base_url, href))
        if not url.startswith(("http://", "https://")) or SKIP_EXT.search(urlsplit(url).path):
            continue
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def to_markdown(html: str, url: str) -> str:
    md = trafilatura.extract(html, url=url, output_format="markdown", include_tables=True,
                             include_links=False, include_images=False, favor_recall=True) or ""
    return md[: settings.max_markdown_chars]


def content_hash(markdown: str, data: dict) -> str:
    h = hashlib.sha256()
    h.update(markdown.encode("utf-8", "ignore"))
    h.update(json.dumps(data, sort_keys=True, default=str).encode())
    return h.hexdigest()


def extract(res, selectors: dict) -> dict:
    page = res.page
    title = page.css("title::text").get()
    lang = page.css("html::attr(lang)").get()
    md = to_markdown(res.html, res.final_url)
    if not md:  # trafilatura found no main content: fall back to visible text
        md = str(page.get_all_text(separator="\n", strip=True))[: settings.max_markdown_chars]
    data = apply_selectors(page, selectors)
    return {
        "title": (" ".join(str(title).split())[:1000] if title else None),  # collapse the page's line breaks/indents
        "lang": (str(lang)[:20] if lang else None),
        "meta": page_meta(page),
        "markdown": md,
        "data": data,
        "links": links(page, res.final_url),
        "content_hash": content_hash(md, data),
    }
