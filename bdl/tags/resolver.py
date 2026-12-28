"""Per-board tag resolution: make a typed tag valid for the board being queried.

Resolution runs in tiers, cheapest and most certain first:

1. the tag is already valid on the board (its own tag API lists it exactly);
2. a cross-engine table maps it to the name this engine uses;
3. the board's alias API names a canonical tag for it;
4. the closest tag with the highest count wins, if it is close enough.

Whatever cannot be resolved is reported rather than silently dropped, and every
answer is cached per ``(provider, input tag)`` so a repeat run costs nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote_plus, unquote, urlsplit

import aiohttp

from .. import USER_AGENT, XBOORU_HEADERS
from ..config import default_db_path
from ..filters import canonical
from ..net.doh import DoHResolver, build_connector
from ..providers.base import redact_url
from .aliases import load_tag_aliases, lookup_user_alias
from .store import SITE_TAG_API

LOG = logging.getLogger(__name__)

#: Exact-name lookup, ``{tag}`` substituted from the input.
SITE_TAG_EXACT: dict[str, str] = {
    "rule34": "https://api.rule34.xxx/index.php?page=dapi&s=tag&q=index&name={tag}",
    "gelbooru": "https://gelbooru.com/index.php?page=dapi&s=tag&q=index&name={tag}",
    "safebooru": "https://safebooru.org/index.php?page=dapi&s=tag&q=index&name={tag}",
    "xbooru": "https://xbooru.com/index.php?page=dapi&s=tag&q=index&name={tag}",
    "tbib": "https://tbib.org/index.php?page=dapi&s=tag&q=index&name={tag}",
    "konachan": "https://konachan.com/tag.json?name={tag}&order=count&limit=100",
    "konachan.net": "https://konachan.net/tag.json?name={tag}&order=count&limit=100",
    "yandere": "https://yande.re/tag.json?name={tag}&order=count&limit=100",
    "sakugabooru": "https://www.sakugabooru.com/tag.json?name={tag}&order=count&limit=100",
    "e621": "https://e621.net/tags.json?search%5Bname%5D={tag}&limit=5",
    "e926": "https://e926.net/tags.json?search%5Bname%5D={tag}&limit=5",
    "danbooru": "https://danbooru.donmai.us/tags.json?search%5Bname%5D={tag}&limit=5",
}

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_XML_EXACT = frozenset({"rule34", "gelbooru", "safebooru", "xbooru", "tbib"})
_AUTH_TAG_API = frozenset({"rule34", "gelbooru"})
CACHE_TTL = 7 * 24 * 3600.0
_META_PREFIXES = ("rating:", "order:", "status:", "score:", "sort:", "user:", "id:")

CROSS_ENGINE: dict[str, dict[str, str]] = {
    "1girl": {
        "zerochan": "Solo",
        "e621": "female",
        "e926": "female",
        "konachan": "long_hair",
        "konachan.net": "long_hair",
        "yandere": "dress",
    },
    "solo": {"zerochan": "Solo"},
    "1boy": {"zerochan": "Solo", "e621": "male", "e926": "male"},
    "2girls": {"zerochan": "Two Girls"},
    "3girls": {"zerochan": "Three Girls"},
    "multiple_girls": {"zerochan": "Multiple Girls"},
    "1girls": {"zerochan": "Solo"},
    # Ноги / обувь / чулки
    "feet": {"konachan": "barefoot", "konachan.net": "barefoot", "xbooru": "foot", "zerochan": "Feet"},
    "foot": {"konachan": "barefoot", "konachan.net": "barefoot", "yandere": "feet", "danbooru": "feet", "gelbooru": "feet", "rule34": "feet", "safebooru": "feet"},
    "toes": {"konachan": "barefoot", "konachan.net": "barefoot", "yandere": "feet", "xbooru": "feet"},
    "soles": {"konachan": "barefoot", "konachan.net": "barefoot", "yandere": "feet", "xbooru": "feet"},
    "thighhighs": {"xbooru": "thigh_highs", "zerochan": "Thighhighs"},
    "thigh_highs": {"konachan": "thighhighs", "konachan.net": "thighhighs", "yandere": "thighhighs", "danbooru": "thighhighs", "gelbooru": "thighhighs"},
    "knee_highs": {"konachan": "kneehighs", "konachan.net": "kneehighs", "yandere": "kneehighs", "xbooru": "kneehighs"},
    "pantyhose": {"xbooru": "stockings", "konachan": "stockings", "konachan.net": "stockings", "yandere": "stockings"},
    # Ушки / одежда / популярные теги
    "cat_ears": {"konachan": "nekomimi", "konachan.net": "nekomimi", "yandere": "nekomimi", "zerochan": "Cat Ears"},
    "nekomimi": {"xbooru": "cat_ears", "danbooru": "cat_ears", "gelbooru": "cat_ears"},
    "fox_ears": {"konachan": "kitsunemimi", "konachan.net": "kitsunemimi", "yandere": "kitsunemimi"},
    "bunny_ears": {"konachan": "usagimimi", "konachan.net": "usagimimi", "yandere": "usagimimi"},
    "school_uniform": {"konachan": "seifuku", "konachan.net": "seifuku", "yandere": "seifuku"},
    "large_breasts": {"konachan": "oppai", "konachan.net": "oppai", "yandere": "oppai", "xbooru": "big_boobs"},
    "breasts": {"xbooru": "boobs"},
    "video": {"konachan": "animated", "konachan.net": "animated", "yandere": "animated", "sakugabooru": "animated", "zerochan": "ova"},
}

_ALIAS_URLS: dict[str, str] = {
    "danbooru": "https://danbooru.donmai.us/tag_aliases.json?search%5Bantecedent_name%5D={tag}&limit=5",
    "e621": "https://e621.net/tag_aliases.json?search%5Bantecedent_name%5D={tag}&limit=5",
    "e926": "https://e926.net/tag_aliases.json?search%5Bantecedent_name%5D={tag}&limit=5",
}

MATCH_CUTOFF = 0.72
#: Exact matches with fewer posts than this are treated as micro-tags so
#: cross-engine / smart fallback can upgrade them to a real board tag.
MIN_EXACT_COUNT = 50

#: Generic suffix/modifier tokens skipped when splitting compound tags (e.g. ``foot_focus`` -> ``foot``).
_MODIFIER_TOKENS: frozenset[str] = frozenset({
    "focus",
    "view",
    "shot",
    "pose",
    "angle",
    "close",
    "up",
    "only",
    "back",
    "front",
    "side",
    "out",
    "of",
    "frame",
})

#: Base synonym chains tried during smart compound-tag fallback.
_BASE_SYNONYMS: dict[str, tuple[str, ...]] = {
    "foot": ("feet", "barefoot", "foot"),
    "feet": ("feet", "barefoot", "foot"),
    "toes": ("feet", "barefoot", "toes"),
    "soles": ("feet", "barefoot", "soles"),
    "ass": ("ass", "butt", "hips"),
    "butt": ("ass", "butt"),
    "boobs": ("breasts", "oppai", "boobs"),
    "breasts": ("breasts", "oppai", "boobs"),
    "thigh": ("thighs", "thighhighs"),
    "cat": ("nekomimi", "cat_ears", "catgirl"),
    "fox": ("kitsunemimi", "fox_ears", "foxgirl"),
    "bunny": ("usagimimi", "bunny_ears", "bunny_girl"),
    "school": ("seifuku", "school_uniform"),
}


def _db_path() -> Path:
    return default_db_path()


def _is_meta(tag: str) -> bool:
    return tag.lower().startswith(_META_PREFIXES)


def _normalized(name: str) -> str:
    return name.strip().lower().replace(" ", "_")


def _headers_for_provider(provider: str, settings: object | None = None) -> dict[str, str]:
    from ..providers import E621_USER_AGENT, zerochan_user_agent

    if provider == "zerochan":
        username = ""
        creds_fn = getattr(settings, "credentials_for", None)
        if callable(creds_fn):
            try:
                username = str((creds_fn("zerochan") or {}).get("login") or "").strip()
            except Exception:
                username = ""
        return {
            "User-Agent": zerochan_user_agent(username),
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.zerochan.net/",
        }
    if provider in ("e621", "e926"):
        return {"User-Agent": E621_USER_AGENT, "Accept": "application/json"}
    if provider == "xbooru":
        return dict(XBOORU_HEADERS)
    return {"User-Agent": USER_AGENT, "Accept": "application/json, application/xml, */*"}


def _similar(a: str, b: str) -> float:
    """Similarity in 0..1, ignoring the underscores boards disagree about."""
    left = canonical(a).replace("_", "")
    right = canonical(b).replace("_", "")
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    if left.startswith(right) or right.startswith(left):
        return 0.85
    shared = 0
    for x, y in zip(left, right, strict=False):
        if x != y:
            break
        shared += 1
    ratio = min(len(left), len(right)) / max(len(left), len(right))
    return min(0.8, (shared / max(len(left), len(right))) * 1.5 + ratio * 0.3)


class Unknown:
    """The board could not be asked — which is *not* 'the board has no such tag'."""


_UNKNOWN = Unknown()


@dataclass(slots=True)
class ResolvedTag:
    """One input tag and what the board will actually be searched for."""

    original: str
    resolved: str = ""
    #: board | cross-engine | alias | closest | typo | unchanged | missing | unknown
    how: str = "unchanged"
    candidates: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return bool(self.resolved)

    @property
    def unknown(self) -> bool:
        return self.how == "unknown"


@dataclass(slots=True)
class Resolution:
    """The whole tag list, ready to query, plus what could not be mapped."""

    tags: str
    items: list[ResolvedTag] = field(default_factory=list)

    @property
    def missing(self) -> list[ResolvedTag]:
        return [item for item in self.items if not item.ok and not item.unknown]

    @property
    def changed(self) -> list[ResolvedTag]:
        return [item for item in self.items if item.ok and item.resolved != item.original]

    def summary_lines(self) -> list[str]:
        lines: list[str] = []
        for item in self.changed:
            lines.append(f"   {item.original} -> {item.resolved}  ({item.how})")
        for item in self.missing:
            near = ", ".join(item.candidates[:3])
            hint = f" (closest: {near})" if near else ""
            lines.append(f"   {item.original}: not on this board{hint}")
        return lines


class TagCache:
    """Resolved tags, kept in the download database with a TTL."""

    def __init__(self, path: Path | str | None = None, *, ttl: float = CACHE_TTL) -> None:
        self._path = Path(path) if path else _db_path()
        self._ttl = ttl
        self._db: object | None = None
        self._lock = asyncio.Lock()
        self._ready = False

    async def __aenter__(self) -> TagCache:
        await self._connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _connect(self):
        import aiosqlite

        if self._db is not None:
            return self._db
        async with self._lock:
            if self._db is None:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                conn = await aiosqlite.connect(str(self._path))
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.execute("PRAGMA busy_timeout=5000")
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tag_resolutions (
                        provider    TEXT NOT NULL,
                        input_tag   TEXT NOT NULL,
                        resolved    TEXT NOT NULL,
                        how         TEXT NOT NULL,
                        resolved_at REAL NOT NULL,
                        PRIMARY KEY (provider, input_tag)
                    )
                    """
                )
                await conn.commit()
                self._db = conn
        return self._db

    async def get(self, provider: str, tag: str) -> tuple[str, str] | None:
        db = await self._connect()
        cursor = await db.execute(
            "SELECT resolved, how, resolved_at FROM tag_resolutions WHERE provider = ? AND input_tag = ?",
            (provider, _normalized(tag)),
        )
        try:
            row = await cursor.fetchone()
        finally:
            await cursor.close()
        if row is None:
            return None
        resolved, how, resolved_at = row
        if time.time() - float(resolved_at) > self._ttl:
            return None
        return str(resolved), str(how)

    async def put(self, provider: str, tag: str, resolved: str, how: str) -> None:
        db = await self._connect()
        async with self._lock:
            await db.execute(
                """
                INSERT INTO tag_resolutions (provider, input_tag, resolved, how, resolved_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(provider, input_tag)
                DO UPDATE SET resolved = excluded.resolved,
                              how = excluded.how,
                              resolved_at = excluded.resolved_at
                """,
                (provider, _normalized(tag), resolved, how, time.time()),
            )
            await db.commit()

    async def put_missing(self, provider: str, tag: str) -> None:
        await self.put(provider, tag, "", "missing")

    async def clear(self) -> int:
        db = await self._connect()
        async with self._lock:
            cursor = await db.execute("DELETE FROM tag_resolutions")
            await db.commit()
            return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

    async def close(self) -> None:
        async with self._lock:
            if self._db is not None:
                await self._db.close()
                self._db = None


class TagResolver:
    """Resolve tags against whichever board is about to be queried."""

    def __init__(
        self,
        settings: object | None = None,
        *,
        cache: TagCache | None = None,
        timeout: float = 15.0,
        user_aliases: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self._settings = settings
        self._cache = cache or TagCache()
        self._timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self._resolver: DoHResolver | None = None
        self._user_aliases = user_aliases if user_aliases is not None else load_tag_aliases()

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            proxy = getattr(self._settings, "proxy", None) or None
            self._resolver = DoHResolver(proxy=proxy)
            connector, session_proxy = build_connector(proxy, self._resolver, limit=16)
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout, connect=5, sock_read=10),
                connector=connector,
                proxy=session_proxy,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        if self._resolver is not None:
            await self._resolver.close()
            self._resolver = None
        await self._cache.close()

    def _auth_params(self, provider: str) -> str:
        if provider not in _AUTH_TAG_API:
            return ""
        creds = getattr(self._settings, "credentials_for", None)
        if creds is None:
            return ""
        try:
            pairs = creds(provider) or {}
        except Exception:
            return ""
        return "".join(f"&{quote_plus(str(k))}={quote_plus(str(v))}" for k, v in pairs.items() if v)

    async def _get_json(self, url: str, provider: str = "") -> object | Unknown | None:
        headers = _headers_for_provider(provider, self._settings) if provider else None
        try:
            session = await self._http()
            async with session.get(url, headers=headers) as response:
                if response.status != 200:
                    LOG.debug("tag API %s answered HTTP %d", redact_url(url), response.status)
                    return _UNKNOWN
                text = await response.text()
        except (TimeoutError, aiohttp.ClientError) as exc:
            LOG.debug("tag API %s failed: %s", redact_url(url), exc)
            return _UNKNOWN
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    async def exact_tag(self, provider: str, tag: str) -> str | Unknown | None:
        name, _count = await self._exact_tag_with_count(provider, tag)
        return name

    async def _exact_tag_with_count(self, provider: str, tag: str) -> tuple[str | Unknown | None, int | None]:
        if provider == "zerochan":
            return await self._zerochan_tag(tag), None
        template = SITE_TAG_EXACT.get(provider)
        if not template:
            return None, None
        url = template.format(tag=quote_plus(_normalized(tag))) + self._auth_params(provider)
        if provider in _XML_EXACT:
            return await self._exact_from_xml(url, tag, provider)
        payload = await self._get_json(url, provider)
        if isinstance(payload, Unknown):
            return payload, None
        items = payload.get("tags") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return None, None
        wanted = _normalized(tag)
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("tag") or item.get("tag_name")
            if name and _normalized(str(name)) == wanted:
                raw_cnt = item.get("count") if "count" in item else item.get("post_count")
                try:
                    cnt = int(raw_cnt) if raw_cnt is not None else None
                except (TypeError, ValueError):
                    cnt = None
                return str(name).strip().lower(), cnt
        return None, None

    async def _zerochan_tag(self, tag: str) -> str | Unknown | None:
        session = await self._http()
        path = quote_plus(tag.strip().replace("_", " "))
        url = f"https://www.zerochan.net/{path}?json&l=1"
        try:
            async with session.get(
                url, headers=_headers_for_provider("zerochan", self._settings), allow_redirects=False
            ) as response:
                if response.status in REDIRECT_STATUSES:
                    location = response.headers.get("Location", "")
                    target = urlsplit(location).path.rsplit("/", 1)[-1]
                    return unquote(target).replace("+", " ").strip().lower() or None
                if response.status in (200, 500):
                    return tag.strip().lower()
        except (TimeoutError, aiohttp.ClientError) as exc:
            LOG.debug("zerochan tag lookup failed for %s: %s", tag, exc)
            return _UNKNOWN
        return None

    async def _exact_from_xml(self, url: str, tag: str, provider: str = "") -> tuple[str | Unknown | None, int | None]:
        import xml.etree.ElementTree as ET

        headers = _headers_for_provider(provider, self._settings) if provider else None
        try:
            session = await self._http()
            async with session.get(url, headers=headers) as response:
                if response.status != 200:
                    LOG.debug("tag API %s answered HTTP %d", redact_url(url), response.status)
                    return _UNKNOWN, None
                text = await response.text()
        except (TimeoutError, aiohttp.ClientError):
            return _UNKNOWN, None
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return None, None
        wanted = _normalized(tag)
        for item in root.iter("tag"):
            name = item.get("name") or item.findtext("name") or ""
            if _normalized(str(name)) == wanted:
                raw_cnt = item.get("count") or item.findtext("count")
                try:
                    cnt = int(raw_cnt) if raw_cnt is not None else None
                except (TypeError, ValueError):
                    cnt = None
                return str(name).strip().lower(), cnt
        return None, None

    async def board_tags(self, provider: str, tag: str) -> list[tuple[str, int]]:
        pattern = SITE_TAG_API.get(provider)
        if not pattern:
            return []
        query_prefix = tag.replace("_", " ") if provider == "zerochan" else tag.replace(" ", "_")
        url = pattern.format(prefix=quote_plus(query_prefix)) + self._auth_params(provider)
        if provider in _XML_EXACT:
            return await self._board_tags_xml(url, provider)
        payload = await self._get_json(url, provider)
        items = payload.get("tags") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return []
        found: list[tuple[str, int]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("tag") or item.get("tag_name")
            if not name:
                continue
            count = item.get("count") or item.get("post_count") or 0
            try:
                found.append((str(name).strip().lower(), int(count)))
            except (TypeError, ValueError):
                found.append((str(name).strip().lower(), 0))
        return found

    async def _board_tags_xml(self, url: str, provider: str) -> list[tuple[str, int]]:
        import xml.etree.ElementTree as ET

        try:
            session = await self._http()
            async with session.get(url, headers=_headers_for_provider(provider, self._settings)) as response:
                if response.status != 200:
                    return []
                text = await response.text()
        except (TimeoutError, aiohttp.ClientError):
            return []
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return []
        found: list[tuple[str, int]] = []
        for item in root.iter("tag"):
            name = item.get("name") or item.findtext("name") or ""
            if not name:
                continue
            raw_count = item.get("count") or item.findtext("count") or "0"
            try:
                found.append((str(name).strip().lower(), int(raw_count)))
            except (TypeError, ValueError):
                found.append((str(name).strip().lower(), 0))
        return found

    async def _alias_of(self, provider: str, tag: str) -> str | None:
        template = _ALIAS_URLS.get(provider)
        if not template:
            return None
        payload = await self._get_json(template.format(tag=quote_plus(_normalized(tag))), provider)
        if not isinstance(payload, list):
            return None
        wanted = _normalized(tag)
        for item in payload:
            if not isinstance(item, dict):
                continue
            antecedent = item.get("antecedent_name")
            consequent = item.get("consequent_name")
            if not antecedent or not consequent:
                continue
            if _normalized(str(antecedent)) == wanted:
                return str(consequent).strip().lower()
        return None

    async def resolve_tag(self, provider: str, tag: str) -> ResolvedTag:
        """One tag, resolved for one board, cache first."""
        clean = tag.strip()
        if not clean or _is_meta(clean):
            return ResolvedTag(original=clean, resolved=clean, how="unchanged")

        if clean.startswith("-") and len(clean) > 1:
            inner_raw = clean[1:]
            if _is_meta(inner_raw):
                return ResolvedTag(original=clean, resolved=clean, how="unchanged")
            inner = await self.resolve_tag(provider, inner_raw)
            if inner.unknown:
                return ResolvedTag(original=clean, resolved=clean, how="unknown")
            if inner.ok:
                return ResolvedTag(
                    original=clean,
                    resolved=f"-{inner.resolved}",
                    how=inner.how,
                    candidates=inner.candidates,
                )
            return ResolvedTag(original=clean, resolved="", how="missing", candidates=inner.candidates)

        # User aliases (~/.config/bdl/tag_aliases.json) always take top priority
        # and bypass stale cached ``missing`` entries immediately.
        user_mapped = lookup_user_alias(provider, clean, self._user_aliases)
        if user_mapped:
            return ResolvedTag(original=clean, resolved=user_mapped, how="user-alias")

        key = _normalized(clean)
        cached = await self._cache.get(provider, key)
        if cached is not None:
            resolved, how = cached
            return ResolvedTag(original=clean, resolved=resolved, how=how)

        answer = await self._resolve_uncached(provider, clean)
        if answer.unknown:
            LOG.debug("could not ask %s about %r; leaving it as typed", provider, clean)
        elif answer.ok:
            await self._cache.put(provider, key, answer.resolved, answer.how)
        else:
            await self._cache.put_missing(provider, key)
        return answer

    async def _resolve_uncached(self, provider: str, tag: str) -> ResolvedTag:
        variants = {tag.strip().lower(), _normalized(tag)}

        # Known stray/empty tags on Konachan/Moebooru where tag.json reports a small
        # count but post.json returns empty or stray results (1girl on Moebooru, feet on Konachan).
        _force_cross = (
            (provider in ("konachan", "konachan.net", "yandere") and "1girl" in variants)
            or (provider in ("konachan", "konachan.net") and "feet" in variants)
        )
        if _force_cross:
            for variant in variants:
                mapped = CROSS_ENGINE.get(variant, {}).get(provider)
                if mapped:
                    return ResolvedTag(original=tag, resolved=mapped, how="cross-engine")

        # 1. exact match on the board itself.
        exact, exact_count = await self._exact_tag_with_count(provider, tag)
        if isinstance(exact, Unknown):
            return ResolvedTag(original=tag, resolved=tag, how="unknown")
        micro_exact: str | None = None
        if exact:
            if exact_count is None or exact_count >= MIN_EXACT_COUNT:
                return ResolvedTag(original=tag, resolved=exact, how="board")
            micro_exact = exact

        # 2. cross-engine table.
        for variant in variants:
            mapped = CROSS_ENGINE.get(variant, {}).get(provider)
            if mapped:
                return ResolvedTag(original=tag, resolved=mapped, how="cross-engine")

        # 3. the board's own alias table.
        alias = await self._alias_of(provider, tag)
        if alias:
            return ResolvedTag(original=tag, resolved=alias, how="alias")

        # 4. closest tag on the board by count + similarity.
        board = await self.board_tags(provider, tag)
        ranked = sorted(board, key=lambda pair: pair[1], reverse=True)
        candidates = tuple(name for name, _count in ranked[:5])
        if micro_exact is None:
            best, best_score = "", 0.0
            for name, _count in ranked:
                score = _similar(tag, name)
                if score > best_score:
                    best, best_score = name, score
            if best and best_score >= MATCH_CUTOFF:
                return ResolvedTag(original=tag, resolved=best, how="closest", candidates=candidates)

        # 5. smart compound-tag & synonym fallback (e.g. foot_focus -> foot -> barefoot/feet).
        smart = await self._smart_fallback(provider, tag)
        if smart:
            return ResolvedTag(original=tag, resolved=smart, how="fallback", candidates=candidates)

        # If the board had a low-count exact match and no stronger fallback existed, keep it.
        if micro_exact is not None:
            return ResolvedTag(original=tag, resolved=micro_exact, how="board", candidates=candidates)

        return ResolvedTag(original=tag, resolved="", how="missing", candidates=candidates)

    async def _smart_fallback(self, provider: str, tag: str) -> str | None:
        """Split compound tags on ``_``/``-`` and probe synonyms via the board's tag API."""
        parts = [p for p in _normalized(tag).replace("-", "_").split("_") if len(p) >= 3]
        if not parts:
            return None

        stems = [p for p in parts if p not in _MODIFIER_TOKENS]
        if not stems:
            stems = parts

        probe_list: list[str] = []
        seen_probes: set[str] = set()

        def _add_probe(cand: str) -> None:
            norm = _normalized(cand)
            if norm and norm != _normalized(tag) and norm not in seen_probes:
                seen_probes.add(norm)
                probe_list.append(cand)

        for stem in stems:
            mapped = CROSS_ENGINE.get(stem, {}).get(provider)
            if mapped:
                _add_probe(mapped)
            for syn in _BASE_SYNONYMS.get(stem, (stem,)):
                syn_mapped = CROSS_ENGINE.get(syn, {}).get(provider)
                if syn_mapped:
                    _add_probe(syn_mapped)
                _add_probe(syn)

        for cand in probe_list[:6]:
            exact, exact_count = await self._exact_tag_with_count(provider, cand)
            if isinstance(exact, str) and exact and (exact_count is None or exact_count >= MIN_EXACT_COUNT):
                return exact
            board = await self.board_tags(provider, cand)
            ranked = sorted(
                ((name, cnt) for name, cnt in board if cnt > 0),
                key=lambda pair: pair[1],
                reverse=True,
            )
            norm_cand = _normalized(cand)
            for name, _cnt in ranked:
                if _normalized(name) == norm_cand:
                    return name
            for name, _cnt in ranked:
                if _normalized(name).startswith(norm_cand):
                    return name
        return None

    async def resolve(self, provider: str, tags: str) -> Resolution:
        """A whole tag string, resolved tag by tag, order preserved."""
        items: list[ResolvedTag] = []
        raw_chunks = [part.strip() for part in tags.split(",") if part.strip()] if (
            provider == "zerochan" and "," in tags
        ) else tags.split()
        for chunk in raw_chunks:
            items.append(await self.resolve_tag(provider, chunk))
        kept = [item.resolved for item in items if item.ok]
        # Preserve multi-word Zerochan tags (e.g. "Two Girls") without splitting on spaces.
        joined = ",".join(tag.replace(" ", "+") for tag in kept) if provider == "zerochan" else " ".join(kept)
        return Resolution(tags=joined, items=items)


async def resolve_for_providers(
    providers: list[str],
    tags: str,
    *,
    settings: object | None = None,
    cache: TagCache | None = None,
) -> dict[str, Resolution]:
    """Resolve the same tag string for several boards at once."""
    resolver = TagResolver(settings, cache=cache)
    try:
        results = await asyncio.gather(
            *(resolver.resolve(provider, tags) for provider in providers),
            return_exceptions=True,
        )
    finally:
        await resolver.close()

    out: dict[str, Resolution] = {}
    for provider, result in zip(providers, results, strict=True):
        if isinstance(result, BaseException):
            LOG.warning("tag resolution failed for %s: %s", provider, result)
            out[provider] = Resolution(tags=tags)
        else:
            out[provider] = result
    return out
