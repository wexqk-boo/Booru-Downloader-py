"""Provider base class and the parsers for the API shapes.

Shapes:
- gelbooru  — `file_url` + `preview_url` (rule34, gelbooru, xbooru, safebooru);
- gelbooru_legacy — `directory` + `image`, the URL is assembled (tbib);
- moebooru  — `file_url`, pages are 1-based (konachan, yande.re, sakugabooru);
- danbooru  — nested `file`/`preview` objects, `file_url` as a fallback;
- zerochan  — a JSON envelope with `items`, and no `full` field in the listing.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlsplit, urlunsplit

from ..models import Post

#: Moebooru boards reject a query outright past this many whitespace separated
#: tags: ``{"success": false, "reason": "Error: You cannot search for more than
#: 6 tags at a time"}``. Only *plain* tags are checked — meta tags such as
#: ``rating:safe`` or the ``order:score`` ranking tag travel the same way and
#: each one costs a slot as well, which is why they are counted here.
MOEBOORU_MAX_TAGS = 6

#: Zerochan never reports the file extension of a post, so the downloader walks
#: these candidates in order. Images are served as jpg/png/webp/gif only.
ZEROCHAN_EXTENSIONS: tuple[str, ...] = ("jpg", "png", "webp", "gif")

_ZEROCHAN_STATIC = "https://static.zerochan.net"

#: The boards answer a failed search with HTTP 200 and this envelope.
_XML_ERROR_RE = re.compile(r"<response[^>]*reason=\"([^\"]*)\"", re.IGNORECASE)
#: Moebooru API 1.13.0 expects a 40-char hex SHA1 ``password_hash`` when authenticated.
_MOEBOORU_SHA1_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class ProviderError(RuntimeError):
    """The source is unreachable or returned an unexpected response."""


@dataclass(frozen=True, slots=True)
class QueryPlan:
    """How one search turns into a request, plus where its sorting happens.

    Building the URL and deciding who sorts the result must agree — a plan that
    silently dropped an ``order:score`` tag while the caller still expected the
    board to rank by score would hand back an unsorted first page — so both read
    the same value instead of each re-deriving it.
    """

    tags: str = ""
    sort_param: str = ""
    #: The board itself returns the page in score order.
    board_sorted: bool = False
    #: The caller has to re-rank the page itself: ``"score"``, or ``""``.
    client_sort: str = ""
    #: Ratings the caller has to enforce itself, because a ``rating:`` tag was
    #: dropped from the query. Empty means the board filtered as asked.
    rating_filter: frozenset[str] = frozenset()
    #: Client-side ranking only makes sense over a single page — score order is
    #: not something the board can page through — so the caller stops after one.
    single_page: bool = False
    #: Tags left out of the request because the board would have rejected the
    #: query outright; reported to the user instead of silently vanishing.
    dropped_tags: int = 0
    #: Extra tags dropped from the server query that must be enforced locally.
    extra_tag_filter: tuple[str, ...] = ()


def _absolute(base: str, value: str | None) -> str | None:
    if not value:
        return None
    value = str(value).strip()
    if not value:
        return None
    if value.startswith("//"):
        return "https:" + value
    if value.startswith("/"):
        return base.rstrip("/") + value
    if value.startswith(("http://", "https://")):
        return value
    return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _xml_error(payload: str) -> str | None:
    """The board's own message when it answers 200 with an XML error envelope."""
    match = _XML_ERROR_RE.search(payload)
    return match.group(1).strip() if match else None


def _drop_meta_tags(tags: str) -> tuple[str, frozenset[str]]:
    """Remove the meta tags that cost a Moebooru search a slot.

    Rating and ordering are applied locally instead, because Moebooru counts
    every one of them against its six-tag budget together with the user's own
    tags — the last tag typed was regularly the one that tipped the query over.
    Returns the remaining tags and the ratings that were asked for, so the
    caller can still honour them after the request comes back.
    """
    kept: list[str] = []
    ratings: set[str] = set()
    for tag in tags.split():
        lowered = tag.lower()
        if lowered.startswith("rating:"):
            rating = lowered.partition(":")[2].strip()
            if rating:
                ratings.add(rating)
            continue
        if lowered.startswith(("order:", "status:")):
            continue
        kept.append(tag)
    return " ".join(kept), frozenset(ratings)


#: Query parameters carrying credentials that must never appear in logs.
_SECRET_QUERY_KEYS = frozenset({"api_key", "user_id", "password_hash"})


def redact_url(url: str) -> str:
    """Mask credential query parameters before logging or formatting errors."""
    if not url or "?" not in url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if not any(key.lower() in _SECRET_QUERY_KEYS for key, _ in pairs):
        return url
    redacted = [(key, "***" if key.lower() in _SECRET_QUERY_KEYS else val) for key, val in pairs]
    return urlunsplit(parts._replace(query=urlencode(redacted)))


@dataclass(frozen=True, slots=True)
class Provider:
    key: str
    title: str
    base_url: str
    endpoint: str
    short: str = ""
    kind: str = "gelbooru"  # gelbooru | gelbooru_legacy | moebooru | danbooru | zerochan
    auth_style: str = "user_id"  # user_id | login | none
    key_required: bool = False
    page_param: str = "pid"
    page_base: int = 0
    #: Moebooru boards expose the week's best work at their own endpoint. It
    #: takes no tags and ignores paging, so it is only useful for a bare "top".
    popular_endpoint: str = ""
    #: Extra HTTP status the board uses for a normal answer. Zerochan replies
    #: 500 to a perfectly good listing, so a bare status check would call every
    #: request a failure.
    extra_ok_statuses: frozenset[int] = frozenset()
    #: Request headers this board needs beyond the client's defaults.
    headers: tuple[tuple[str, str], ...] = ()
    #: Maximum tags accepted in a single API query (0 = unlimited).
    max_query_tags: int = 0
    #: Maximum posts per page accepted by the board's API.
    max_posts_per_page: int = 100

    def effective_max_tags(self, creds: dict[str, str] | None = None) -> int:
        """Effective per-query tag limit for this board given current credentials."""
        c = creds or {}
        if self.key == "gelbooru":
            return 0 if c.get("api_key", "").strip() else (self.max_query_tags or 2)
        if self.kind == "danbooru":
            override = os.getenv("DANBOORU_MAX_TAGS", "").strip()
            if override.isdigit() and int(override) > 0:
                return int(override)
            return self.max_query_tags or 2
        return self.max_query_tags

    @property
    def label(self) -> str:
        return self.short or self.key

    def popular_url(self, creds: dict[str, str]) -> str:
        """URL of the board's own "best of the last week" listing, if it has one."""
        url = self.popular_endpoint
        api_key = creds.get("api_key", "").strip()
        login = creds.get("login", "").strip()
        if login and _MOEBOORU_SHA1_RE.match(api_key):
            separator = "&" if "?" in url else "?"
            url += f"{separator}login={quote_plus(login)}&password_hash={quote_plus(api_key)}"
        return url

    def request_headers(self) -> dict[str, str]:
        """Headers every request to this board should carry."""
        return dict(self.headers)

    # -- URL ----------------------------------------------------------------
    def query_plan(self, tags: str, order: str = "", creds: dict[str, str] | None = None) -> QueryPlan:
        """Decide what the request says and who ends up doing the ranking.

        Only the first page carries any weight on the boards this class cannot
        sort through the request itself; both facts travel together in the plan
        so the caller never has to re-derive one from the other.
        """
        max_tags = self.effective_max_tags(creds)

        if self.kind == "moebooru":
            limit_n = max_tags or MOEBOORU_MAX_TAGS
            plain, ratings = _drop_meta_tags(tags)
            words = plain.split()
            rating_tokens = [f"rating:{r}" for r in sorted(ratings)]

            if order != "top":
                kept = words[:limit_n]
                extra = tuple(words[limit_n:])
                if rating_tokens and len(kept) + len(rating_tokens) <= limit_n:
                    return QueryPlan(
                        tags=" ".join([*kept, *rating_tokens]),
                        rating_filter=ratings,
                        dropped_tags=len(extra),
                        extra_tag_filter=extra,
                    )
                if ratings or extra:
                    return QueryPlan(
                        tags=" ".join(kept),
                        rating_filter=ratings,
                        dropped_tags=len(extra),
                        extra_tag_filter=extra,
                    )
                return QueryPlan(tags=tags)

            if len(words) < limit_n:
                if rating_tokens and len(words) + len(rating_tokens) + 1 <= limit_n:
                    return QueryPlan(
                        tags=" ".join([*words, *rating_tokens, "order:score"]).strip(),
                        board_sorted=True,
                        rating_filter=ratings,
                    )
                return QueryPlan(
                    tags=f"{plain} order:score".strip(),
                    board_sorted=True,
                    rating_filter=ratings,
                )
            kept = words[:limit_n]
            extra = tuple(words[limit_n:])
            return QueryPlan(
                tags=" ".join(kept),
                client_sort="score",
                rating_filter=ratings,
                single_page=True,
                dropped_tags=len(extra),
                extra_tag_filter=extra,
            )

        if self.kind == "zerochan":
            raw_tags = tags.strip()
            if "," in raw_tags:
                parts = [p.strip() for p in raw_tags.split(",") if p.strip()]
                sep = ","
            else:
                parts = raw_tags.split()
                sep = " "
            kept_parts = parts[:max_tags] if max_tags > 0 else parts
            extra_parts = tuple(parts[max_tags:]) if max_tags > 0 else ()
            clamped = sep.join(kept_parts)
            if order == "top":
                return QueryPlan(
                    tags=clamped,
                    sort_param="&s=fav",
                    board_sorted=True,
                    dropped_tags=len(extra_parts),
                    extra_tag_filter=extra_parts,
                )
            return QueryPlan(
                tags=clamped,
                dropped_tags=len(extra_parts),
                extra_tag_filter=extra_parts,
            )

        if self.kind == "danbooru":
            limit_n = max_tags or 2
            tokens = tags.split()
            has_order = any(tok.lower().startswith("order:") for tok in tokens)
            if order == "top" and not has_order:
                if len(tokens) < limit_n:
                    return QueryPlan(tags=f"{tags} order:rank".strip(), board_sorted=True)
                kept = tokens[:limit_n]
                extra = tuple(tokens[limit_n:])
                return QueryPlan(
                    tags=" ".join(kept),
                    client_sort="score",
                    single_page=True,
                    dropped_tags=len(extra),
                    extra_tag_filter=extra,
                )
            kept = tokens[:limit_n] if limit_n > 0 else tokens
            extra = tuple(tokens[limit_n:]) if limit_n > 0 else ()
            return QueryPlan(
                tags=" ".join(kept),
                board_sorted=(order == "top" and has_order),
                dropped_tags=len(extra),
                extra_tag_filter=extra,
            )

        tokens = tags.split()
        if order != "top":
            if max_tags > 0 and len(tokens) > max_tags:
                return QueryPlan(
                    tags=" ".join(tokens[:max_tags]),
                    dropped_tags=len(tokens) - max_tags,
                    extra_tag_filter=tuple(tokens[max_tags:]),
                )
            return QueryPlan(tags=tags)

        # Gelbooru-family DAPI ignores `&sort=score:desc` as a URL parameter;
        # sorting must travel inside `tags=` as the `sort:score:desc` meta-tag.
        has_sort = any(tok.lower().startswith("sort:") for tok in tokens)
        if has_sort:
            kept = tokens[:max_tags] if max_tags > 0 else tokens
            extra = tuple(tokens[max_tags:]) if max_tags > 0 else ()
            return QueryPlan(
                tags=" ".join(kept),
                board_sorted=True,
                dropped_tags=len(extra),
                extra_tag_filter=extra,
            )
        if max_tags > 0 and len(tokens) >= max_tags:
            kept = tokens[:max_tags]
            extra = tuple(tokens[max_tags:])
            return QueryPlan(
                tags=" ".join(kept),
                client_sort="score",
                single_page=True,
                dropped_tags=len(extra),
                extra_tag_filter=extra,
            )
        ranked = " ".join([*tokens, "sort:score:desc"])
        return QueryPlan(tags=ranked, board_sorted=True)

    def build_url(self, tags: str, page: int, limit: int, creds: dict[str, str], order: str = "") -> str:
        plan = self.query_plan(tags, order, creds)
        clamped_limit = min(max(limit, 1), self.max_posts_per_page)

        if self.kind == "moebooru":
            url = f"{self.endpoint}?tags={quote_plus(plan.tags)}&page={max(page, 1)}&limit={clamped_limit}{plan.sort_param}"
            # Per Moebooru API 1.13.0, read-only GETs need no auth; only send
            # login + password_hash when a valid 40-char hex SHA1 hash is configured.
            api_key = creds.get("api_key", "").strip()
            login = creds.get("login", "").strip()
            if login and _MOEBOORU_SHA1_RE.match(api_key):
                url += f"&login={quote_plus(login)}&password_hash={quote_plus(api_key)}"
            return url

        if self.kind == "zerochan":
            # Zerochan puts the query in the *path*, not a parameter, and joins
            # several tags with a comma. Multi-word tags such as ``Two Girls``
            # arrive either comma-separated or joined with ``+`` so they are not
            # split into two broken tags.
            raw_tags = plan.tags.strip()
            if "," in raw_tags:
                parts = [part.strip().replace(" ", "+") for part in raw_tags.split(",") if part.strip()]
                query = ",".join(parts)
            else:
                query = ",".join(raw_tags.split())
            base = f"{self.endpoint}/{quote(query, safe=',+')}" if query else self.endpoint
            return f"{base}?json&p={max(page, 1)}&l={clamped_limit}{plan.sort_param}"

        if self.kind == "danbooru":
            api_key = creds.get("api_key", "").strip()
            login = creds.get("login", "").strip()
            url = f"{self.endpoint}?tags={quote_plus(plan.tags)}&limit={clamped_limit}&page={max(page, 1)}{plan.sort_param}"
            if api_key and login:
                url += f"&login={quote_plus(login)}&api_key={quote_plus(api_key)}"
            return url

        offset = max(page - 1 + self.page_base, 0)
        url = f"{self.endpoint}&tags={quote_plus(plan.tags)}&{self.page_param}={offset}&limit={clamped_limit}{plan.sort_param}"
        api_key = creds.get("api_key", "").strip()
        if not api_key or self.auth_style == "none":
            return url
        if self.auth_style == "user_id":
            user_id = creds.get("user_id", "").strip()
            if user_id:
                url += f"&api_key={quote_plus(api_key)}&user_id={quote_plus(user_id)}"
            else:
                url += f"&api_key={quote_plus(api_key)}"
        else:
            login = creds.get("login", "").strip()
            if login:
                url += f"&login={quote_plus(login)}&api_key={quote_plus(api_key)}"
        return url

    # -- parsing ------------------------------------------------------------
    #: List-valued envelope keys, in the order they are looked for. Boards in
    #: the same family disagree: gelbooru uses ``post``, e621 ``posts`` and
    #: zerochan ``items``.
    _ITEMS_FIELDS: tuple[str, ...] = ("post", "posts", "items")

    def raw_items(self, payload: Any) -> list[Any]:
        """Raw items of a response, before broken posts are dropped."""
        if isinstance(payload, str):
            # Boards answer 200 with a JSON or XML string carrying the error
            # text — an abusive-paging notice, an offline API, a bad tag.
            raise ProviderError(f"{self.title}: {_xml_error(payload) or payload[:200]}")
        if isinstance(payload, dict):
            if payload.get("success") is False:
                reason = payload.get("reason") or payload.get("message") or payload.get("error") or "request failed"
                raise ProviderError(f"{self.title}: {reason}")
            for field in self._ITEMS_FIELDS:
                value = payload.get(field)
                if isinstance(value, list):
                    return value
            if "@attributes" in payload:
                return []
            # A single-record answer is still one post.
            return [payload]
        if isinstance(payload, list):
            return payload
        raise ProviderError(f"{self.title}: unexpected response format (expected a list of posts)")

    def parse(self, payload: Any) -> list[Post]:
        raw = self.raw_items(payload)
        if self.kind == "zerochan":
            return self._parse_zerochan(raw)
        posts: list[Post] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            if self.kind == "gelbooru_legacy":
                post = self._parse_legacy(item)
            elif self.kind == "moebooru":
                post = self._parse_moebooru(item)
            elif self.kind == "danbooru":
                post = self._parse_danbooru(item)
            else:
                post = self._parse_gelbooru(item)
            if post is not None:
                posts.append(post)
        return posts

    def _parse_gelbooru(self, item: dict[str, Any]) -> Post | None:
        file_url = (
            _absolute(self.base_url, item.get("file_url"))
            or _absolute(self.base_url, item.get("sample_url"))
            or _absolute(self.base_url, item.get("image"))
        )
        if not file_url:
            return None
        return Post(
            id=str(item.get("id", "") or file_url),
            source=self.key,
            file_url=file_url,
            preview_url=_absolute(self.base_url, item.get("preview_url")),
            tags=tuple(str(item.get("tags") or "").split()),
            rating=(str(item.get("rating") or "") or None),
            width=_to_int(item.get("width")),
            height=_to_int(item.get("height")),
            score=_to_int(item.get("score")),
            file_size=_to_int(item.get("file_size") or item.get("size")),
        )

    def _parse_legacy(self, item: dict[str, Any]) -> Post | None:
        explicit = _absolute(self.base_url, item.get("file_url"))
        directory = item.get("directory")
        image = item.get("image")
        has_dir = directory is not None and str(directory) != ""
        file_url = explicit or (
            f"{self.base_url.rstrip('/')}/images/{directory}/{image}" if has_dir and image else None
        )
        if not file_url:
            return None
        return Post(
            id=str(item.get("id", "") or file_url),
            source=self.key,
            file_url=file_url,
            preview_url=_absolute(self.base_url, item.get("preview_url")),
            tags=tuple(str(item.get("tags") or "").split()),
            rating=(str(item.get("rating") or "") or None),
            width=_to_int(item.get("width")),
            height=_to_int(item.get("height")),
            score=_to_int(item.get("score")),
            file_size=_to_int(item.get("file_size") or item.get("size")),
        )

    def _parse_moebooru(self, item: dict[str, Any]) -> Post | None:
        file_url = _absolute(self.base_url, item.get("file_url"))
        if not file_url:
            return None
        return Post(
            id=str(item.get("id", "") or file_url),
            source=self.key,
            file_url=file_url,
            preview_url=_absolute(self.base_url, item.get("preview_url")),
            tags=tuple(str(item.get("tags") or "").split()),
            rating=(str(item.get("rating") or "") or None),
            width=_to_int(item.get("width")),
            height=_to_int(item.get("height")),
            score=_to_int(item.get("score")),
            file_size=_to_int(item.get("file_size") or item.get("size")),
        )

    def _parse_zerochan(self, raw: list[Any]) -> list[Post]:
        """Zerochan, whose listing never says what the file is called."""
        posts: list[Post] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            post_id = str(item.get("id") or "")
            if not post_id:
                continue
            primary = str(item.get("primary") or item.get("tag") or "").strip()
            tags = item.get("tags")
            tag_values = tuple(str(tag).strip() for tag in tags if str(tag).strip()) if isinstance(tags, list) else ()
            if primary and not any(tag.lower() == primary.lower() for tag in tag_values):
                tag_values = (primary, *tag_values)

            explicit = _absolute(self.base_url, item.get("full") or item.get("file_url"))
            candidates: list[str] = []
            if explicit:
                candidates.append(explicit)
            candidates.extend(f"{_ZEROCHAN_STATIC}/.full.{post_id}.{ext}" for ext in ZEROCHAN_EXTENSIONS)
            if primary:
                slug = primary.replace(" ", ".")
                candidates.extend(f"{_ZEROCHAN_STATIC}/{slug}.full.{post_id}.{ext}" for ext in ZEROCHAN_EXTENSIONS)

            deduped = tuple(dict.fromkeys(candidates))
            posts.append(
                Post(
                    id=post_id,
                    source=self.key,
                    file_url=deduped[0],
                    preview_url=_absolute(self.base_url, item.get("thumbnail") or item.get("medium")),
                    tags=tag_values,
                    rating="safe",
                    width=_to_int(item.get("width")),
                    height=_to_int(item.get("height")),
                    score=_to_int(item.get("fav") or item.get("score")),
                    file_size=_to_int(item.get("size")),
                    alternate_urls=deduped[1:],
                )
            )
        return posts

    def _parse_danbooru(self, item: dict[str, Any]) -> Post | None:
        """Danbooru: flat ``file_url`` first, then the ``media_asset`` variants."""
        asset = item.get("media_asset")
        if not isinstance(asset, dict):
            asset = {}

        file_url = _absolute(self.base_url, item.get("file_url"))
        if not file_url:
            for variant in asset.get("variants") or []:
                if isinstance(variant, dict) and variant.get("type") == "original":
                    file_url = _absolute(self.base_url, variant.get("url"))
                    break
        if not file_url:
            return None

        preview_url = _absolute(self.base_url, item.get("preview_file_url"))
        if not preview_url:
            preview_url = _absolute(self.base_url, asset.get("preview_url"))

        file_url_lower = file_url.lower()
        if file_url_lower.endswith((".mp4", ".webm")):
            preview_url = _absolute(self.base_url, item.get("large_file_url")) or preview_url

        return Post(
            id=str(item.get("id", "") or file_url),
            source=self.key,
            file_url=file_url,
            preview_url=preview_url,
            tags=tuple(str(item.get("tag_string") or "").split()),
            rating=(str(item.get("rating") or "") or None),
            width=_to_int(item.get("image_width") or asset.get("image_width")),
            height=_to_int(item.get("image_height") or asset.get("image_height")),
            score=_to_int(item.get("score")),
            file_size=_to_int(item.get("file_size")),
        )
