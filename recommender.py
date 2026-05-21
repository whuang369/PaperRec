"""
Recommendation engine.

Strategy:
  1. Pull recent papers from arXiv in the user's chosen categories.
  2. Optionally pull Google Scholar results for each of the user's keywords
     (best-effort; Scholar has no official API and may rate-limit).
  3. Drop any candidate already in the user's database.
  4. Build a "user profile" vector from:
        - the user's free-text prompt
        - the user's comma-separated keywords (counted twice)
        - titles+abstracts of papers the user has marked read / rated >=4
  5. Score candidates by cosine similarity (TF-IDF) to that profile and
     return the top N.

All third-party imports are guarded so the module still loads if a
network library is missing — the caller will just get fewer results.
"""

from __future__ import annotations

import re
import logging
from datetime import datetime, timedelta
from typing import Iterable

log = logging.getLogger("recommender")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


# ---------- arXiv ----------

_arxiv_client = None  # lazy module-level singleton


def _arxiv_lib():
    try:
        import arxiv  # type: ignore
        return arxiv
    except ImportError:
        log.warning("`arxiv` library not installed — arXiv recommendations disabled.")
        return None


def _get_arxiv_client():
    """One Client shared across all calls so the 3s rate-limit is honored
    process-wide and we don't burn time re-creating sessions."""
    global _arxiv_client
    if _arxiv_client is None:
        arxiv = _arxiv_lib()
        if not arxiv:
            return None
        # num_retries=2 caps worst-case wait at ~3 attempts * (~5s + 3s sleep) ≈ 24s
        # instead of the default 4 attempts which could block 40-60s.
        _arxiv_client = arxiv.Client(page_size=100, delay_seconds=3.0, num_retries=2)
    return _arxiv_client


class ArxivFetchError(Exception):
    """Raised when arXiv is reachable but the request fails (rate-limit, 5xx, etc.)."""


# Atom XML namespaces used by the arXiv API.
_ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
# Polite identifier so arXiv can contact us if we misbehave; also looks
# nothing like the `arxiv` PyPI library's UA, which has been observed
# getting aggressively rate-limited.
_HTTP_HEADERS = {
    "User-Agent": "PaperRec/1.0 (+local research assistant; mailto:user@example.com)",
    "Accept": "application/atom+xml, application/xml, */*",
}


def _parse_arxiv_atom(xml_text: str) -> dict | None:
    """Parse a single-entry arXiv Atom response into our paper dict shape."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml_text)
    entry = root.find("atom:entry", _ATOM_NS)
    if entry is None:
        return None
    # Some malformed/empty responses include an entry with only an error
    # message and no <id>. Treat that as "not found".
    entry_id_el = entry.find("atom:id", _ATOM_NS)
    if entry_id_el is None or not (entry_id_el.text or "").strip():
        return None
    entry_id = entry_id_el.text.strip()

    title = (entry.findtext("atom:title", default="", namespaces=_ATOM_NS) or "").strip().replace("\n", " ")
    summary = (entry.findtext("atom:summary", default="", namespaces=_ATOM_NS) or "").strip().replace("\n", " ")
    published = (entry.findtext("atom:published", default="", namespaces=_ATOM_NS) or "").strip()[:10]
    authors = [
        (a.findtext("atom:name", default="", namespaces=_ATOM_NS) or "").strip()
        for a in entry.findall("atom:author", _ATOM_NS)
    ]
    categories = [
        c.attrib.get("term", "") for c in entry.findall("atom:category", _ATOM_NS) if c.attrib.get("term")
    ]
    pdf_url = ""
    for link in entry.findall("atom:link", _ATOM_NS):
        if link.attrib.get("type") == "application/pdf" or link.attrib.get("title") == "pdf":
            pdf_url = link.attrib.get("href", "")
            break

    # Strip version suffix from the id for stable de-duplication.
    short_id = entry_id.rsplit("/", 1)[-1].split("v")[0]
    return {
        "arxiv_id": short_id,
        "title": title,
        "authors": ", ".join(a for a in authors if a),
        "abstract": summary,
        "url": entry_id.replace("http://", "https://"),
        "pdf_url": pdf_url,
        "categories": ",".join(categories),
        "published_date": published,
        "source": "arxiv",
    }


def _fetch_arxiv_direct(arxiv_id: str, timeout: float = 5.0) -> dict | None:
    """Hit the arXiv API directly. Fast path: no library retries, no 3s sleeps.

    Returns the parsed paper on success, None when arXiv says the id is unknown,
    and raises ArxivFetchError on any transient/network problem so the caller
    can fall back to another source.
    """
    import requests
    url = "https://export.arxiv.org/api/query"
    try:
        r = requests.get(
            url,
            params={"id_list": arxiv_id},
            headers=_HTTP_HEADERS,
            timeout=timeout,
        )
    except requests.Timeout:
        raise ArxivFetchError(f"arXiv API timed out after {timeout:.0f}s")
    except requests.RequestException as e:
        raise ArxivFetchError(f"arXiv API request failed: {e}")
    if r.status_code == 429:
        raise ArxivFetchError("arXiv API is rate-limiting (HTTP 429)")
    if r.status_code >= 500:
        raise ArxivFetchError(f"arXiv API server error (HTTP {r.status_code})")
    if r.status_code != 200:
        raise ArxivFetchError(f"arXiv API returned HTTP {r.status_code}")
    try:
        return _parse_arxiv_atom(r.text)
    except Exception as e:
        raise ArxivFetchError(f"could not parse arXiv API response: {e}")


def _fetch_arxiv_html(arxiv_id: str, timeout: float = 6.0) -> dict | None:
    """Scrape the arXiv abstract HTML page.

    Served by a different backend than the Atom API, so it tends to stay up
    when the API is throttling. Uses the standard `citation_*` meta tags
    that arXiv emits for Google Scholar indexing.

    Returns the parsed paper on 200, None on 404 (genuinely unknown id),
    raises ArxivFetchError on transient failures.
    """
    import requests
    url = f"https://arxiv.org/abs/{arxiv_id}"
    try:
        r = requests.get(url, headers=_HTTP_HEADERS, timeout=timeout)
    except requests.Timeout:
        raise ArxivFetchError(f"arXiv HTML timed out after {timeout:.0f}s")
    except requests.RequestException as e:
        raise ArxivFetchError(f"arXiv HTML request failed: {e}")
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise ArxivFetchError(f"arXiv HTML returned HTTP {r.status_code}")

    html = r.text
    metas = re.findall(r'<meta\s+name="(citation_[^"]+)"\s+content="([^"]*)"', html)
    if not metas:
        raise ArxivFetchError("arXiv HTML had no citation meta tags")
    title = ""
    authors: list[str] = []
    abstract = ""
    pdf_url = ""
    pub_date = ""
    for k, v in metas:
        if k == "citation_title":
            title = v
        elif k == "citation_author":
            authors.append(v)
        elif k == "citation_abstract":
            abstract = v
        elif k == "citation_pdf_url":
            pdf_url = v
        elif k == "citation_date" and not pub_date:
            # "2023/01/17" → "2023-01-17"
            pub_date = v.replace("/", "-")
    # Category like "Cryptography and Security (cs.CR)" → "cs.CR"
    m = re.search(r'<span class="primary-subject">[^(<]*\(([^)]+)\)', html)
    categories = m.group(1).strip() if m else ""

    if not title:
        raise ArxivFetchError("arXiv HTML missing title")
    # Re-format the author list "Last, First" → "First Last" to match API output.
    def _flip(name: str) -> str:
        if "," in name:
            last, first = [p.strip() for p in name.split(",", 1)]
            return f"{first} {last}".strip()
        return name.strip()

    return {
        "arxiv_id": arxiv_id,
        "title": title.strip(),
        "authors": ", ".join(_flip(a) for a in authors if a),
        "abstract": abstract.strip(),
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        "pdf_url": pdf_url or f"https://arxiv.org/pdf/{arxiv_id}",
        "categories": categories,
        "published_date": pub_date,
        "source": "arxiv",
    }


def _fetch_semantic_scholar(arxiv_id: str, timeout: float = 8.0) -> dict | None:
    """Fallback: Semantic Scholar's paper-by-arxiv-id endpoint.

    Returns None if Semantic Scholar doesn't know the paper or is itself
    rate-limiting — we treat any failure here as "fallback unavailable"
    rather than fatal so the caller can decide what to surface.
    """
    import requests
    url = f"https://api.semanticscholar.org/graph/v1/paper/arXiv:{arxiv_id}"
    fields = "title,authors,abstract,externalIds,url,openAccessPdf,publicationDate"
    try:
        r = requests.get(url, params={"fields": fields}, headers=_HTTP_HEADERS, timeout=timeout)
    except requests.RequestException as e:
        log.info(f"semantic scholar unavailable: {e}")
        return None
    if r.status_code != 200:
        log.info(f"semantic scholar returned {r.status_code} for {arxiv_id}")
        return None
    try:
        j = r.json()
    except Exception:
        return None
    if not j or not j.get("title"):
        return None
    authors = ", ".join(a.get("name", "") for a in (j.get("authors") or []) if a.get("name"))
    pdf_url = (j.get("openAccessPdf") or {}).get("url") or f"https://arxiv.org/pdf/{arxiv_id}"
    return {
        "arxiv_id": arxiv_id,
        "title": (j.get("title") or "").strip(),
        "authors": authors,
        "abstract": (j.get("abstract") or "").strip(),
        "url": j.get("url") or f"https://arxiv.org/abs/{arxiv_id}",
        "pdf_url": pdf_url,
        "categories": "",  # Semantic Scholar doesn't expose arXiv category cleanly here
        "published_date": (j.get("publicationDate") or "")[:10],
        "source": "arxiv",  # logically still an arXiv paper, just fetched via fallback
    }


# Small in-memory cache so retries / quick double-clicks don't re-hit the network.
# Maps short arxiv_id -> (timestamp, paper_dict). 1 hour TTL is plenty for a
# single user importing in a session and keeps us correct if arXiv updates.
_FETCH_CACHE: dict[str, tuple[float, dict]] = {}
_FETCH_CACHE_TTL = 3600.0


def fetch_arxiv_paper(identifier: str) -> dict | None:
    """Look up a single arXiv paper by id or URL. Used for manual import.

    Strategy — try three sources in order, falling through on transient errors:
      1. arXiv Atom API (export.arxiv.org)        — canonical, fastest when up
      2. arXiv abstract HTML page (arxiv.org/abs) — different backend, very reliable
      3. Semantic Scholar by arXiv id              — independent provider

    Returns None only when at least one source authoritatively says the id
    does not exist. Raises ArxivFetchError only when every source fails with
    a transient/network problem.
    """
    import time
    m = re.search(r"(\d{4}\.\d{4,5})(v\d+)?", identifier)
    arxiv_id = m.group(1) if m else identifier.strip()

    # Cache hit?
    cached = _FETCH_CACHE.get(arxiv_id)
    if cached and (time.time() - cached[0]) < _FETCH_CACHE_TTL:
        log.info(f"cache hit for {arxiv_id}")
        return dict(cached[1])

    errors: list[str] = []
    saw_not_found = False

    # 1) Atom API
    try:
        paper = _fetch_arxiv_direct(arxiv_id)
        if paper is not None:
            _FETCH_CACHE[arxiv_id] = (time.time(), paper)
            return paper
        saw_not_found = True
    except ArxivFetchError as e:
        log.warning(f"arXiv API failed for {arxiv_id}: {e}")
        errors.append(f"API: {e}")

    # 2) HTML abstract page
    try:
        paper = _fetch_arxiv_html(arxiv_id)
        if paper is not None:
            log.info(f"served {arxiv_id} from arXiv HTML fallback")
            _FETCH_CACHE[arxiv_id] = (time.time(), paper)
            return paper
        saw_not_found = True
    except ArxivFetchError as e:
        log.warning(f"arXiv HTML failed for {arxiv_id}: {e}")
        errors.append(f"HTML: {e}")

    # 3) Semantic Scholar
    fallback = _fetch_semantic_scholar(arxiv_id)
    if fallback is not None:
        log.info(f"served {arxiv_id} from Semantic Scholar fallback")
        _FETCH_CACHE[arxiv_id] = (time.time(), fallback)
        return fallback

    # If any source gave an authoritative "not found", trust it — that's a
    # much better UX than telling the user "arXiv timed out" when really
    # they just mistyped the id.
    if saw_not_found:
        return None
    raise ArxivFetchError("; ".join(errors) or "all sources failed")


# ---------- Generic blog / web URL import ----------

# Hosts that render their content client-side and whose meta tags are
# useless (just generic marketing fallback). Skip straight to the JS-
# rendering reader for these.
_SPA_HOSTS = ("notion.site", "notion.so")


def _extract_html_meta(html: str) -> dict:
    """Pull title/description/author/published/site_name from common meta tags.

    Looks at OpenGraph, Twitter cards, citation_*, article:*, and the plain
    <title> tag as a last resort. Returns a dict with whichever fields were
    found.
    """
    import html as htmllib

    def find_first(patterns: list[str]) -> str:
        for pat in patterns:
            m = re.search(pat, html, re.I)
            if m:
                return htmllib.unescape(m.group(1)).strip()
        return ""

    def find_all(pattern: str) -> list[str]:
        return [htmllib.unescape(v).strip() for v in re.findall(pattern, html, re.I)]

    title = find_first([
        r'<meta\s+property="og:title"\s+content="([^"]+)"',
        r'<meta\s+name="twitter:title"\s+content="([^"]+)"',
        r'<meta\s+name="citation_title"\s+content="([^"]+)"',
        r'<title>\s*([^<]+?)\s*</title>',
    ])
    description = find_first([
        r'<meta\s+property="og:description"\s+content="([^"]+)"',
        r'<meta\s+name="twitter:description"\s+content="([^"]+)"',
        r'<meta\s+name="description"\s+content="([^"]+)"',
        r'<meta\s+name="citation_abstract"\s+content="([^"]+)"',
    ])
    # Authors: prefer citation_author (multi), then article:author, then meta author.
    authors = find_all(r'<meta\s+name="citation_author"\s+content="([^"]+)"')
    if not authors:
        single = find_first([
            r'<meta\s+property="article:author"\s+content="([^"]+)"',
            r'<meta\s+name="author"\s+content="([^"]+)"',
        ])
        if single:
            authors = [single]
    published = find_first([
        r'<meta\s+property="article:published_time"\s+content="([^"]+)"',
        r'<meta\s+name="citation_date"\s+content="([^"]+)"',
        r'<meta\s+name="date"\s+content="([^"]+)"',
        r'<meta\s+property="og:article:published_time"\s+content="([^"]+)"',
    ])
    site_name = find_first([
        r'<meta\s+property="og:site_name"\s+content="([^"]+)"',
    ])
    return {
        "title": title,
        "description": description,
        "authors": authors,
        "published": published[:10].replace("/", "-") if published else "",
        "site_name": site_name,
    }


def _looks_like_real_page_metadata(meta: dict, url: str) -> bool:
    """Heuristic: does the meta look page-specific, or generic site fallback?

    Some SPAs (Notion is the canonical example) serve identical og:title /
    og:description for every page — typically containing only the site name.
    Cheap check: the URL path slug should share at least one word with the
    title, or the title should be longer than the bare site name.
    """
    title = (meta.get("title") or "").lower()
    if not title:
        return False
    site = (meta.get("site_name") or "").lower()
    # If title is literally just the site name, that's a giveaway.
    if site and title.strip(" |-—") == site.strip(" |-—"):
        return False
    # Slug-vs-title word overlap.
    slug = re.sub(r"[^a-z0-9]+", " ", url.rsplit("/", 1)[-1].lower())
    slug_words = {w for w in slug.split() if len(w) >= 4}
    if not slug_words:
        # No slug to check against — fall back to "title shouldn't equal description"
        return True
    title_words = set(re.findall(r"[a-z0-9]+", title))
    return bool(slug_words & title_words)


def _meta_to_paper(meta: dict, url: str) -> dict:
    """Map the extracted meta dict to our paper dict shape."""
    title = meta.get("title") or url
    description = meta.get("description") or ""
    authors = meta.get("authors") or []
    site = meta.get("site_name") or ""
    # Strip a trailing " | Site Name" suffix from titles when site_name is known.
    if site and title.lower().endswith(f"| {site.lower()}"):
        title = title.rsplit("|", 1)[0].strip()
    return {
        "arxiv_id": None,
        "title": title,
        "authors": ", ".join(authors),
        "abstract": description,
        "url": url,
        "pdf_url": "",
        "categories": site,
        "published_date": meta.get("published") or "",
        "source": "blog",
    }


def _fetch_blog_html_meta(url: str, timeout: float = 8.0) -> dict | None:
    """Fetch the URL and extract metadata from server-rendered HTML.

    Returns the paper dict on success, or None if the page doesn't expose
    enough useful metadata (probably a SPA — caller should try the JS
    reader fallback).
    """
    import requests
    try:
        r = requests.get(url, headers=_HTTP_HEADERS, timeout=timeout, allow_redirects=True)
    except requests.Timeout:
        raise ArxivFetchError(f"page timed out after {timeout:.0f}s")
    except requests.RequestException as e:
        raise ArxivFetchError(f"page request failed: {e}")
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise ArxivFetchError(f"page returned HTTP {r.status_code}")
    meta = _extract_html_meta(r.text)
    if not meta.get("title"):
        return None
    if not _looks_like_real_page_metadata(meta, r.url):
        log.info(f"meta tags on {url} look like generic site fallback — skipping HTML path")
        return None
    return _meta_to_paper(meta, r.url)


def _fetch_blog_via_jina(url: str, timeout: float = 20.0) -> dict | None:
    """Fallback: use r.jina.ai, which renders SPAs server-side to markdown.

    Free reader proxy, no auth required for low volume. Slower (~5-10s
    for JS-heavy pages) but works on Notion, some Substack themes, etc.
    """
    import requests
    proxy_url = f"https://r.jina.ai/{url}"
    try:
        r = requests.get(proxy_url, headers=_HTTP_HEADERS, timeout=timeout)
    except requests.Timeout:
        raise ArxivFetchError(f"reader proxy timed out after {timeout:.0f}s")
    except requests.RequestException as e:
        raise ArxivFetchError(f"reader proxy failed: {e}")
    if r.status_code != 200:
        raise ArxivFetchError(f"reader proxy returned HTTP {r.status_code}")

    text = r.text
    # Jina prefixes the rendered output with `Title: ...\nURL Source: ...\nPublished Time: ...\nMarkdown Content:\n...`
    title = ""
    published = ""
    m = re.search(r"^Title:\s*(.+)$", text, re.M)
    if m:
        title = m.group(1).strip()
    m = re.search(r"^Published Time:\s*(.+)$", text, re.M)
    if m:
        # Try to parse anything resembling a date
        raw = m.group(1).strip()
        m2 = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw)
        if m2:
            published = f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
        else:
            # Sometimes "Thu, 21 May 2026 02:57:46 GMT"
            try:
                from email.utils import parsedate_to_datetime
                published = parsedate_to_datetime(raw).strftime("%Y-%m-%d")
            except Exception:
                published = ""
    # Body after "Markdown Content:\n" — use first ~500 chars of prose as abstract.
    body = ""
    parts = re.split(r"^Markdown Content:\s*$", text, maxsplit=1, flags=re.M)
    if len(parts) == 2:
        body = parts[1].strip()
    # First non-empty paragraph as abstract; skip very short ones (titles/dates).
    abstract = ""
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if len(para) > 80 and not para.startswith(("#", "!", "[", "|")):
            abstract = para[:800]
            break
    # Drop trailing " | SiteName" if present in title.
    title = re.sub(r"\s*\|\s*[^|]+\s*$", "", title).strip() if title else ""
    if not title:
        raise ArxivFetchError("reader proxy returned no title")
    # Site name = hostname for tagging purposes.
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    return {
        "arxiv_id": None,
        "title": title,
        "authors": "",
        "abstract": abstract,
        "url": url,
        "pdf_url": "",
        "categories": host,
        "published_date": published,
        "source": "blog",
    }


def fetch_paper_from_url(identifier: str) -> dict | None:
    """Universal manual-import entry point.

    Routes:
      • arXiv id (bare or in a URL)  -> arXiv multi-source fetch
      • any other http(s) URL         -> blog/web meta-tag scrape, with
        r.jina.ai fallback for JS-rendered SPAs

    Returns the paper dict, None if the resource genuinely doesn't exist,
    or raises ArxivFetchError if everything is down / unreachable.
    """
    import time
    from urllib.parse import urlparse
    ident = (identifier or "").strip()
    if not ident:
        return None

    is_url = bool(re.match(r"^https?://", ident, re.I))
    host = (urlparse(ident).hostname or "").lower() if is_url else ""
    has_arxiv_id = bool(re.search(r"\b(\d{4}\.\d{4,5})(v\d+)?\b", ident))

    # arXiv routing:
    #   - URL on an arxiv.org host that contains an id   → arXiv path
    #   - bare id / "arXiv:NNNN.NNNNN" (no URL at all)   → arXiv path
    arxiv_hosts = {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}
    if is_url and host in arxiv_hosts and has_arxiv_id:
        return fetch_arxiv_paper(ident)
    if not is_url and has_arxiv_id:
        return fetch_arxiv_paper(ident)

    # Otherwise must be an http(s) URL
    if not is_url:
        raise ArxivFetchError(
            "input must be an arXiv id (e.g. 2310.11511) or a URL starting with http(s)://"
        )

    # Cache hit?
    cached = _FETCH_CACHE.get(ident)
    if cached and (time.time() - cached[0]) < _FETCH_CACHE_TTL:
        log.info(f"cache hit for {ident}")
        return dict(cached[1])
    is_spa = any(host == h or host.endswith("." + h) for h in _SPA_HOSTS)

    errors: list[str] = []

    # Fast path: HTML meta tags (skip for known SPAs).
    if not is_spa:
        try:
            paper = _fetch_blog_html_meta(ident)
            if paper is not None:
                _FETCH_CACHE[ident] = (time.time(), paper)
                return paper
            log.info(f"HTML meta on {ident} insufficient — trying reader proxy")
        except ArxivFetchError as e:
            log.warning(f"HTML meta failed for {ident}: {e} — trying reader proxy")
            errors.append(str(e))

    # Fallback: JS-rendering reader proxy.
    try:
        paper = _fetch_blog_via_jina(ident)
        if paper is not None:
            log.info(f"served {ident} via reader proxy")
            _FETCH_CACHE[ident] = (time.time(), paper)
            return paper
    except ArxivFetchError as e:
        log.warning(f"reader proxy failed for {ident}: {e}")
        errors.append(str(e))

    raise ArxivFetchError("; ".join(errors) or "could not fetch URL")


def _arxiv_to_dict(result) -> dict:
    return {
        "arxiv_id": result.entry_id.split("/")[-1].split("v")[0],
        "title": result.title.strip().replace("\n", " "),
        "authors": ", ".join(a.name for a in result.authors),
        "abstract": result.summary.strip().replace("\n", " "),
        "url": result.entry_id,
        "pdf_url": result.pdf_url,
        "categories": ",".join(result.categories),
        "published_date": result.published.strftime("%Y-%m-%d"),
        "source": "arxiv",
    }


def fetch_arxiv_candidates(
    categories: list[str],
    keywords: list[str],
    days_back: int = 3,
    max_per_query: int = 50,
) -> list[dict]:
    """Pull recent papers from arXiv categories, optionally filtered by keywords."""
    arxiv = _arxiv_lib()
    if not arxiv:
        return []
    cutoff = datetime.utcnow() - timedelta(days=days_back)
    candidates: dict[str, dict] = {}
    client = _get_arxiv_client()

    # Category-based recent papers
    for cat in categories:
        q = f"cat:{cat}"
        log.info(f"arXiv query: {q} (last {days_back}d)")
        search = arxiv.Search(
            query=q,
            max_results=max_per_query,
            sort_by=arxiv.SortCriterion.SubmittedDate,
            sort_order=arxiv.SortOrder.Descending,
        )
        try:
            for r in client.results(search):
                if r.published.replace(tzinfo=None) < cutoff:
                    break
                d = _arxiv_to_dict(r)
                candidates[d["arxiv_id"]] = d
        except Exception as e:
            log.warning(f"arXiv category query failed for {cat}: {e}")

    # Keyword queries (broader date window so good matches aren't missed)
    for kw in keywords[:6]:
        kw = kw.strip()
        if not kw:
            continue
        q = f'all:"{kw}"'
        log.info(f"arXiv query: {q}")
        search = arxiv.Search(
            query=q,
            max_results=15,
            sort_by=arxiv.SortCriterion.SubmittedDate,
            sort_order=arxiv.SortOrder.Descending,
        )
        try:
            for r in client.results(search):
                d = _arxiv_to_dict(r)
                candidates.setdefault(d["arxiv_id"], d)
        except Exception as e:
            log.warning(f"arXiv keyword query failed for {kw}: {e}")

    log.info(f"arXiv: {len(candidates)} unique candidates")
    return list(candidates.values())


# ---------- Google Scholar (best-effort) ----------

def fetch_scholar_candidates(keywords: list[str], max_per_query: int = 5) -> list[dict]:
    """Best-effort Google Scholar fetch via the `scholarly` library."""
    try:
        from scholarly import scholarly  # type: ignore
    except ImportError:
        log.info("`scholarly` not installed — Google Scholar disabled.")
        return []

    out: list[dict] = []
    seen_titles = set()
    for kw in keywords[:3]:  # keep small to avoid rate-limiting
        kw = kw.strip()
        if not kw:
            continue
        log.info(f"Scholar query: {kw}")
        try:
            gen = scholarly.search_pubs(kw)
            for _ in range(max_per_query):
                try:
                    pub = next(gen)
                except StopIteration:
                    break
                bib = pub.get("bib", {})
                title = (bib.get("title") or "").strip()
                if not title or title.lower() in seen_titles:
                    continue
                seen_titles.add(title.lower())
                out.append({
                    "arxiv_id": None,
                    "title": title,
                    "authors": ", ".join(bib.get("author", []) if isinstance(bib.get("author"), list) else [bib.get("author", "")]),
                    "abstract": bib.get("abstract", ""),
                    "url": pub.get("pub_url") or pub.get("eprint_url"),
                    "pdf_url": pub.get("eprint_url"),
                    "categories": "",
                    "published_date": str(bib.get("pub_year", "")),
                    "source": "scholar",
                })
        except Exception as e:
            log.warning(f"Scholar query failed for '{kw}': {e}")
            break  # bail entirely on first failure (likely rate limited)
    log.info(f"Scholar: {len(out)} candidates")
    return out


# ---------- Scoring ----------

def _build_profile_text(prefs: dict, read_papers: list[dict]) -> str:
    prompt = prefs.get("prompt", "")
    keywords = prefs.get("keywords", "")
    parts = [prompt, keywords, keywords]  # keywords weighted x2

    # Weight liked papers more heavily
    for p in read_papers:
        if p.get("status") == "archived":
            continue
        weight = 1
        if (p.get("rating") or 0) >= 4:
            weight = 3
        elif p.get("status") == "read":
            weight = 2
        text = f"{p.get('title','')}. {p.get('abstract','')}"
        parts.extend([text] * weight)

    return "\n".join(parts)


def _score(profile_text: str, candidates: list[dict]) -> list[tuple[float, dict]]:
    """Cosine TF-IDF similarity. Falls back to keyword overlap if sklearn missing."""
    docs = [profile_text] + [
        f"{c.get('title','')}. {c.get('abstract','')}" for c in candidates
    ]
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.metrics.pairwise import cosine_similarity
        vec = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), min_df=1)
        m = vec.fit_transform(docs)
        sims = cosine_similarity(m[0:1], m[1:]).flatten()
        return list(zip(sims.tolist(), candidates))
    except ImportError:
        log.warning("sklearn missing — falling back to crude overlap scoring.")
        profile_words = set(re.findall(r"\w+", profile_text.lower()))
        scored = []
        for c in candidates:
            ctext = f"{c.get('title','')} {c.get('abstract','')}".lower()
            cwords = set(re.findall(r"\w+", ctext))
            inter = len(profile_words & cwords)
            denom = (len(cwords) or 1)
            scored.append((inter / denom, c))
        return scored


def recommend(prefs: dict, known_papers: list[dict]) -> list[dict]:
    """End-to-end: fetch + filter + score. Returns sorted list of candidates."""
    categories = [c.strip() for c in (prefs.get("arxiv_categories") or "").split(",") if c.strip()]
    keywords = [k.strip() for k in (prefs.get("keywords") or "").split(",") if k.strip()]
    days_back = int(prefs.get("days_back", "3") or 3)
    max_recs = int(prefs.get("max_recommendations", "15") or 15)

    arxiv_cands = fetch_arxiv_candidates(categories, keywords, days_back=days_back)
    scholar_cands = fetch_scholar_candidates(keywords)

    # Merge and dedup
    candidates: dict[str, dict] = {}
    for c in arxiv_cands + scholar_cands:
        key = c.get("arxiv_id") or c.get("title", "").lower()
        if key:
            candidates.setdefault(key, c)

    # Drop ones already in the user's library
    known_arxiv_ids = {p.get("arxiv_id") for p in known_papers if p.get("arxiv_id")}
    known_titles = {(p.get("title") or "").lower() for p in known_papers}
    candidates = {
        k: v for k, v in candidates.items()
        if v.get("arxiv_id") not in known_arxiv_ids
        and (v.get("title") or "").lower() not in known_titles
    }

    if not candidates:
        log.info("No new candidates after dedup.")
        return []

    # Profile + score
    profile_text = _build_profile_text(prefs, known_papers)
    scored = _score(profile_text, list(candidates.values()))
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:max_recs]
    out = []
    for s, c in top:
        c = dict(c)
        c["score"] = round(float(s), 4)
        out.append(c)
    return out


# ---------- Markdown formatting ----------

def format_markdown(recs: list[dict], prefs: dict) -> str:
    today = datetime.now().strftime("%Y-%m-%d")
    lines = [f"# Daily Paper Recommendations — {today}", ""]
    lines.append(f"**Prompt:** {prefs.get('prompt','').strip()[:300]}…")
    lines.append("")
    lines.append(f"**Keywords:** {prefs.get('keywords','')}")
    lines.append("")
    lines.append(f"**Sources:** arXiv categories `{prefs.get('arxiv_categories','')}`"
                 f" (last {prefs.get('days_back','3')} days) + Google Scholar (best-effort)")
    lines.append("")
    lines.append("---")
    lines.append("")
    if not recs:
        lines.append("_No new candidates found today. Try widening categories or keywords._")
        return "\n".join(lines)

    for i, r in enumerate(recs, 1):
        title = r.get("title", "Untitled")
        url = r.get("url", "")
        authors = r.get("authors", "")
        published = r.get("published_date", "")
        score = r.get("score", 0)
        source = r.get("source", "")
        abstract = (r.get("abstract") or "").strip().replace("\n", " ")
        if len(abstract) > 600:
            abstract = abstract[:600].rstrip() + "…"
        lines.append(f"## {i}. [{title}]({url})")
        lines.append("")
        lines.append(f"- **Authors:** {authors}")
        lines.append(f"- **Published:** {published}  |  **Source:** {source}  |  **Score:** {score}")
        if r.get("categories"):
            lines.append(f"- **Categories:** {r['categories']}")
        if r.get("pdf_url"):
            lines.append(f"- **PDF:** {r['pdf_url']}")
        lines.append("")
        lines.append(f"> {abstract}")
        lines.append("")
    return "\n".join(lines)
