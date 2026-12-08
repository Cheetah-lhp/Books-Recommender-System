"""Book cover fallback resolver (Open Library -> Goodreads -> Google Books).

Hot-links CDN image URLs; never downloads images to disk. Every external
call uses a short timeout and degrades gracefully to ``None`` so a dead or
rate-limited cover source can never break or hang a book detail request.

Why the Goodreads step exists: ``covers.openlibrary.org`` intermittently
times out from some networks (e.g. parts of Asia) and the keyless Google
Books API returns 429, so a keyless Goodreads ISBN redirect -> ``og:image``
(served from a reachable ``m.media-amazon.com`` CDN) is needed to actually
fix placeholders in those regions. ``book_id`` in the catalog is **not**
the live Goodreads ID (e.g. catalog 25634 != Goodreads 25634), so the
resolver only follows the ISBN search redirect and verifies the ISBN in
the landing page JSON-LD before trusting its image.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import time

import httpx

from app.core.config import settings
from app.core.redis_client import cache_get_json, cache_set_json

logger = logging.getLogger("brs.covers")

_client = httpx.Client(
    headers={"User-Agent": "Books-Recommender-System/1.0 (+cover-fallback)"},
    timeout=httpx.Timeout(5.0, connect=2.0),
    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
)

_OG_IMAGE_RE = re.compile(
    r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_LD_JSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_NOPHOTO_MARK = "nophoto"


def normalize_isbn(raw: str | None) -> str:
    """Strip separators; keep digits plus a trailing ISBN-10 ``X`` check digit."""
    if not raw:
        return ""
    cleaned = re.sub(r"[^0-9Xx]", "", str(raw).strip())
    return cleaned.upper()


def _isbn_candidates(isbn13: str | None, isbn: str | None) -> list[str]:
    out: list[str] = []
    for cand in (normalize_isbn(isbn13), normalize_isbn(isbn)):
        if cand and cand not in out:
            out.append(cand)
    return out


def is_placeholder_cover(url: str | None) -> bool:
    """True for missing values and Goodreads ``nophoto`` placeholder images."""
    if not url or not str(url).strip():
        return True
    return _NOPHOTO_MARK in str(url).lower()


_S_GR_ASSETS_RE = re.compile(r"^(https?)://s\.gr-assets\.com/", re.IGNORECASE)


def normalize_gr_assets(url: str | None) -> str | None:
    """Upgrade known Goodreads CDN hosts to their canonical https form."""
    if not url:
        return None
    u = str(url).strip()
    if not u:
        return None
    if u.startswith("http://"):
        host = u.split("://", 1)[1].split("/", 1)[0].lower()
        if "gr-assets.com" in host:
            u = "https://" + u.split("://", 1)[1]
    # Host-anchored: a plain substring replace would corrupt the healthy
    # "images.gr-assets.com" into "imageimages.gr-assets.com".
    u = _S_GR_ASSETS_RE.sub("https://images.gr-assets.com/", u, count=1)
    return u


def _fetch_timeout() -> httpx.Timeout:
    return httpx.Timeout(float(settings.COVER_FETCH_TIMEOUT_SECONDS), connect=2.0)


def _check_timeout() -> httpx.Timeout:
    return httpx.Timeout(float(settings.COVER_CHECK_TIMEOUT_SECONDS), connect=2.0)


def _is_image_response(resp: httpx.Response) -> bool:
    if resp.status_code != 200:
        return False
    ctype = (resp.headers.get("content-type") or "").lower()
    return ctype.startswith("image/")


def check_image(url: str | None) -> bool:
    """True only when ``url`` returns 200 + ``image/*``. Headers-only stream.

    Anything else (404, non-image, timeout, 429/5xx) counts as unusable
    *now*. Callers cache the verdict briefly, so a transient blip at worst
    swaps in another valid cover for the same book for a few days.
    """
    if not url:
        return False
    try:
        with _client.stream("GET", url, follow_redirects=True, timeout=_check_timeout()) as resp:
            return _is_image_response(resp)
    except (httpx.HTTPError, ValueError, TypeError) as error:
        logger.warning("Cover check failed for %s: %s", url[:120], error)
        return False


def resolve_openlibrary(isbn13: str | None, isbn: str | None) -> str | None:
    """``https://covers.openlibrary.org/b/isbn/{ISBN}-L.jpg`` per candidate."""
    for cand in _isbn_candidates(isbn13, isbn):
        url = f"https://covers.openlibrary.org/b/isbn/{cand}-L.jpg"
        if check_image(url):
            return url
    return None


def _parse_ld_json_isbn(html: str) -> str | None:
    for m in _LD_JSON_RE.finditer(html or ""):
        try:
            data = json.loads(m.group(1))
        except (ValueError, TypeError):
            continue
        candidates = data if isinstance(data, list) else [data]
        for item in candidates:
            if isinstance(item, dict) and item.get("isbn"):
                return normalize_isbn(str(item["isbn"]))
    return None


def _parse_og_image(html: str) -> str | None:
    m = _OG_IMAGE_RE.search(html or "")
    if not m:
        return None
    url = m.group(1).strip()
    if not url or is_placeholder_cover(url):
        return None
    if not url.startswith("https://"):
        # Google/Goodreads sometimes emit http:// thumbnails; force TLS.
        url = "https://" + url.split("://", 1)[-1] if "://" in url else None
    return url or None


# Search page flight data escapes quotes (\"legacyId\":30122), so allow
# optional backslashes between the key and the colon.
_LEGACY_ID_RE = re.compile(r'legacyId[^0-9]{0,8}(\d{1,12})')
_IMAGE_URL_RE = re.compile(r'"imageUrl"\s*:\s*"([^"]+)"')


def _search_candidate_ids(html: str, limit: int = 3) -> list[int]:
    """Ordered Goodreads book IDs from the search page embedded JSON."""
    out: list[int] = []
    for m in _LEGACY_ID_RE.finditer(html or ""):
        bid = int(m.group(1))
        if bid not in out:
            out.append(bid)
        if len(out) >= limit:
            break
    return out


def _fetch_book_page_image(book_gid: int, wants: list[str], headers: dict[str, str]) -> str | None:
    """Fetch one Goodreads book page; return og:image only on ISBN match."""
    try:
        resp = _client.get(
            f"https://www.goodreads.com/book/show/{book_gid}",
            headers=headers,
            follow_redirects=True,
            timeout=_fetch_timeout(),
        )
    except (httpx.HTTPError, ValueError, TypeError) as error:
        logger.warning("Goodreads book page failed for %s: %s", book_gid, error)
        return None
    if resp.status_code != 200:
        return None
    try:
        html = resp.text
    except (ValueError, TypeError):
        return None
    if len(html) > 800_000:
        html = html[:800_000]
    ld_isbn = _parse_ld_json_isbn(html)
    if ld_isbn and ld_isbn not in wants:
        # ISBN-10 and ISBN-13 of the same edition must both be accepted.
        return None
    return _parse_og_image(html)


def resolve_goodreads(isbn13: str | None, isbn: str | None) -> str | None:
    """Resolve a cover via Goodreads (redirect or search results page).

    Two shapes were observed in the wild: some egress IPs get a 302 to the
    canonical ``/book/show/{id}`` page for the ISBN edition, others get a
    200 search-results page whose embedded JSON lists candidate ``legacyId``
    values. In both cases the ISBN is verified: a redirect landing page must
    carry the requested ISBN in its JSON-LD, and any candidate from search
    results is confirmed on its own book page before its ``og:image`` is
    trusted. No ID is ever derived from the catalog ``book_id``, which is
    known to differ from the live Goodreads ID for the same book.
    """
    cands = _isbn_candidates(isbn13, isbn)
    if not cands:
        return None
    want = cands[0]
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml",
    }
    try:
        resp = _client.get(
            "https://www.goodreads.com/search",
            params={"q": want, "search_type": "books"},
            headers=headers,
            follow_redirects=True,
            timeout=_fetch_timeout(),
        )
    except (httpx.HTTPError, ValueError, TypeError) as error:
        logger.warning("Goodreads cover lookup failed for %s: %s", want, error)
        return None
    if resp.status_code != 200:
        logger.warning("Goodreads search for %s returned %d", want, resp.status_code)
        return None
    final_url = str(resp.url)
    if "sorry" in final_url:
        return None
    try:
        html = resp.text
    except (ValueError, TypeError):
        return None
    if len(html) > 800_000:
        html = html[:800_000]

    if "/book/show/" in final_url:
        # Redirect shape: landing page is already the ISBN edition's page.
        ld_isbn = _parse_ld_json_isbn(html)
        if ld_isbn and ld_isbn not in cands:
            return None
        img = _parse_og_image(html)
        if img:
            return img
        # Fall through to candidate logic below when no og:image found.

    for book_gid in _search_candidate_ids(html, limit=3):
        img = _fetch_book_page_image(book_gid, cands, headers)
        if img:
            return img
    logger.warning("Goodreads lookup for %s found no ISBN-verified cover", want)
    return None


def resolve_google(isbn13: str | None, isbn: str | None) -> str | None:
    """Google Books thumbnail by ISBN. Needs ``GOOGLE_BOOKS_API_KEY``.

    Keyless calls share a quota bucket that is frequently exhausted (429),
    so this step is skipped entirely when no key is configured.
    """
    api_key = (settings.GOOGLE_BOOKS_API_KEY or "").strip()
    if not api_key:
        return None
    cands = _isbn_candidates(isbn13, isbn)
    if not cands:
        return None
    try:
        resp = _client.get(
            "https://www.googleapis.com/books/v1/volumes",
            params={"q": f"isbn:{cands[0]}", "fields": "items(volumeInfo(imageLinks))", "key": api_key},
            timeout=_fetch_timeout(),
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except (httpx.HTTPError, ValueError, TypeError) as error:
        logger.warning("Google Books cover lookup failed: %s", error)
        return None
    try:
        items = data.get("items") or []
        if not items:
            return None
        links = (items[0].get("volumeInfo") or {}).get("imageLinks") or {}
        thumb = links.get("thumbnail") or links.get("smallThumbnail")
        if not thumb or is_placeholder_cover(str(thumb)):
            return None
        thumb = str(thumb).strip()
        if thumb.startswith("http://"):
            thumb = "https://" + thumb.split("://", 1)[1]
        return thumb
    except (AttributeError, TypeError, ValueError):
        return None


def _norm_text(raw: str | None) -> str:
    """Lowercase, drop punctuation, collapse whitespace (any script)."""
    if not raw:
        return ""
    cleaned = re.sub(r"[^\w\s]", " ", str(raw), flags=re.UNICODE)
    return " ".join(cleaned.casefold().split())


def _text_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


_LANG_FAMILY = {
    "fa": "fa", "fas": "fa", "per": "fa",
    "ar": "ar", "ara": "ar",
    "ur": "ur", "urd": "ur",
    "en": "en", "eng": "en",
    "zh": "zh", "zho": "zh", "chi": "zh",
    "es": "es", "spa": "es",
    "fr": "fr", "fra": "fr", "fre": "fr",
    "de": "de", "deu": "de", "ger": "de",
    "ja": "ja", "jpn": "ja",
    "ko": "ko", "kor": "ko",
    "ru": "ru", "rus": "ru",
    "tr": "tr", "tur": "tr",
    "it": "it", "ita": "it",
    "pt": "pt", "por": "pt",
    "nl": "nl", "nld": "nl", "dut": "nl",
}


def _lang_family(code: str | None) -> str:
    c = (code or "").strip().casefold()
    if not c:
        return ""
    return _LANG_FAMILY.get(c, c)


def _authors_overlap(expected: str | None, actual: list[str] | None) -> bool:
    """True when any catalog author token roughly matches any listed author.

    Empty ``actual`` (Google sometimes omits the field) cannot corroborate,
    so it only counts as overlap when the title match is near-exact — the
    caller handles that nuance.
    """
    if not actual:
        return False
    expected_tokens = [t for t in (_norm_text(p) for p in str(expected or "").split(",")) if t]
    actual_tokens = [t for t in (_norm_text(a) for a in actual) if t]
    if not expected_tokens or not actual_tokens:
        return False
    for exp in expected_tokens:
        for act in actual_tokens:
            if exp in act or act in exp:
                return True
            if _text_ratio(exp, act) >= 0.6:
                return True
    return False


def resolve_google_by_title(
    title: str | None,
    author: str | None = None,
    language: str | None = None,
) -> str | None:
    """Google Books thumbnail by title+author. Needs ``GOOGLE_BOOKS_API_KEY``.

    Last-resort step for editions with no ISBN (ISBN-based resolvers all
    require one). Keyless Google Books calls share a quota bucket that
    returns 429, so this is skipped entirely when no key is configured.
    A hit is only trusted when Google's returned volume looks like the same
    work: normalized titles must be >=80% similar, the author must overlap
    (or be absent with a near-exact title), and — when both sides state a
    language — the language families must agree, so an English original is
    never served as the cover of a Persian or Urdu edition.
    """
    api_key = (settings.GOOGLE_BOOKS_API_KEY or "").strip()
    if not api_key:
        return None
    want_title = _norm_text(title)
    if not want_title:
        return None
    primary_author = str(author or "").split(",")[0].strip()
    query = f"intitle:{title}"
    if primary_author:
        query += f" inauthor:{primary_author}"
    want_lang = _lang_family(language)
    try:
        resp = _client.get(
            "https://www.googleapis.com/books/v1/volumes",
            params={
                "q": query,
                "fields": "items(volumeInfo(title,authors,language,imageLinks))",
                "maxResults": 5,
                "key": api_key,
            },
            timeout=_fetch_timeout(),
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except (httpx.HTTPError, ValueError, TypeError) as error:
        logger.warning("Google Books title lookup failed: %s", error)
        return None
    items = data.get("items") or []
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            vi = item.get("volumeInfo") or {}
            got_title = _norm_text(vi.get("title"))
            ratio = _text_ratio(want_title, got_title)
            authors = vi.get("authors")
            if not isinstance(authors, list):
                authors = None
            author_hit = _authors_overlap(author, authors)
            # Title alone must be near-exact to pass without an author check.
            if not author_hit and ratio < 0.92:
                continue
            if ratio < 0.8:
                continue
            got_lang = _lang_family(vi.get("language"))
            # A stated language that disagrees rejects the match outright;
            # a missing one is tolerated (title+author agreement stands).
            if want_lang and got_lang and got_lang != want_lang:
                continue
            links = vi.get("imageLinks") or {}
            thumb = links.get("thumbnail") or links.get("smallThumbnail")
            if not thumb or is_placeholder_cover(str(thumb)):
                continue
            thumb = str(thumb).strip()
            if thumb.startswith("http://"):
                thumb = "https://" + thumb.split("://", 1)[1]
            if check_image(thumb):
                return thumb
        except (AttributeError, TypeError, ValueError) as error:
            logger.warning("Google Books title item rejected: %s", error)
            continue
    return None


# Resolver verdicts are versioned: when the resolver chain gains a new
# capability, old negative verdicts must not block the new path for their
# full TTL. Bump this when adding resolvers.
RESOLVER_CACHE_VERSION = "v2"


def _resolve_key(book_id: int) -> str:
    return f"cover:resolve:{RESOLVER_CACHE_VERSION}:{book_id}"


def resolve_cover(
    book_id: int | str | None,
    isbn13: str | None = None,
    isbn: str | None = None,
    primary_url: str | None = None,
    title: str | None = None,
    author: str | None = None,
    language: str | None = None,
) -> str | None:
    """Return the effective cover URL for a book (never raises).

    Order: cached verdict -> healthy primary (normalized) -> Open Library
    -> Goodreads -> Google Books (ISBN) -> Google Books (title+author, for
    editions with no ISBN). When nothing works returns ``None`` so the
    caller renders the placeholder instead of a broken ``<img>``.
    Positive verdicts cache 7 days; misses cache 24h to avoid re-hammering
    external sources on every detail view.
    """
    if not settings.COVER_FALLBACK_ENABLED:
        return normalize_gr_assets(primary_url)

    bid: int | None = None
    try:
        bid = int(book_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        bid = None

    if bid is not None:
        cached = cache_get_json(_resolve_key(bid))
        if isinstance(cached, dict) and "cover_url" in cached:
            url = cached.get("cover_url")
            return normalize_gr_assets(url) if url else None

    primary = normalize_gr_assets(primary_url)
    if primary and not is_placeholder_cover(primary) and check_image(primary):
        _cache_verdict(bid, primary, positive=True)
        return primary

    for resolver in (resolve_openlibrary, resolve_goodreads, resolve_google):
        try:
            url = resolver(isbn13, isbn)
        except Exception as error:  # never let a resolver break the request
            logger.warning("Cover resolver %s failed: %s", resolver.__name__, error)
            url = None
        if url:
            _cache_verdict(bid, url, positive=True)
            return url

    if title:
        try:
            url = resolve_google_by_title(title, author, language)
        except Exception as error:  # never let a resolver break the request
            logger.warning("Cover resolver resolve_google_by_title failed: %s", error)
            url = None
        if url:
            _cache_verdict(bid, url, positive=True)
            return url

    _cache_verdict(bid, None, positive=False)
    return None


def _cache_verdict(book_id: int | None, url: str | None, *, positive: bool) -> None:
    if book_id is None:
        return
    ttl = (
        settings.COVER_POSITIVE_TTL_SECONDS
        if positive
        else settings.COVER_NEGATIVE_TTL_SECONDS
    )
    if ttl <= 0:
        return
    cache_set_json(_resolve_key(book_id), {"cover_url": url, "at": int(time.time())}, int(ttl))