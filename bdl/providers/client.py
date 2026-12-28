"""Provider HTTP client: one session, retries, cached responses."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp

from .. import USER_AGENT, XBOORU_HEADERS
from ..media import NSFW_RATINGS, SAFE_RATINGS, SUGGESTIVE_RATINGS
from ..models import Post
from ..net.doh import DoHResolver, build_connector
from .base import MOEBOORU_MAX_TAGS, Provider, ProviderError, QueryPlan, redact_url

LOG = logging.getLogger(__name__)

MAX_ATTEMPTS = 3

#: How many leading characters a broken JSON body may carry before the real
#: object starts. Zerochan opens its payload with a stray brace.
_JSON_SLACK = 8

#: Statuses that move a request elsewhere. They are followed by hand for a
#: board that drops the query string on the way (see ``_redirect_target``).
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

#: Guard for the hand-rolled redirect walk, so a board answering with a loop
#: cannot hold a source open until the request timeout.
MAX_REDIRECTS = 5

#: Every spelling a board may use for the three rating categories, so a
#: ``rating:`` filter dropped from a query still matches whatever comes back.
_RATING_ALIASES: dict[str, frozenset[str]] = {
    **{alias: SAFE_RATINGS for alias in ("safe", "s", "general", "g")},
    **{alias: SUGGESTIVE_RATINGS for alias in ("questionable", "q", "sensitive")},
    **{alias: NSFW_RATINGS for alias in ("explicit", "e")},
}


async def _curl_cffi_get(url: str, headers: dict[str, str], proxy: str | None) -> tuple[int, str, dict[str, str]] | None:
    """Optional Cloudflare-friendly GET via ``curl_cffi`` when installed.

    Returns ``(status, text, headers)`` or ``None`` if ``curl_cffi`` is absent.
    """
    try:
        from curl_cffi.requests import AsyncSession
    except ImportError:
        return None
    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        async with AsyncSession(impersonate="chrome", timeout=25) as session:
            resp = await session.get(url, headers=headers, proxies=proxies, allow_redirects=False)
            return int(resp.status_code), str(resp.text), dict(resp.headers)
    except Exception as exc:
        LOG.debug("curl_cffi fallback failed for %s: %s", redact_url(url), exc)
        return None


@dataclass(frozen=True, slots=True)
class ProviderResult:
    provider: str
    posts: tuple[Post, ...]
    exhausted: bool


class ProviderClient:
    """Async client for every source at once."""

    def __init__(self, settings: Any, *, max_concurrency: int = 6) -> None:
        self._settings = settings
        self._session: aiohttp.ClientSession | None = None
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._resolver = DoHResolver(proxy=getattr(settings, "proxy", None))
        self._cache: dict[tuple[str, str, int, int, str], tuple[float, ProviderResult]] = {}

    # -- lifecycle ---------------------------------------------------------
    async def open(self) -> None:
        if self._session is not None and not self._session.closed:
            return
        # Hard timeouts everywhere so no socket can hang forever.
        timeout = aiohttp.ClientTimeout(total=25, connect=5, sock_read=20)
        connector, session_proxy = build_connector(self._settings.proxy or None, self._resolver, limit=24)
        self._session = aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            proxy=session_proxy,
        )

    @staticmethod
    def _headers_for(provider: Provider, settings: Any = None) -> dict[str, str]:
        """Per-board request headers."""
        if provider.key == "xbooru":
            return dict(XBOORU_HEADERS)
        headers = provider.request_headers()
        if provider.key == "zerochan" and settings is not None:
            from . import zerochan_user_agent

            creds = settings.credentials_for("zerochan") if hasattr(settings, "credentials_for") else {}
            username = (creds or {}).get("login", "").strip()
            if username:
                headers["User-Agent"] = zerochan_user_agent(username)
        return headers

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        await self._resolver.close()

    async def __aenter__(self) -> ProviderClient:
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    # -- cache -------------------------------------------------------------
    def _cache_get(self, key: tuple[str, str, int, int, str]) -> ProviderResult | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, result = entry
        if expires_at < time.monotonic():
            self._cache.pop(key, None)
            return None
        return result

    def _cache_put(self, key: tuple[str, str, int, int, str], result: ProviderResult) -> None:
        if self._settings.cache_ttl <= 0:
            return
        if len(self._cache) >= self._settings.max_cache_entries:
            oldest = min(self._cache, key=lambda item: self._cache[item][0])
            self._cache.pop(oldest, None)
        self._cache[key] = (time.monotonic() + self._settings.cache_ttl, result)

    def clear_cache(self) -> None:
        self._cache.clear()

    # -- api ---------------------------------------------------------------
    async def search(self, provider_key: str, tags: str, page: int, limit: int, order: str = "") -> ProviderResult:
        from . import PROVIDERS  # lazy: this package may still be initialising

        provider = PROVIDERS.get(provider_key)
        if provider is None:
            raise ProviderError(f"Unknown source: {provider_key}")
        return await self.search_provider(provider, provider_key, tags, page, limit, order)

    async def search_provider(
        self,
        provider: Provider,
        provider_key: str,
        tags: str,
        page: int,
        limit: int,
        order: str = "",
    ) -> ProviderResult:
        """One board query, including the weekly-top fallback."""
        cache_key = (provider_key, tags, page, limit, order)
        cached = self._cache_get(cache_key)
        if cached is not None:
            LOG.debug("cache hit %s: %s p%s", provider_key, tags, page)
            return cached

        creds = self._settings.credentials_for(provider_key)
        plan = provider.query_plan(tags, order, creds)
        clamped_limit = min(max(limit, 1), provider.max_posts_per_page)
        if plan.dropped_tags:
            LOG.warning(
                "%s: %d tag(s) moved to local filter — board limit is %d tags",
                provider.key,
                plan.dropped_tags,
                provider.effective_max_tags(creds) or MOEBOORU_MAX_TAGS,
            )
        if plan.single_page:
            page = 1

        url = provider.build_url(tags, page, clamped_limit, creds, order)
        use_popular = (
            page == 1
            and order == "top"
            and not tags.strip()
            and provider.kind == "moebooru"
            and bool(provider.popular_endpoint)
        )
        danbooru_fell_back = False
        if use_popular:
            url = provider.popular_url(creds)
            try:
                payload = await self._fetch_json(url, provider)
            except ProviderError:
                LOG.info("%s: weekly listing unavailable; falling back to score search", provider.key)
                payload = []
        else:
            try:
                payload = await self._fetch_json(url, provider)
            except ProviderError as exc:
                if provider.kind == "danbooru" and order == "top":
                    LOG.warning("%s: top query failed (%s); falling back to latest + local score sort", provider.key, exc)
                    fallback_url = provider.build_url(tags, page, clamped_limit, creds, "")
                    payload = await self._fetch_json(fallback_url, provider)
                    danbooru_fell_back = True
                else:
                    raise
        raw_items = provider.raw_items(payload)
        posts = tuple(provider.parse(payload))
        if plan.rating_filter:
            posts = tuple(post for post in posts if _rating_allowed(post.rating, plan.rating_filter))
        if plan.extra_tag_filter:
            posts = tuple(post for post in posts if _matches_extra_tags(post, plan.extra_tag_filter))
        if not posts and order == "top" and page == 1:
            posts = await self._top_fallback(provider, plan, creds, from_popular=use_popular, limit=clamped_limit)
            if plan.client_sort != "score" and posts:
                posts = tuple(sorted(posts, key=_score_key))
        if plan.client_sort == "score" or danbooru_fell_back:
            posts = tuple(sorted(posts, key=_score_key))
        result = ProviderResult(
            provider=provider_key,
            posts=posts,
            exhausted=plan.single_page or len(raw_items) < clamped_limit,
        )
        self._cache_put(cache_key, result)
        return result

    async def _top_fallback(
        self,
        provider: Provider,
        plan: QueryPlan,
        creds: dict[str, str],
        *,
        from_popular: bool,
        limit: int = 50,
    ) -> tuple[Post, ...]:
        """The other way to answer a ``top`` request that came back empty."""
        if from_popular:
            LOG.info("%s: the weekly listing is empty; falling back to a score search", provider.key)
            try:
                payload = await self._fetch_json(
                    provider.build_url(plan.tags, 1, max(limit, 1), creds, "top"), provider
                )
            except ProviderError:
                try:
                    payload = await self._fetch_json(
                        provider.build_url(plan.tags, 1, max(limit, 1), creds, ""), provider
                    )
                except ProviderError:
                    return ()
        else:
            if plan.tags.strip():
                # Never fall back to an unrelated weekly listing when the user
                # asked for specific tags — only retry those same tags without order:score.
                plain_tags = " ".join(t for t in plan.tags.split() if not t.lower().startswith("order:"))
                if not plain_tags or plain_tags == plan.tags.strip():
                    return ()
                try:
                    payload = await self._fetch_json(
                        provider.build_url(plain_tags, 1, max(limit, 1), creds, ""), provider
                    )
                except ProviderError:
                    return ()
            elif provider.popular_endpoint:
                LOG.info("%s: falling back to the board's weekly listing", provider.key)
                try:
                    payload = await self._fetch_json(provider.popular_url(creds), provider)
                except ProviderError:
                    payload = []
            else:
                payload = []

        posts = tuple(provider.parse(payload))
        if plan.rating_filter:
            posts = tuple(post for post in posts if _rating_allowed(post.rating, plan.rating_filter))
        if plan.extra_tag_filter:
            posts = tuple(post for post in posts if _matches_extra_tags(post, plan.extra_tag_filter))
        return posts

    async def _fetch_json(self, url: str, provider: Provider) -> object:
        await self.open()

        last_error: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                async with self._semaphore:
                    text = await self._read(url, provider)
            except _ThrottledError as exc:
                last_error = exc
                LOG.warning("%s: 429, pausing %.1f s", provider.key, exc.pause)
                await asyncio.sleep(exc.pause)
                continue
            except _RetryableError as exc:
                last_error = exc
                await asyncio.sleep(_backoff(attempt))
                continue
            except (TimeoutError, aiohttp.ClientError) as exc:
                last_error = exc
                LOG.warning("%s: network error (%s), attempt %d/%d", provider.key, exc, attempt + 1, MAX_ATTEMPTS)
                await asyncio.sleep(_backoff(attempt))
                continue

            stripped = text.strip()
            if not stripped:
                return []
            payload = _loads_lenient(stripped)
            if payload is not None:
                return payload
            if stripped.startswith("<"):
                return stripped
            snippet = stripped[:120].replace("\n", " ")
            raise ProviderError(
                f"{provider.title}: response is not JSON ({snippet!r}). An anti-bot page is the likely cause."
            )

        raise ProviderError(f"{provider.title}: source unavailable ({last_error})")

    async def _read(self, url: str, provider: Provider) -> str:
        """GET one URL, following redirects by hand and keeping the query."""
        assert self._session is not None
        headers = self._headers_for(provider, self._settings)
        target = url
        for _ in range(MAX_REDIRECTS):
            async with self._session.get(target, headers=headers, allow_redirects=False) as response:
                if response.status in REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        raise ProviderError(f"{provider.title}: HTTP {response.status} without a Location header")
                    target = _redirect_target(target, location)
                    LOG.debug("%s: redirect to %s", provider.key, redact_url(target))
                    continue
                if response.status == 403:
                    cffi = await _curl_cffi_get(target, headers, self._settings.proxy or None)
                    if cffi is not None:
                        c_status, c_text, c_headers = cffi
                        c_location = next((v for k, v in c_headers.items() if k.lower() == "location"), None)
                        if c_status in REDIRECT_STATUSES and c_location:
                            target = _redirect_target(target, c_location)
                            continue
                        if c_status < 400 or c_status in provider.extra_ok_statuses:
                            return c_text
                return await _response_text(response, provider)
        raise ProviderError(f"{provider.title}: too many redirects (last: {redact_url(target)})")


class _RetryableError(RuntimeError):
    pass


class _ThrottledError(RuntimeError):
    """A 429 that must be waited out before the next attempt."""

    def __init__(self, pause: float) -> None:
        super().__init__(f"throttled, retry in {pause:.1f} s")
        self.pause = pause


_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clean_error_detail(raw_body: str) -> str:
    """Turn a raw API/HTML error body into a clean single-line summary."""
    stripped = raw_body.strip()
    if not stripped:
        return ""
    parsed = _loads_lenient(stripped)
    if isinstance(parsed, dict):
        msg = str(parsed.get("message") or parsed.get("reason") or parsed.get("error") or "").strip()
        if msg:
            return re.sub(r"\s+", " ", msg)[:200]
    if stripped.startswith("<"):
        match = _HTML_TITLE_RE.search(stripped)
        if match:
            title = re.sub(r"\s+", " ", match.group(1)).strip()
            if title:
                return title[:120]
        plain = re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", stripped)).strip()
        return plain[:120]
    return re.sub(r"\s+", " ", stripped)[:200]


async def _response_text(response: aiohttp.ClientResponse, provider: Provider) -> str:
    """Body of an accepted response, or the error the board's status implies."""
    status = response.status
    if status == 429:
        raise _ThrottledError(_retry_after(response.headers.get("Retry-After")))
    if status in provider.extra_ok_statuses or status < 400:
        return await response.text()
    detail = ""
    try:
        raw_body = await response.text()
        detail = _clean_error_detail(raw_body)
        if detail:
            LOG.warning("%s: HTTP %d — %s", provider.key, status, detail)
    except Exception:
        pass
    if status >= 500:
        raise _RetryableError(f"HTTP {status}: {detail}" if detail else f"HTTP {status}")
    if status in (401, 403):
        raise ProviderError(_denied_message(provider, status))
    msg = _status_message(provider, status)
    raise ProviderError(f"{msg} ({detail})" if detail else msg)


def _redirect_target(current: str, location: str) -> str:
    """Where a redirect points, with the original query carried over."""
    target = urljoin(current, location)
    current_parts = urlsplit(current)
    target_parts = urlsplit(target)

    if not current_parts.query:
        return target
    if not target_parts.query:
        return urlunsplit(target_parts._replace(query=current_parts.query))

    kept = _query_pairs(current_parts.query)
    kept.update(_query_pairs(target_parts.query))
    merged = urlencode(list(kept.items()))
    return urlunsplit(target_parts._replace(query=merged))


def _query_pairs(query: str) -> dict[str, str]:
    """Query string as an ordered mapping; a bare flag maps to an empty value."""
    return dict(parse_qsl(query, keep_blank_values=True))


def _loads_lenient(text: str) -> Any | None:
    """Parse a board's JSON, tolerating a little junk in front of it."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for offset in range(1, min(_JSON_SLACK, len(text))):
        if text[offset] not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(text, offset)
        except json.JSONDecodeError:
            continue
        return value
    return None


def _score_key(post: Post) -> tuple[int, str]:
    """Sort by score, best first; posts without a score sink to the bottom."""
    return (-(post.score or 0), post.uid)


def _matches_extra_tags(post: Post, extra_tags: tuple[str, ...]) -> bool:
    """Enforce tags that had to be trimmed from the server query."""
    post_tags = {t.strip().lower().replace(" ", "_").replace("+", "_") for t in post.tags if t}
    for raw in extra_tags:
        tok = raw.strip().lower()
        if not tok or ":" in tok:
            continue
        if tok.startswith("-"):
            needle = tok[1:].replace(" ", "_").replace("+", "_")
            if needle and needle in post_tags:
                return False
        else:
            needle = tok.replace(" ", "_").replace("+", "_")
            if needle and needle not in post_tags:
                return False
    return True


def _rating_allowed(rating: str | None, wanted: frozenset[str]) -> bool:
    """Whether a post matches a ``rating:`` filter the query could not carry."""
    if rating is None:
        return False
    lowered = rating.strip().lower()
    for want in wanted:
        bucket = _RATING_ALIASES.get(want.strip().lower())
        if bucket is None:
            if lowered == want.strip().lower():
                return True
        elif lowered in bucket:
            return True
    return False


def _cred_prefix(provider: Provider) -> str:
    from . import CREDENTIAL_PREFIXES

    return CREDENTIAL_PREFIXES.get(provider.key, provider.key.upper())


def _status_message(provider: Provider, status: int) -> str:
    """Explain a 4xx without pretending every board wants a key."""
    needs_key = provider.key_required or provider.auth_style in ("user_id", "login")
    prefix = _cred_prefix(provider)
    if status == 404:
        if needs_key:
            return (
                f"{provider.title}: HTTP 404. The board has no such page — check the tags, "
                f"and {prefix}_API_KEY if this search needs credentials."
            )
        return f"{provider.title}: HTTP 404. The board has no such page — check the tags."
    if needs_key:
        return (
            f"{provider.title}: request failed with HTTP {status} "
            f"(credentials rejected or the query is invalid). Check {prefix}_API_KEY in .env."
        )
    return (
        f"{provider.title}: request failed with HTTP {status} — the tags are likely invalid, "
        "or the board is throttling."
    )


def _denied_message(provider: Provider, status: int) -> str:
    """Explain a 401/403 honestly, instead of blaming a missing API key."""
    if provider.key_required or provider.auth_style in ("user_id", "login"):
        return f"{provider.title}: authorization required (HTTP {status}). Add {_cred_prefix(provider)}_API_KEY to .env."
    if provider.key == "xbooru":
        return (
            f"{provider.title}: request rejected (HTTP {status}) by Cloudflare's bot filter. "
            "Install optional `curl-cffi` or set PROXY_URL in .env."
        )
    return (
        f"{provider.title}: request rejected (HTTP {status}) by the board's bot filter. "
        "Try again later or set PROXY_URL in .env."
    )


def _backoff(attempt: int) -> float:
    return min(0.4 * (2**attempt), 4.0)


def _retry_after(raw: str | None) -> float:
    try:
        return min(max(float(raw or 2.0), 0.5), 8.0)
    except (TypeError, ValueError):
        return 2.0
