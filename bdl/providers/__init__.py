"""Sources for the CLI — a self-contained registry.

Gelbooru, rule34, xbooru, safebooru, danbooru, konachan and yandere are the
base sources. Tbib, e621, e926, konachan.net, sakugabooru and
zerochan were added separately.
"""

from __future__ import annotations

from urllib.parse import quote_plus

from .. import REPO_SLUG, __version__
from ..models import Post
from .base import Provider, ProviderError, QueryPlan, _absolute, _to_int
from .client import ProviderClient, ProviderResult

#: Boards whose key is spelled without the dot in their registry name, so
#: ``konachan.net`` can still read ``KONACHAN_NET_API_KEY``. Without this the
#: credentials loader looked for ``KONACHAN.NET_API_KEY`` and silently found
#: nothing — the board was queried anonymously while the user's key sat unused.
CREDENTIAL_PREFIXES: dict[str, str] = {
    "konachan.net": "KONACHAN_NET",
}

#: Zerochan asks that a client identify itself with a project name and, for
#: rate-limit purposes, an account. See https://www.zerochan.net/api.
ZEROCHAN_USER_AGENT = f"bdl/{__version__} (+https://{REPO_SLUG})"


def zerochan_user_agent(username: str = "") -> str:
    """Build Zerochan User-Agent with optional username (``Project - Username``)."""
    clean = username.strip()
    if clean:
        return f"bdl/{__version__} - {clean} (+https://{REPO_SLUG})"
    return ZEROCHAN_USER_AGENT

#: e621/e926 require a descriptive User-Agent with project and maintainer info.
E621_USER_AGENT = f"bdl/{__version__} (by wex1k; https://{REPO_SLUG})"

# base sources (gelbooru family + moebooru)
BOT_PROVIDERS: dict[str, Provider] = {
    "rule34": Provider(
        key="rule34",
        key_required=True,
        short="Rule34",
        title="Rule 34 💜",
        base_url="https://rule34.xxx",
        endpoint="https://api.rule34.xxx/index.php?page=dapi&s=post&q=index&json=1",
        kind="gelbooru",
        auth_style="user_id",
    ),
    "gelbooru": Provider(
        key="gelbooru",
        key_required=True,
        short="Gelbooru",
        title="Gelbooru 💙",
        base_url="https://gelbooru.com",
        endpoint="https://gelbooru.com/index.php?page=dapi&s=post&q=index&json=1",
        kind="gelbooru",
        auth_style="user_id",
        max_query_tags=2,
        max_posts_per_page=100,
    ),
    "xbooru": Provider(
        key="xbooru",
        short="Xbooru",
        title="Xbooru 🖤",
        base_url="https://xbooru.com",
        endpoint="https://xbooru.com/index.php?page=dapi&s=post&q=index&json=1",
        kind="gelbooru",
        auth_style="none",
        max_posts_per_page=100,
    ),
    "konachan": Provider(
        key="konachan",
        short="Konachan",
        title="Konachan 🎐",
        base_url="https://konachan.com",
        endpoint="https://konachan.com/post.json",
        kind="moebooru",
        auth_style="login",
        popular_endpoint="https://konachan.com/post/popular_recent.json?period=1w",
        max_query_tags=6,
        max_posts_per_page=100,
    ),
    "yandere": Provider(
        key="yandere",
        short="Yande.re",
        title="Yande.re 🌸",
        base_url="https://yande.re",
        endpoint="https://yande.re/post.json",
        kind="moebooru",
        auth_style="login",
        popular_endpoint="https://yande.re/post/popular_recent.json?period=1w",
        max_query_tags=6,
        max_posts_per_page=100,
    ),
}

TBIB = Provider(
    key="tbib",
    short="Tbib",
    title="Tbib 🐾",
    base_url="https://tbib.org",
    endpoint="https://tbib.org/index.php?page=dapi&s=post&q=index&json=1",
    kind="gelbooru_legacy",
    auth_style="none",
)


class E621Provider(Provider):
    """e621.net / e926.net — returns ``{"posts": [...]}`` with nested fields.

    Supports 1-based pagination and optional ``login``/``api_key`` credentials.
    e621 ratings are single letters: ``s``/``q``/``e`` (safe/questionable/explicit).
    """

    def __init__(
        self,
        *,
        key: str = "e621",
        short: str = "e621",
        title: str = "e621 🦊",
        base_url: str = "https://e621.net",
        endpoint: str = "https://e621.net/posts.json",
    ) -> None:
        super().__init__(
            key=key,
            short=short,
            title=title,
            base_url=base_url,
            endpoint=endpoint,
            kind="gelbooru",
            auth_style="login",
            headers=(("User-Agent", E621_USER_AGENT), ("Accept", "application/json")),
            max_query_tags=40,
            max_posts_per_page=320,
        )

    def query_plan(self, tags: str, order: str = "", creds: dict[str, str] | None = None) -> QueryPlan:
        limit_n = self.effective_max_tags(creds) or 40
        tokens = tags.split()
        has_order = any(tok.lower().startswith("order:") for tok in tokens)
        if order == "top" and not has_order:
            if len(tokens) < limit_n:
                return QueryPlan(tags=f"{tags} order:score".strip(), board_sorted=True)
            return QueryPlan(
                tags=" ".join(tokens[:limit_n]),
                client_sort="score",
                single_page=True,
                dropped_tags=len(tokens) - limit_n,
                extra_tag_filter=tuple(tokens[limit_n:]),
            )
        if len(tokens) > limit_n:
            return QueryPlan(
                tags=" ".join(tokens[:limit_n]),
                board_sorted=(order == "top" and has_order),
                dropped_tags=len(tokens) - limit_n,
                extra_tag_filter=tuple(tokens[limit_n:]),
            )
        return QueryPlan(tags=tags, board_sorted=(order == "top" and has_order))

    def build_url(self, tags: str, page: int, limit: int, creds: dict[str, str], order: str = "") -> str:
        plan = self.query_plan(tags, order, creds)
        clamped_limit = min(max(limit, 1), self.max_posts_per_page)
        url = f"{self.endpoint}?tags={quote_plus(plan.tags)}&limit={clamped_limit}&page={max(page, 1)}"
        api_key = creds.get("api_key", "").strip()
        login = creds.get("login", "").strip()
        if api_key and login:
            url += f"&login={quote_plus(login)}&api_key={quote_plus(api_key)}"
        return url

    def raw_items(self, payload: object) -> list[object]:
        if isinstance(payload, dict):
            raw = payload.get("posts")
            if isinstance(raw, list):
                return raw
        return super().raw_items(payload)

    def parse(self, payload: object) -> list[Post]:
        posts: list[Post] = []
        for item in self.raw_items(payload):
            if not isinstance(item, dict):
                continue

            # New schema (2026+): files.original / files.meta / files.preview
            files_obj = item.get("files")
            if isinstance(files_obj, dict):
                orig = files_obj.get("original") if isinstance(files_obj.get("original"), dict) else {}
                meta = files_obj.get("meta") if isinstance(files_obj.get("meta"), dict) else {}
                prev_obj = files_obj.get("preview") if isinstance(files_obj.get("preview"), dict) else {}
                raw_file_url = orig.get("url")
                raw_preview_url = prev_obj.get("url") or prev_obj.get("jpg") or prev_obj.get("webp")
                width = orig.get("width")
                height = orig.get("height")
                file_size = meta.get("size")
            else:
                file_info = item.get("file") if isinstance(item.get("file"), dict) else {}
                raw_file_url = file_info.get("url") or item.get("file_url")
                preview = item.get("preview")
                raw_preview_url = preview.get("url") if isinstance(preview, dict) else item.get("preview_url")
                width = file_info.get("width")
                height = file_info.get("height")
                file_size = file_info.get("size")

            file_url = _absolute(self.base_url, raw_file_url)
            if not file_url:
                continue

            tags_obj = item.get("tags")
            if isinstance(tags_obj, dict):
                flat_tags: list[str] = []
                for group in ("general", "species", "character", "copyright", "artist", "meta", "lore"):
                    values = tags_obj.get(group)
                    if isinstance(values, list):
                        flat_tags.extend(str(value) for value in values)
                tag_tuple = tuple(flat_tags)
            elif isinstance(tags_obj, list):
                tag_tuple = tuple(str(value) for value in tags_obj if value)
            else:
                tag_tuple = tuple(str(tags_obj or "").split())

            score = item.get("score")
            if score is None and isinstance(item.get("stats"), dict):
                score = item["stats"].get("score")
            if isinstance(score, dict):
                score = score.get("total")

            posts.append(
                Post(
                    id=str(item.get("id", "") or file_url),
                    source=self.key,
                    file_url=file_url,
                    preview_url=_absolute(self.base_url, raw_preview_url),
                    tags=tag_tuple,
                    rating=(str(item.get("rating") or "") or None),
                    width=_to_int(width),
                    height=_to_int(height),
                    score=_to_int(score),
                    file_size=_to_int(file_size),
                )
            )
        return posts


PROVIDERS: dict[str, Provider] = {
    name: BOT_PROVIDERS[name] for name in ("gelbooru", "rule34", "xbooru", "konachan", "yandere")
}
PROVIDERS["safebooru"] = Provider(
    key="safebooru",
    short="Safebooru",
    title="Safebooru 🌤",
    base_url="https://safebooru.org",
    endpoint="https://safebooru.org/index.php?page=dapi&s=post&q=index&json=1",
    kind="gelbooru",
    auth_style="none",
)
PROVIDERS["danbooru"] = Provider(
    key="danbooru",
    short="Danbooru",
    title="Danbooru 🍡",
    base_url="https://danbooru.donmai.us",
    endpoint="https://danbooru.donmai.us/posts.json",
    kind="danbooru",
    # Anonymous/Member search is capped at 2 tags (Gold = 6 via DANBOORU_MAX_TAGS).
    auth_style="login",
    max_query_tags=2,
    max_posts_per_page=200,
)
PROVIDERS["tbib"] = TBIB
PROVIDERS["e621"] = E621Provider()
PROVIDERS["e926"] = E621Provider(
    key="e926",
    short="e926",
    title="e926 🐾",
    base_url="https://e926.net",
    endpoint="https://e926.net/posts.json",
)
PROVIDERS["konachan.net"] = Provider(
    key="konachan.net",
    short="Konachan.net",
    title="Konachan.net 🌼",
    base_url="https://konachan.net",
    endpoint="https://konachan.net/post.json",
    kind="moebooru",
    auth_style="login",
    popular_endpoint="https://konachan.net/post/popular_recent.json?period=1w",
    max_query_tags=6,
    max_posts_per_page=100,
)
PROVIDERS["sakugabooru"] = Provider(
    key="sakugabooru",
    short="Sakugabooru",
    title="Sakugabooru 🎬",
    base_url="https://www.sakugabooru.com",
    endpoint="https://www.sakugabooru.com/post.json",
    kind="moebooru",
    auth_style="login",
    popular_endpoint="https://www.sakugabooru.com/post/popular_recent.json?period=1w",
    max_query_tags=6,
    max_posts_per_page=100,
)
PROVIDERS["zerochan"] = Provider(
    key="zerochan",
    short="Zerochan",
    title="Zerochan 🍥",
    base_url="https://www.zerochan.net",
    endpoint="https://www.zerochan.net",
    kind="zerochan",
    auth_style="none",
    # The site answers a normal listing with HTTP 500 and a payload that is not
    # strictly valid JSON, so both the status and the parser have to bend.
    extra_ok_statuses=frozenset({500}),
    headers=(
        ("User-Agent", ZEROCHAN_USER_AGENT),
        ("Accept", "application/json, text/plain, */*"),
        ("Referer", "https://www.zerochan.net/"),
    ),
    max_query_tags=3,
    max_posts_per_page=100,
)

ALL = "all"


def resolve_sources(raw: str) -> list[Provider]:
    """Turn ``"all"`` or ``"a,b"`` into a list of providers, without repeats."""
    keys = [chunk.strip() for chunk in raw.split(",") if chunk.strip()]
    if not keys:
        raise ProviderError("No sources specified")
    if ALL in keys:
        return list(PROVIDERS.values())
    providers: list[Provider] = []
    seen: set[str] = set()
    for key in keys:
        provider = PROVIDERS.get(key)
        if provider is None:
            available = ", ".join([*PROVIDERS, ALL])
            raise ProviderError(f"Unknown source: {key!r} (available: {available})")
        # A repeated source (`gelbooru,gelbooru`) would download posts twice.
        if key not in seen:
            seen.add(key)
            providers.append(provider)
    return providers


class CliProviderClient(ProviderClient):
    """``ProviderClient`` that uses the local CLI registry."""

    def __init__(self, settings, providers: dict[str, Provider] | None = None, *, max_concurrency: int = 6) -> None:
        super().__init__(settings, max_concurrency=max_concurrency)
        self._providers = dict(providers or PROVIDERS)

    async def search(self, provider_key: str, tags: str, page: int, limit: int, order: str = "") -> ProviderResult:
        provider = self._providers.get(provider_key)
        if provider is None:
            raise ProviderError(f"Unknown source: {provider_key}")
        return await self.search_provider(provider, provider_key, tags, page, limit, order)


__all__ = [
    "ALL",
    "CREDENTIAL_PREFIXES",
    "E621_USER_AGENT",
    "PROVIDERS",
    "TBIB",
    "ZEROCHAN_USER_AGENT",
    "CliProviderClient",
    "E621Provider",
    "resolve_sources",
    "zerochan_user_agent",
]
