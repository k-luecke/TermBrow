"""Fetch a URL and reduce it to clean, ad-free reading Markdown.

Ad/clutter removal happens in two layers:
  1. trafilatura strips boilerplate (nav, sidebars, promo blocks, comments) and
     returns just the article body.
  2. We post-filter the surviving links, defusing any that point at known
     ad/tracker hosts so a stray click can never navigate into an ad.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
import trafilatura

from . import cookies, tor

# A descriptive UA + Accept headers. Several large sites (Wikipedia among them)
# 403 a bare "Mozilla" string; this identifies the client honestly and works.
HEADERS = {
    "User-Agent": "TermBrow/1.0 (terminal reading browser) Mozilla/5.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# A full desktop-Chrome fingerprint used as a second attempt: some sites that
# 403 the honest UA above will serve a "real browser". Includes a Referer so we
# look like an organic click-through rather than a bare bot request.
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.google.com/",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "cross-site",
}

# Below this many characters we treat extraction as a failure and escalate to
# the next strategy (alternate headers, then the Wayback Machine).
_MIN_READABLE = 280

# Link destinations we never want a reader to click into. Substring match on the
# host is intentional — it catches subdomains (e.g. pagead2.googlesyndication).
AD_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "googleadservices.com",
    "google-analytics.com", "googletagmanager.com", "adservice.google",
    "taboola.com", "outbrain.com", "criteo.com", "adnxs.com", "rubiconproject.com",
    "pubmatic.com", "amazon-adsystem.com", "scorecardresearch.com", "quantserve.com",
    "moatads.com", "adsafeprotected.com", "zedo.com", "sharethrough.com",
    "bidswitch.net", "smartadserver.com", "openx.net", "3lift.com", "casalemedia.com",
    "yieldmo.com", "teads.tv", "revcontent.com", "mgid.com", "ad.doubleclick.net",
)

_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'\-]{2,}")

# English + generic journalism stopword set — keeps keyword extraction focused
# on real domain nouns without pulling in a heavyweight NLP dependency.
_STOPWORDS = {
    "the", "and", "for", "are", "but", "not", "you", "all", "any", "can", "her",
    "was", "one", "our", "out", "day", "get", "has", "him", "his", "how", "man",
    "new", "now", "old", "see", "two", "way", "who", "boy", "did", "its", "let",
    "put", "say", "she", "too", "use", "that", "with", "have", "this", "will",
    "your", "from", "they", "know", "want", "been", "good", "much", "some", "time",
    "very", "when", "come", "here", "just", "like", "long", "make", "many", "more",
    "only", "over", "such", "take", "than", "them", "well", "were", "what", "which",
    "would", "there", "their", "about", "could", "other", "these", "those", "into",
    "also", "after", "first", "where", "being", "while", "should", "because",
    "through", "between", "however", "said", "says", "each", "most", "may", "used",
    # Generic journalism & filler nouns/verbs that otherwise dominate feeds
    "people", "person", "year", "years", "month", "months", "week", "weeks",
    "days", "today", "yesterday", "tomorrow", "world", "country", "countries",
    "state", "states", "national", "public", "local", "government", "company",
    "companies", "group", "team", "report", "reports", "reported", "news",
    "article", "story", "page", "read", "reading", "site", "link", "post",
    "system", "systems", "data", "study", "research", "paper", "project",
    "work", "working", "works", "part", "parts", "case", "point", "thing",
    "things", "number", "percent", "million", "billion", "thousand", "hundred",
    "according", "including", "called", "around", "another", "without", "before",
    "during", "already", "against", "under", "within", "since", "still", "even",
    "back", "down", "away", "then", "both", "same", "every", "never", "always",
    "often", "early", "later", "recent", "next", "last", "second", "third",
    "different", "several", "large", "small", "high", "short", "right", "left",
    "best", "better", "great", "real", "true", "full", "open", "free", "based",
    "using", "found", "made", "taken", "does", "doing", "done", "having",
    "might", "must", "told", "asked", "wrote", "shows", "showed", "known",
    "help", "helps", "need", "needs", "wants", "look", "looks", "find", "keep",
    "give", "think", "user", "users",
}


@dataclass
class Page:
    url: str
    title: str
    markdown: str
    keywords: list[str]
    via: str = "direct"  # "direct" | "browser-headers" | "wayback" | "tor"
    date: str = ""       # publication date from page metadata, if any


def _defuse_ad_links(markdown: str) -> str:
    """Turn `[text](ad-url)` into plain `text` so ad links can't be followed."""

    def repl(m: re.Match) -> str:
        text, url = m.group(1), m.group(2)
        host = (urlparse(url).hostname or "").lower()
        if any(bad in host for bad in AD_HOSTS):
            return text
        return m.group(0)

    return _LINK_RE.sub(repl, markdown)


def extract_keywords(title: str, body: str, n: int = 8) -> list[str]:
    """Frequency-based domain topic extraction with title & technical-term weighting."""
    counts: dict[str, float] = {}
    for source, base_weight in ((title, 3.0), (body, 1.0)):
        for raw in _WORD_RE.findall(source):
            cleaned = raw.strip("'-")
            w = cleaned.lower()
            if not w or w in _STOPWORDS:
                continue
            # Allow 3-char uppercase acronyms (e.g. LIGO, AMD, DNA, GPU, RF);
            # otherwise require >= 4 chars to skip short function words.
            is_acronym = cleaned.isupper() and len(cleaned) >= 3
            has_tech_shape = any(c.isdigit() for c in cleaned) or ("-" in cleaned and len(cleaned) >= 5)
            if len(w) < 4 and not is_acronym:
                continue
            # Lightly boost domain acronyms and alphanumeric/hyphenated technical terms
            bonus = 1.5 if (is_acronym or has_tech_shape) else 1.0
            counts[w] = counts.get(w, 0.0) + base_weight * bonus

    # Collapse simple trailing-'s' plural duplicates into whichever form scored higher
    merged: dict[str, float] = {}
    for w, score in sorted(counts.items(), key=lambda kv: kv[1], reverse=True):
        singular = w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else ""
        plural = w + "s"
        if singular and singular in merged:
            merged[singular] += score
        elif plural in merged:
            merged[plural] += score
        else:
            merged[w] = score

    ranked = sorted(merged.items(), key=lambda kv: kv[1], reverse=True)
    return [w for w, _ in ranked[:n]]


def _extract(html: str, url: str) -> Page:
    title = ""
    date = ""
    meta = trafilatura.extract_metadata(html)
    if meta and meta.title:
        title = meta.title
    if meta and getattr(meta, "date", None):
        date = str(meta.date)[:10]  # published date, when the page exposes one
    markdown = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_links=True,
        include_comments=False,
        include_tables=True,
        favor_recall=True,
    ) or ""
    if not title:
        # Fall back to the first Markdown heading, else the hostname.
        m = re.search(r"^#\s+(.+)$", markdown, re.MULTILINE)
        title = m.group(1).strip() if m else (urlparse(url).hostname or url)
    markdown = _defuse_ad_links(markdown)
    if not markdown.strip():
        markdown = (
            "*TermBrow could not extract readable article text from this page.*\n\n"
            "It may be a login wall, a JavaScript-only app, or a non-article page."
        )
    keywords = extract_keywords(title, markdown)
    return Page(url=url, title=title, markdown=markdown, keywords=keywords, date=date)


async def _try_direct(url: str, headers: dict, via: str) -> tuple[Page | None, Exception | None]:
    """One direct fetch+extract attempt. Returns (page_or_None, error_or_None)."""
    try:
        # Send any session cookies the reader imported for this domain, so
        # pages behind a login load just like they would in their browser.
        jar = cookies.cookies_for_url(url)
        async with httpx.AsyncClient(
            headers=headers, follow_redirects=True, timeout=15.0, cookies=jar or None
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            final_url, html = str(resp.url), resp.text
        page = await asyncio.to_thread(_extract, html, final_url)
        page.via = via
        return page, None
    except Exception as exc:  # noqa: BLE001 — surfaced to the caller's chain
        return None, exc


async def _try_wayback(url: str) -> Page | None:
    """Last resort: read the newest Wayback Machine snapshot of the page.

    Snapshots are static HTML captured after the original page rendered, so this
    recovers many sites that block us, sit behind soft paywalls, render only via
    JavaScript, or have since gone offline.
    """
    try:
        async with httpx.AsyncClient(
            headers=HEADERS, follow_redirects=True, timeout=20.0
        ) as client:
            avail = await client.get(
                "https://archive.org/wayback/available", params={"url": url}
            )
            if avail.status_code != 200:
                return None  # e.g. 429 rate-limit — just skip the fallback
            snap = (avail.json().get("archived_snapshots") or {}).get("closest") or {}
            snap_url = snap.get("url")
            if not snap.get("available") or not snap_url:
                return None
            resp = await client.get(snap_url)
            resp.raise_for_status()
            html = resp.text
        # Extract against the *original* URL so links/keywords stay canonical.
        page = await asyncio.to_thread(_extract, html, url)
        page.via = "wayback"
        return page
    except Exception:  # noqa: BLE001 — fallback is best-effort by design
        return None


def _impersonate_fetch(url: str, cookie_jar: dict) -> tuple[str, str]:
    """Blocking fetch with a real Chrome TLS fingerprint (curl_cffi). Many 403s
    are passive bot checks (Cloudflare/Akamai) that flag Python's TLS handshake;
    impersonating Chrome slips past them where header spoofing alone can't."""
    from curl_cffi import requests as cffi  # optional dep, imported lazily

    resp = cffi.get(
        url, impersonate="chrome", timeout=20,
        allow_redirects=True, cookies=cookie_jar or None,
    )
    resp.raise_for_status()
    return str(resp.url), resp.text


async def _try_impersonate(url: str) -> tuple[Page | None, Exception | None]:
    try:
        jar = cookies.cookies_for_url(url)
        final_url, html = await asyncio.to_thread(_impersonate_fetch, url, jar)
        page = await asyncio.to_thread(_extract, html, final_url)
        page.via = "browser-impersonation"
        return page, None
    except Exception as exc:  # noqa: BLE001 — surfaced to the caller's chain
        return None, exc


async def _try_onion(url: str, proxy: str) -> Page:
    """Fetch an .onion page through the Tor SOCKS proxy. Tor is slow, so the
    timeout is generous; there is no Wayback/clearnet fallback for onions."""
    async with httpx.AsyncClient(
        headers=HEADERS, follow_redirects=True, timeout=60.0, proxy=proxy
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        final_url, html = str(resp.url), resp.text
    page = await asyncio.to_thread(_extract, html, final_url)
    page.via = "tor"
    return page


async def fetch_page(url: str) -> Page:
    """Fetch `url` as clean reading Markdown, escalating through fallbacks.

    Strategy: honest direct fetch → full-browser headers → Wayback snapshot.
    .onion addresses go straight through the Tor proxy instead.
    Raises only if every strategy fails to produce any content at all.
    """
    if not urlparse(url).scheme:
        url = ("http://" if tor.is_onion(url) else "https://") + url

    # Onion services are only reachable over Tor — never leak them to clearnet.
    if tor.is_onion(url):
        proxy = tor.proxy_socks_url()
        if not proxy:
            raise tor.TorNotConnected(
                "This is a Tor onion address, but no Tor proxy is connected."
            )
        return await _try_onion(url, proxy)

    best: Page | None = None
    first_error: Exception | None = None

    for headers, via in ((HEADERS, "direct"), (BROWSER_HEADERS, "browser-headers")):
        page, err = await _try_direct(url, headers, via)
        if err is not None and first_error is None:
            first_error = err
        if page is not None:
            if len(page.markdown) >= _MIN_READABLE:
                return page
            best = best or page  # keep a thin result as a possible fallback

    # Real-browser TLS impersonation — defeats the common Cloudflare-style 403
    # that header spoofing can't (the reason many sites "only open in Chrome").
    imp, err = await _try_impersonate(url)
    if err is not None and first_error is None:
        first_error = err
    if imp is not None:
        if len(imp.markdown) >= _MIN_READABLE:
            return imp
        best = best or imp

    wb = await _try_wayback(url)
    if wb is not None and len(wb.markdown) >= _MIN_READABLE:
        return wb
    best = best or wb

    if best is not None:
        return best
    raise first_error or RuntimeError(f"Could not load {url}")
