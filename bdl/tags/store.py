"""Local Danbooru tag database and native per-site tag search.

Rows in the Danbooru CSV look like ``name,count,category,"aliases"``. The CSV
is cached in ``~/.local/share/bdl/danbooru-tags.csv`` and refreshed once per
``REFRESH_TTL``; per-site prefix queries hit each board's own tag API with DoH
and a 24-hour disk cache.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

import aiohttp

from .. import USER_AGENT, XBOORU_HEADERS
from ..config import atomic_write_text, load_proxy, load_zerochan_username, xdg_cache_home, xdg_data_home
from ..net.doh import DoHResolver, build_connector

LOG = logging.getLogger(__name__)

DB_URL = "https://raw.githubusercontent.com/DominikDoom/a1111-sd-webui-tagcomplete/main/tags/danbooru.csv"
REFRESH_TTL = 7 * 24 * 3600  # 7 days
DOWNLOAD_TIMEOUT = 90

_db_cache: tuple[float, TagData] | None = None


@dataclass(slots=True)
class TagData:
    names: list[str]
    counts: list[int]
    aliases: dict[str, str]


def cache_dir() -> Path:
    return xdg_cache_home() / "bdl"


def db_path() -> Path:
    return xdg_data_home() / "bdl" / "danbooru-tags.csv"


def _headers_for_site(provider_key: str) -> dict[str, str]:
    from ..providers import E621_USER_AGENT, zerochan_user_agent

    if provider_key == "xbooru":
        return dict(XBOORU_HEADERS)
    if provider_key == "zerochan":
        return {
            "User-Agent": zerochan_user_agent(load_zerochan_username()),
            "Referer": "https://www.zerochan.net/",
            "Accept": "*/*",
        }
    if provider_key in ("e621", "e926"):
        return {"User-Agent": E621_USER_AGENT, "Accept": "application/json"}
    return {"User-Agent": USER_AGENT, "Accept": "application/json, application/xml, text/plain, */*"}


def open_tag_session(proxy: str = "", timeout: float = 15.0) -> tuple[aiohttp.ClientSession, DoHResolver]:
    """Create an ``aiohttp.ClientSession`` backed by ``DoHResolver`` for tag lookups."""
    resolver = DoHResolver(proxy=proxy or None)
    connector, session_proxy = build_connector(proxy or None, resolver, limit=12)
    session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=timeout, connect=5, sock_read=10),
        connector=connector,
        proxy=session_proxy,
    )
    return session, resolver


async def _download(path: Path, session: aiohttp.ClientSession) -> bool:
    """Download the CSV via aiohttp; True on success."""
    try:
        async with session.get(DB_URL, headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status != 200:
                LOG.warning("Tag database: HTTP %s", resp.status)
                return False

            flush_at = 2 * 1024 * 1024
            buffer = bytearray()
            with open(path, "wb") as fh:
                async for chunk in resp.content.iter_chunked(1 << 16):
                    buffer.extend(chunk)
                    if len(buffer) >= flush_at:
                        await asyncio.to_thread(fh.write, bytes(buffer))
                        buffer.clear()
                if buffer:
                    await asyncio.to_thread(fh.write, bytes(buffer))
        LOG.info("Danbooru tag database downloaded: %s", path)
        return True
    except (TimeoutError, aiohttp.ClientError, OSError) as exc:
        LOG.warning("Failed to download the tag database: %s", exc)
        return False


def parse_csv(path: Path) -> TagData:
    names: list[str] = []
    counts: list[int] = []
    aliases: dict[str, str] = {}
    with open(path, newline="", encoding="utf-8", errors="replace") as fh:
        for row in csv.reader(fh):
            if not row or not row[0].strip():
                continue
            name = row[0].strip().lower()
            count = 0
            if len(row) > 2 and row[2].strip().lstrip("-").isdigit():
                count = int(row[2])
            names.append(name)
            counts.append(count)
            if len(row) > 3 and row[3]:
                for alias in row[3].split(","):
                    alias = alias.strip().lower()
                    if alias:
                        aliases.setdefault(alias, name)
    return TagData(names=names, counts=counts, aliases=aliases)


async def ensure_db(force: bool = False) -> Path | None:
    """Make sure the database is present and fresh; returns its path or None."""
    path = db_path()
    stale = False
    if path.is_file():
        age = time.time() - path.stat().st_mtime
        stale = age > REFRESH_TTL
    if force or not path.is_file() or stale:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        session, resolver = open_tag_session(proxy=load_proxy(), timeout=DOWNLOAD_TIMEOUT)
        try:
            ok = await _download(tmp, session)
        finally:
            await session.close()
            await resolver.close()
        if ok:
            tmp.replace(path)
        elif not path.is_file():
            return None
        else:
            tmp.unlink(missing_ok=True)
    return path if path.is_file() else None


async def load_db(refresh: bool = False) -> TagData | None:
    """Load the database (cached); None if unavailable."""
    global _db_cache
    now = time.monotonic()
    if _db_cache is not None and now - _db_cache[0] < 60 and not refresh:
        return _db_cache[1]
    path = await ensure_db(force=refresh) if refresh else await ensure_db()
    if path is None:
        return None
    data = await _load_or_dump(path)
    _db_cache = (now, data)
    return data


def _json_cache_path(path: Path) -> Path:
    return path.with_suffix(".json")


def _dump_data(path: Path, key: tuple[int, int]) -> TagData | None:
    """Parse the CSV and write ``(key, TagData)`` to a JSON cache next to it."""
    data = parse_csv(path)
    cache_file = _json_cache_path(path)
    payload = {
        "key": list(key),
        "names": data.names,
        "counts": data.counts,
        "aliases": data.aliases,
    }
    with contextlib.suppress(OSError):
        atomic_write_text(cache_file, json.dumps(payload, ensure_ascii=False), prefix=".tag-cache-")
    # Remove legacy pickle cache if present.
    path.with_suffix(".pkl").unlink(missing_ok=True)
    return data


async def _load_or_dump(path: Path) -> TagData | None:
    """Load from JSON cache when the CSV is unchanged, otherwise parse and re-dump."""
    cache_file = _json_cache_path(path)
    stat = path.stat()
    key = (stat.st_mtime_ns, stat.st_size)
    try:
        if cache_file.is_file():
            raw = await asyncio.to_thread(cache_file.read_text, "utf-8")
            cached = json.loads(raw)
            if (
                isinstance(cached, dict)
                and cached.get("key") == list(key)
                and isinstance(cached.get("names"), list)
                and isinstance(cached.get("counts"), list)
                and isinstance(cached.get("aliases"), dict)
            ):
                return TagData(
                    names=cached["names"],
                    counts=cached["counts"],
                    aliases=cached["aliases"],
                )
    except (OSError, ValueError, TypeError):
        pass
    return await asyncio.to_thread(_dump_data, path, key)


def db_hints(data: TagData, prefix: str, limit: int = 10) -> list[str]:
    """Name and alias matches, ordered by popularity."""
    if not prefix:
        return []
    seen: dict[str, int] = {}
    for name in data.names:
        if name.startswith(prefix) and name not in seen:
            seen[name] = 0
    for alias, name in data.aliases.items():
        if alias.startswith(prefix) and name not in seen:
            seen[name] = 0
    if not seen:
        return []
    count_index = {name: count for name, count in zip(data.names, data.counts, strict=True)}
    ranked = sorted(seen, key=lambda name: count_index.get(name, 0), reverse=True)
    return ranked[:limit]


def db_popular(data: TagData, limit: int = 25) -> list[str]:
    """Random sample from the top-ranked popular tags (post count)."""
    import random

    if not data.names:
        return []
    ordered = sorted(zip(data.names, data.counts, strict=True), key=lambda pair: pair[1], reverse=True)
    pool_size = max(limit * 20, 500)
    top = [name for name, _ in ordered[:pool_size]]
    return random.sample(top, min(limit, len(top)))


# --- Native board tag lists (live prefix search) ---
# {prefix} is substituted from user input. Gelbooru-family boards use a
# percent wildcard and answer with dapi XML.
SITE_TAG_API: dict[str, str] = {
    "rule34": "https://api.rule34.xxx/index.php?page=dapi&s=tag&q=index&name_pattern={prefix}%&orderby=count&limit=25",
    "gelbooru": "https://gelbooru.com/index.php?page=dapi&s=tag&q=index&name_pattern={prefix}%&orderby=count&limit=25",
    "safebooru": "https://safebooru.org/index.php?page=dapi&s=tag&q=index&name_pattern={prefix}%&orderby=count&limit=25",
    "xbooru": "https://xbooru.com/index.php?page=dapi&s=tag&q=index&name_pattern={prefix}%&orderby=count&limit=25",
    "tbib": "https://tbib.org/index.php?page=dapi&s=tag&q=index&name_pattern={prefix}%&orderby=count&limit=25",
    # moebooru
    "konachan": "https://konachan.com/tag.json?name={prefix}*&order=count&limit=25",
    "konachan.net": "https://konachan.net/tag.json?name={prefix}*&order=count&limit=25",
    "yandere": "https://yande.re/tag.json?name={prefix}*&order=count&limit=25",
    "sakugabooru": "https://www.sakugabooru.com/tag.json?name={prefix}*&order=count&limit=25",
    # e621/e926 & danbooru
    "e621": "https://e621.net/tags.json?search[name_matches]={prefix}*&search[order]=count&limit=25",
    "e926": "https://e926.net/tags.json?search[name_matches]={prefix}*&search[order]=count&limit=25",
    "danbooru": "https://danbooru.donmai.us/tags.json?search[name_matches]={prefix}*&search[order]=count&limit=25",
    # zerochan
    "zerochan": "https://www.zerochan.net/suggest?q={prefix}&limit=25",
}

# Sources that need credentials from .env
_SITE_TAG_AUTH = frozenset({"rule34", "gelbooru"})


def _parse_site_tags_xml(text: str) -> list[str]:
    """Parse dapi XML (<tags><tag name="..."> or <tag><name>...</name>)."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    names: list[str] = []
    for item in root.iter("tag"):
        name = item.get("name") or item.findtext("name")
        if name:
            names.append(name.strip().lower())
    return names


def _parse_zerochan_suggest(text: str) -> list[str]:
    """Parse Zerochan's pipe-delimited suggest lines (``Name|Type|...``)."""
    names: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        name = line.split("|", 1)[0].strip()
        if name:
            names.append(name)
    return names


def _parse_site_tags(payload: object) -> list[str]:
    """Extract tag names from a board JSON response (several shapes)."""
    names: list[str] = []
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                name = item.get("name") or item.get("tag") or item.get("tag_name")
                if name:
                    names.append(str(name).strip().lower())
            elif isinstance(item, str) and item.strip():
                names.append(item.strip())
    elif isinstance(payload, dict):
        tags = payload.get("tags") or payload.get("suggestions")
        if isinstance(tags, list):
            for item in tags:
                if isinstance(item, dict) and item.get("name"):
                    names.append(str(item["name"]).strip().lower())
                elif isinstance(item, str) and item.strip():
                    names.append(item.strip())
    return names


async def fetch_site_tags(
    provider_key: str,
    session: aiohttp.ClientSession,
    prefix: str = "",
    creds: dict[str, str] | None = None,
) -> list[str]:
    """Live tag prefix search on a board (with an on-disk cache)."""
    prefix = (prefix or "").strip().lower()
    if not prefix:
        return []
    url = SITE_TAG_API.get(provider_key)
    if not url:
        return []
    query_prefix = prefix.replace("_", " ") if provider_key == "zerochan" else prefix
    url = url.format(prefix=quote_plus(query_prefix))
    if provider_key in _SITE_TAG_AUTH and creds:
        for key, value in creds.items():
            if value:
                url += f"&{key}={quote_plus(value)}"

    safe_prefix = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in prefix[:24])
    base_cache_dir = cache_dir()
    cache = base_cache_dir / f"site-tags-{provider_key}-{safe_prefix}.json"
    legacy_cache = base_cache_dir / f"site-tags-{provider_key}-{safe_prefix}.cache"
    now = time.time()
    try:
        if cache.is_file() and now - cache.stat().st_mtime < 24 * 3600:
            raw = await asyncio.to_thread(cache.read_text, "utf-8")
            cached = json.loads(raw)
            if isinstance(cached, list):
                return [str(x) for x in cached]
    except (OSError, ValueError):
        pass
    try:
        async with session.get(url, headers=_headers_for_site(provider_key)) as resp:
            if resp.status != 200:
                LOG.warning("Native tags %s: HTTP %s", provider_key, resp.status)
                return []
            text = await resp.text()
        stripped = text.lstrip()
        if stripped.startswith("<"):
            names = list(dict.fromkeys(_parse_site_tags_xml(text)))
        elif stripped.startswith(("{", "[")):
            payload = json.loads(text)
            names = list(dict.fromkeys(_parse_site_tags(payload)))
        elif provider_key == "zerochan":
            names = list(dict.fromkeys(_parse_zerochan_suggest(text)))
        else:
            names = []
        if names:
            await asyncio.to_thread(
                atomic_write_text,
                cache,
                json.dumps(names, ensure_ascii=False),
                prefix=".site-tags-",
            )
            legacy_cache.unlink(missing_ok=True)
        return names
    except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
        LOG.warning("Native tags %s unavailable: %s", provider_key, exc)
        return []
