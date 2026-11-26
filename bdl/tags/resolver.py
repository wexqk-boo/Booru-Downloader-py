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
from urllib.parse import quote_plus, unquote

import aiohttp

from .. import USER_AGENT, XBOORU_HEADERS
from ..config import default_db_path
from ..filters import canonical
from ..net.doh import DoHResolver
from .store import SITE_TAG_API

LOG = logging.getLogger(__name__)

#: Exact-name lookup, ``{tag}`` substituted from the input.
SITE_TAG_EXACT: dict[str, str] = {
    "rule34": "https://api.rule34.xxx/index.php?page=dapi&s=tag&q=index&name={tag}",
    "gelbooru": "https://gelbooru.com/index.php?page=dapi&s=tag&q=index&name={tag}",
    "safebooru": "https://safebooru.org/index.php?page=dapi&s=tag&q=index&name={tag}",
    "xbooru": "https://xbooru.com/index.php?page=dapi&s=tag&q=index&name={tag}",
    "tbib": "https://tbib.org/index.php?page=dapi&s=tag&q=index&name={tag}",
    "konachan": "https://konachan.com/tag.json?name={tag}&limit=100",
    "konachan.net": "https://konachan.net/tag.json?name={tag}&limit=100",
    "yandere": "https://yande.re/tag.json?name={tag}&limit=100",
    "sakugabooru": "https://www.sakugabooru.com/tag.json?name={tag}&limit=100",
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
    "1girl": {"zerochan": "Solo", "e621": "female", "e926": "female"},
    "solo": {"zerochan": "Solo"},
    "1boy": {"zerochan": "Solo", "e621": "male", "e926": "male"},
    "2girls": {"zerochan": "Two Girls"},
    "3girls": {"zerochan": "Three Girls"},
    "multiple_girls": {"zerochan": "Multiple Girls"},
    "1girls": {"zerochan": "Solo"},
}

_ALIAS_URLS: dict[str, str] = {
    "danbooru": "https://danbooru.donmai.us/tag_aliases.json?search%5Bantecedent_name%5D={tag}&limit=5",
    "e621": "https://e621.net/tag_aliases.json?search%5Bantecedent_name%5D={tag}&limit=5",
    "e926": "https://e926.net/tag_aliases.json?search%5Bantecedent_name%5D={tag}&limit=5",
}

MATCH_CUTOFF = 0.72


def _db_path() -> Path:
    return default_db_path()


def _is_meta(tag: str) -> bool:
    return tag.lower().startswith(_META_PREFIXES)


def _normalized(name: str) -> str:
    return name.strip().lower().replace(" ", "_")


def _headers_for_provider(provider: str) -> dict[str, str]:
    from ..providers import E621_USER_AGENT, ZEROCHAN_USER_AGENT

    if provider == "zerochan":
        return {
            "User-Agent": ZEROCHAN_USER_AGENT,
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
        self._ready = False

    async def _connect(self):
        import aiosqlite

        if self._db is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._db = await aiosqlite.connect(str(self._path))
            await self._db.execute(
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
            await self._db.commit()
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
        cursor = await db.execute("DELETE FROM tag_resolutions")
        await db.commit()
        return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

    async def close(self) -> None:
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
    ) -> None:
        self._settings = settings
        self._cache = cache or TagCache()
        self._timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self._resolver: DoHResolver | None = None

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            proxy = getattr(self._settings, "proxy", None) or None
            self._resolver = DoHResolver(proxy=proxy)
            connector = aiohttp.TCPConnector(
                limit=16, ttl_dns_cache=300, enable_cleanup_closed=True, resolver=self._resolver
            )
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout, connect=5, sock_read=10),
                connector=connector,
                proxy=proxy,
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
        headers = _headers_for_provider(provider) if provider else None
        try:
            session = await self._http()
            async with session.get(url, headers=headers) as response:
                if response.status != 200:
                    LOG.debug("tag API %s answered HTTP %d", url, response.status)
                    return _UNKNOWN
                text = await response.text()
        except (TimeoutError, aiohttp.ClientError) as exc:
            LOG.debug("tag API %s failed: %s", url, exc)
            return _UNKNOWN
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    async def exact_tag(self, provider: str, tag: str) -> str | Unknown | None:
        if provider == "zerochan":
            return await self._zerochan_tag(tag)
        template = SITE_TAG_EXACT.get(provider)
        if not template:
            return None
        url = template.format(tag=quote_plus(_normalized(tag))) + self._auth_params(provider)
        if provider in _XML_EXACT:
            return await self._exact_from_xml(url, tag, provider)
        payload = await self._get_json(url, provider)
        if isinstance(payload, Unknown):
            return payload
        items = payload.get("tags") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return None
        wanted = _normalized(tag)
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("tag") or item.get("tag_name")
            if name and _normalized(str(name)) == wanted:
                return str(name).strip().lower()
        return None

    async def _zerochan_tag(self, tag: str) -> str | Unknown | None:
        session = await self._http()
        path = quote_plus(tag.strip().replace("_", " "))
        url = f"https://www.zerochan.net/{path}?json&l=1"
        try:
            async with session.get(url, headers=_headers_for_provider("zerochan"), allow_redirects=False) as response:
                if response.status in REDIRECT_STATUSES:
                    location = response.headers.get("Location", "")
                    target = location.rsplit("/", 1)[-1]
                    return unquote(target).replace("+", " ").strip().lower() or None
                if response.status in (200, 500):
                    return tag.strip().lower()
        except (TimeoutError, aiohttp.ClientError) as exc:
            LOG.debug("zerochan tag lookup failed for %s: %s", tag, exc)
            return _UNKNOWN
        return None

    async def _exact_from_xml(self, url: str, tag: str, provider: str = "") -> str | Unknown | None:
        import xml.etree.ElementTree as ET

        headers = _headers_for_provider(provider) if provider else None
        try:
            session = await self._http()
            async with session.get(url, headers=headers) as response:
                if response.status != 200:
                    LOG.debug("tag API %s answered HTTP %d", url, response.status)
                    return _UNKNOWN
                text = await response.text()
        except (TimeoutError, aiohttp.ClientError):
            return _UNKNOWN
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return None
        wanted = _normalized(tag)
        for item in root.iter("tag"):
            name = item.get("name") or item.findtext("name") or ""
            if _normalized(str(name)) == wanted:
                return str(name).strip().lower()
        return None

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
            async with session.get(url, headers=_headers_for_provider(provider)) as response:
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

        # 1. exact match on the board itself.
        exact = await self.exact_tag(provider, tag)
        if isinstance(exact, Unknown):
            return ResolvedTag(original=tag, resolved=tag, how="unknown")
        if exact:
            return ResolvedTag(original=tag, resolved=exact, how="board")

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
        best, best_score = "", 0.0
        for name, _count in ranked:
            score = _similar(tag, name)
            if score > best_score:
                best, best_score = name, score
        if best and best_score >= MATCH_CUTOFF:
            return ResolvedTag(original=tag, resolved=best, how="closest", candidates=candidates)

        return ResolvedTag(original=tag, resolved="", how="missing", candidates=candidates)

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
