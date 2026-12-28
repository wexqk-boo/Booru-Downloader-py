"""Regression tests for concurrency, pool, provider, resolver, and DB fixes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from bdl.config import ClientSettingsShim, is_local_proxy_reachable
from bdl.db import Database
from bdl.downloader import FAILED, AdaptivePool, Downloader, TransferProgress
from bdl.models import Post
from bdl.providers import PROVIDERS
from bdl.providers.client import ProviderClient
from bdl.tags import resolver as R


def test_adaptive_pool_preserves_static_zerochan_cap_across_relax() -> None:
    pool = AdaptivePool(initial=8, ceiling=16, floor=4)
    assert pool.capped_hosts() == []
    assert pool.host_cap("static.zerochan.net") == 2

    # Unpenalised static cap must never be eroded by relax().
    assert pool.relax("static.zerochan.net") is False
    assert pool.host_cap("static.zerochan.net") == 2

    # Penalising drops cap to 1; relaxing after cooldown restores it to 2, not limit (8).
    assert pool.penalise("static.zerochan.net", seconds=0.0) == 1
    assert pool.capped_hosts() == ["static.zerochan.net"]
    assert pool.relax("static.zerochan.net") is True
    assert pool.host_cap("static.zerochan.net") == 2
    assert pool.capped_hosts() == []


def test_download_post_bounds_429_retries_and_releases_pool_slot(tmp_path: Path, monkeypatch) -> None:
    async def scenario() -> tuple[str, str | None, list[int]]:
        in_flight_during_sleep: list[int] = []
        db = Database(tmp_path / "db.sqlite3")
        await db.open()
        dl = Downloader(db, out_root=tmp_path / "out", concurrency=2, dedup=False)

        async def fake_sleep(_delay: float) -> None:
            in_flight_during_sleep.append(dl._pool.in_flight)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        resp = MagicMock()
        resp.status = 429
        resp.headers = {"Retry-After": "0.5"}
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)

        fake_session = MagicMock()
        fake_session.get = MagicMock(return_value=resp)
        fake_session.closed = False
        dl._session = fake_session

        post = Post(id="42", source="safebooru", file_url="https://img.example.invalid/42.jpg")
        try:
            status, error, _meta = await dl.download_post(PROVIDERS["safebooru"], post)
            return status, error, in_flight_during_sleep
        finally:
            dl._session = None
            await dl.close()
            await db.close()

    status, error, in_flight = asyncio.run(scenario())
    assert status == FAILED
    assert error == "HTTP 429"
    assert in_flight == [0, 0, 0, 0, 0]


def test_transfer_progress_ignores_update_before_start() -> None:
    bar = TransferProgress()
    bar.record_outcome(FAILED)


def test_is_local_proxy_reachable_handles_malformed_port() -> None:
    assert is_local_proxy_reachable("http://127.0.0.1:notaport") is True


def test_tag_cache_concurrent_connect_opens_single_connection(tmp_path: Path) -> None:
    async def scenario() -> set[int]:
        cache = R.TagCache(tmp_path / "tags.sqlite3")
        try:
            conns = await asyncio.gather(*(cache._connect() for _ in range(8)))
            return {id(c) for c in conns}
        finally:
            await cache.close()

    assert len(asyncio.run(scenario())) == 1


def test_zerochan_redirect_strips_query_string_and_preserves_negated_tags(tmp_path: Path) -> None:
    class _Resp:
        def __init__(self, status: int, body: str = "[]", headers: dict[str, str] | None = None) -> None:
            self.status = status
            self._body = body
            self.headers = headers or {}

        async def text(self) -> str:
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> bool:
            return False

    class _Sess:
        closed = False

        def __init__(self, resp: _Resp) -> None:
            self._resp = resp

        def get(self, _url: str, **_kwargs):
            return self._resp

    async def scenario() -> tuple[str | R.Unknown | None, R.Resolution]:
        cache = R.TagCache(tmp_path / "tags.sqlite3")
        resolver = R.TagResolver(ClientSettingsShim(credentials={}), cache=cache)
        try:
            resolver._session = _Sess(_Resp(301, headers={"Location": "/Hatsune+Miku?json&l=1"}))  # type: ignore[assignment]
            z_tag = await resolver._zerochan_tag("hatsune_miku")

            resolver._session = _Sess(_Resp(200, body="[]"))  # type: ignore[assignment]
            neg = await resolver.resolve("e621", "1girl -1boy -rating:explicit")
            return z_tag, neg
        finally:
            resolver._session = None
            await resolver.close()

    z_tag, neg = asyncio.run(scenario())
    assert z_tag == "hatsune miku"
    assert neg.tags == "female -male -rating:explicit"


def test_database_concurrent_wal_writes(tmp_path: Path) -> None:
    async def scenario() -> tuple[set[int], int]:
        db = Database(tmp_path / "concurrent.sqlite3")
        await db.open()
        try:
            run_ids = await asyncio.gather(*(db.start_run(f"src{i}", "1girl") for i in range(10)))
            await asyncio.gather(
                *(
                    db.record_download_batch(
                        [
                            (
                                f"src{i}:{j}",
                                f"src{i}",
                                str(j),
                                str(tmp_path / f"{i}_{j}.jpg"),
                                100,
                                ".jpg",
                                "[]",
                                "s",
                                100,
                                100,
                                1,
                                f"https://example.invalid/{i}/{j}.jpg",
                                None,
                                None,
                                1.0,
                            )
                            for j in range(5)
                        ]
                    )
                    for i in range(10)
                )
            )
            await asyncio.gather(
                *(
                    db.finish_run(rid, found=5, filtered=0, downloaded=5, skipped=0, failed=0)
                    for rid in run_ids
                )
            )
            uids = await db.all_uids()
            return set(run_ids), len(uids)
        finally:
            await db.close()

    run_id_set, total_uids = asyncio.run(scenario())
    assert len(run_id_set) == 10
    assert total_uids == 50


def test_tbib_directory_zero_and_danbooru_anon_top_client_sort() -> None:
    posts = PROVIDERS["tbib"].parse([{"id": 1, "directory": 0, "image": "a.jpg", "tags": "cat"}])
    assert len(posts) == 1
    assert posts[0].file_url == "https://tbib.org/images/0/a.jpg"

    class _Client(ProviderClient):
        async def _fetch_json(self, url: str, provider) -> object:  # type: ignore[override]
            return [
                {"id": 1, "file_url": "https://cdn.donmai.us/1.jpg", "score": 5, "tag_string": "a b"},
                {"id": 2, "file_url": "https://cdn.donmai.us/2.jpg", "score": 50, "tag_string": "a b"},
            ]

    async def scenario() -> list[int | None]:
        client = _Client(ClientSettingsShim(credentials={}))
        result = await client.search_provider(PROVIDERS["danbooru"], "danbooru", "a b", 1, 10, "top")
        await client.close()
        return [p.score for p in result.posts]

    assert asyncio.run(scenario()) == [50, 5]


def test_curl_cffi_case_insensitive_redirect_header() -> None:
    async def scenario() -> str:
        client = ProviderClient(ClientSettingsShim(credentials={}))
        resp_403 = MagicMock()
        resp_403.status = 403
        resp_403.headers = {}
        resp_403.__aenter__ = AsyncMock(return_value=resp_403)
        resp_403.__aexit__ = AsyncMock(return_value=False)

        resp_200 = MagicMock()
        resp_200.status = 200
        resp_200.headers = {}
        resp_200.text = AsyncMock(return_value="[]")
        resp_200.__aenter__ = AsyncMock(return_value=resp_200)
        resp_200.__aexit__ = AsyncMock(return_value=False)

        fake_session = MagicMock()
        fake_session.get = MagicMock(side_effect=[resp_403, resp_200])
        fake_session.closed = False
        client._session = fake_session

        with patch(
            "bdl.providers.client._curl_cffi_get",
            new=AsyncMock(return_value=(302, "", {"Location": "https://xbooru.com/redirected"})),
        ):
            out = await client._read("https://xbooru.com/index.php?page=dapi", PROVIDERS["xbooru"])
        client._session = None
        await client.close()
        return out

    assert asyncio.run(scenario()) == "[]"


def test_zerochan_username_and_e621_to_e926_credential_fallback(tmp_path: Path, monkeypatch) -> None:
    import os

    from bdl.config import load_credentials
    from bdl.providers import zerochan_user_agent

    for k in list(os.environ):
        if k.startswith(("E621_", "E926_", "ZEROCHAN_")):
            monkeypatch.delenv(k, raising=False)

    env = tmp_path / ".env"
    env.write_text(
        "E621_LOGIN=alice\nE621_API_KEY=secret123\nZEROCHAN_USERNAME=TestUser\n",
        encoding="utf-8",
    )
    creds = load_credentials(env)
    assert creds["e926"].login == "alice"
    assert creds["e926"].api_key == "secret123"
    assert creds["zerochan"].login == "TestUser"

    shim = ClientSettingsShim(credentials=creds)
    headers = ProviderClient._headers_for(PROVIDERS["zerochan"], shim)
    assert headers["User-Agent"] == zerochan_user_agent("TestUser")
    assert "TestUser" in headers["User-Agent"]


def test_e621_parses_2026_files_schema_and_legacy_schema() -> None:
    new_payload = [
        {
            "id": 999,
            "rating": "s",
            "tags": ["female", "solo"],
            "stats": {"score": {"up": 100, "down": -5, "total": 95}},
            "files": {
                "meta": {"size": 123456},
                "original": {"width": 1920, "height": 1080, "url": "https://static1.e926.net/data/a.jpg"},
                "preview": {"jpg": "https://static1.e926.net/data/preview/a.jpg"},
            },
        }
    ]
    (post,) = PROVIDERS["e926"].parse(new_payload)
    assert post.id == "999"
    assert post.file_url == "https://static1.e926.net/data/a.jpg"
    assert post.preview_url == "https://static1.e926.net/data/preview/a.jpg"
    assert post.width == 1920 and post.height == 1080
    assert post.score == 95
    assert post.file_size == 123456
    assert post.tags == ("female", "solo")


def test_per_board_tag_clamping_and_local_extra_filter() -> None:
    # Zerochan max_query_tags=3: 4th tag is trimmed from URL and enforced locally.
    plan = PROVIDERS["zerochan"].query_plan("Solo Hatsune+Miku Blue+Eyes Long+Hair", "top")
    assert len(plan.tags.split()) == 3
    assert plan.dropped_tags == 1
    assert plan.extra_tag_filter == ("Long+Hair",)

    # Danbooru max_posts_per_page=200 clamps excessive limit.
    url = PROVIDERS["danbooru"].build_url("1girl", 1, 999, {}, "top")
    assert "limit=200" in url
    assert "order%3Arank" in url


def test_danbooru_top_500_falls_back_to_plain_query_and_sorts() -> None:
    from bdl.providers.base import ProviderError

    calls: list[str] = []

    class _Client(ProviderClient):
        async def _fetch_json(self, url: str, provider) -> object:  # type: ignore[override]
            calls.append(url)
            if "order%3Arank" in url:
                raise ProviderError("HTTP 500: The database timed out")
            return [
                {"id": 1, "file_url": "https://cdn.donmai.us/1.jpg", "score": 10, "tag_string": "1girl"},
                {"id": 2, "file_url": "https://cdn.donmai.us/2.jpg", "score": 90, "tag_string": "1girl"},
            ]

    async def scenario() -> list[int | None]:
        client = _Client(ClientSettingsShim(credentials={}))
        res = await client.search_provider(PROVIDERS["danbooru"], "danbooru", "1girl", 1, 10, "top")
        await client.close()
        return [p.score for p in res.posts]

    assert asyncio.run(scenario()) == [90, 10]
    assert len(calls) == 2


def test_with_server_rating_respects_board_syntax_and_danbooru_budget() -> None:
    from bdl.cli import _with_server_rating
    from bdl.media import SAFE_RATINGS

    safe = set(SAFE_RATINGS)
    assert _with_server_rating(PROVIDERS["rule34"], "1girl", safe, {}, "top") == "1girl rating:safe"
    assert _with_server_rating(PROVIDERS["gelbooru"], "1girl", safe, {"api_key": "k"}, "top") == "1girl rating:general"
    assert _with_server_rating(PROVIDERS["e621"], "female", safe, {}, "top") == "female rating:s"
    # Danbooru Member (max 2 tags): 1girl + order:rank already fills 2 slots -> do NOT add rating:g.
    assert _with_server_rating(PROVIDERS["danbooru"], "1girl", safe, {}, "top") == "1girl"
    # Without order=top, 1girl has 1 slot free -> rating:g fits.
    assert _with_server_rating(PROVIDERS["danbooru"], "1girl", safe, {}, "") == "1girl rating:g"


def test_clean_error_detail_strips_html_and_crlf() -> None:
    from bdl.providers.client import _clean_error_detail

    nginx_404 = "<html>\r\n<head><title>404 Not Found</title></head>\r\n<body><center>nginx</center></body>\r\n</html>"
    assert _clean_error_detail(nginx_404) == "404 Not Found"
    assert "\r" not in _clean_error_detail(nginx_404)
    assert "\n" not in _clean_error_detail(nginx_404)


def test_zerochan_wildcard_subdomain_cap_and_transient_progress() -> None:
    pool = AdaptivePool(initial=12, ceiling=20, floor=4)
    assert pool.host_cap("s1.zerochan.net") == 2
    assert pool.host_cap("s4.zerochan.net") == 2
    assert pool.host_cap("static.zerochan.net") == 2
    bar = TransferProgress()
    assert bar._progress.live.transient is True


def test_moebooru_maps_1girl_to_valid_board_tags(tmp_path: Path) -> None:
    async def scenario() -> tuple[str, str, str]:
        cache = R.TagCache(tmp_path / "tags.sqlite3")
        resolver = R.TagResolver(ClientSettingsShim(credentials={}), cache=cache)
        try:
            k = await resolver.resolve_tag("konachan", "1girl")
            kn = await resolver.resolve_tag("konachan.net", "1girl")
            y = await resolver.resolve_tag("yandere", "1girl")
            return k.resolved, kn.resolved, y.resolved
        finally:
            await resolver.close()

    assert asyncio.run(scenario()) == ("long_hair", "long_hair", "dress")


def test_user_tag_aliases_priority_and_atomic_persistence(tmp_path: Path, monkeypatch) -> None:
    from bdl import cli
    from bdl.tags.aliases import load_tag_aliases, remove_tag_alias, set_tag_alias

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    alias_file = set_tag_alias("foot_focus", "feet", source="*")
    set_tag_alias("foot_focus", "barefoot", source="yandere")
    assert alias_file == tmp_path / "bdl" / "tag_aliases.json"
    assert load_tag_aliases() == {
        "*": {"foot_focus": "feet"},
        "yandere": {"foot_focus": "barefoot"},
    }

    async def scenario() -> tuple[tuple[str, str], tuple[str, str]]:
        cache = R.TagCache(tmp_path / "tags.sqlite3")
        # Even if previously cached as missing, user alias wins immediately.
        await cache.put_missing("yandere", "foot_focus")
        resolver = R.TagResolver(ClientSettingsShim(credentials={}), cache=cache)
        try:
            y = await resolver.resolve_tag("yandere", "foot_focus")
            k = await resolver.resolve_tag("konachan", "foot_focus")
            return (y.resolved, y.how), (k.resolved, k.how)
        finally:
            await resolver.close()

    y_res, k_res = asyncio.run(scenario())
    assert y_res == ("barefoot", "user-alias")
    assert k_res == ("feet", "user-alias")

    # CLI subcommand smoke test (all in tmp_path via XDG_CONFIG_HOME)
    parser = cli.build_parser()
    assert asyncio.run(cli.cmd_alias(parser.parse_args(["alias", "add", "cat_girl", "nekomimi", "--source", "konachan"]))) == 0
    assert asyncio.run(cli.cmd_alias(parser.parse_args(["alias", "list"]))) == 0
    assert asyncio.run(cli.cmd_alias(parser.parse_args(["alias", "remove", "cat_girl", "--source", "konachan"]))) == 0
    assert remove_tag_alias("foot_focus", source="yandere") is True
    assert remove_tag_alias("foot_focus", source="yandere") is False


def test_smart_compound_fallback_resolves_foot_focus_on_yandere(tmp_path: Path) -> None:
    class _Resp:
        def __init__(self, body: str) -> None:
            self.status = 200
            self._body = body
            self.headers: dict[str, str] = {}

        async def text(self) -> str:
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> bool:
            return False

    class _Sess:
        closed = False

        def get(self, url: str, **_kwargs):
            if "name=feet" in url:
                return _Resp('[{"name": "feet", "count": 42000}]')
            return _Resp("[]")

        async def close(self) -> None:
            self.closed = True

    async def scenario() -> tuple[R.ResolvedTag, R.ResolvedTag]:
        cache = R.TagCache(tmp_path / "tags.sqlite3")
        resolver = R.TagResolver(ClientSettingsShim(credentials={}), cache=cache, user_aliases={})
        resolver._session = _Sess()  # type: ignore[assignment]
        try:
            native = await resolver.resolve_tag("yandere", "feet")
            compound = await resolver.resolve_tag("yandere", "foot_focus")
            return native, compound
        finally:
            await resolver.close()

    native, compound = asyncio.run(scenario())
    assert (native.resolved, native.how) == ("feet", "board")
    assert (compound.resolved, compound.how) == ("feet", "fallback")


def test_moebooru_top_fallback_never_fetches_unrelated_weekly_popular_when_tags_given() -> None:
    urls: list[str] = []

    class _Client(ProviderClient):
        async def _fetch_json(self, url: str, provider) -> object:  # type: ignore[override]
            urls.append(url)
            return []

    async def scenario() -> int:
        client = _Client(ClientSettingsShim(credentials={}))
        res = await client.search_provider(PROVIDERS["yandere"], "yandere", "nonexistent_tag_xyz", 1, 10, "top")
        await client.close()
        return len(res.posts)

    assert asyncio.run(scenario()) == 0
    assert all("popular_recent.json" not in u for u in urls)


def test_micro_tag_upgrades_via_smart_fallback_and_moebooru_auth_validation(tmp_path: Path) -> None:
    # Moebooru read-only GET skips raw non-SHA1 api_key, sends password_hash only for valid SHA1.
    raw_url = PROVIDERS["konachan"].build_url("barefoot", 1, 5, {"login": "alice", "api_key": "not_a_sha1"}, "top")
    assert "api_key=" not in raw_url and "password_hash=" not in raw_url
    sha1 = "a" * 40
    sha_url = PROVIDERS["konachan"].build_url("barefoot", 1, 5, {"login": "alice", "api_key": sha1}, "top")
    assert f"login=alice&password_hash={sha1}" in sha_url

    # Micro-tag (count=2) on konachan upgrades to barefoot (count=42000) via _smart_fallback.
    class _Resp:
        def __init__(self, body: str) -> None:
            self.status = 200
            self._body = body
            self.headers: dict[str, str] = {}

        async def text(self) -> str:
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> bool:
            return False

    class _Sess:
        closed = False

        def get(self, url: str, **_kwargs):
            if "foot_focus" in url:
                return _Resp('[{"name": "foot_focus", "count": 2}]')
            if "barefoot" in url:
                return _Resp('[{"name": "barefoot", "count": 42000}]')
            return _Resp("[]")

        async def close(self) -> None:
            self.closed = True

    async def scenario() -> R.ResolvedTag:
        cache = R.TagCache(tmp_path / "tags.sqlite3")
        resolver = R.TagResolver(ClientSettingsShim(credentials={}), cache=cache, user_aliases={})
        resolver._session = _Sess()  # type: ignore[assignment]
        try:
            return await resolver.resolve_tag("konachan", "foot_focus")
        finally:
            await resolver.close()

    res = asyncio.run(scenario())
    assert res.resolved == "barefoot"
    assert res.how == "fallback"


def test_raw_items_rejects_json_errors_and_handles_empty_gelbooru() -> None:
    import pytest

    from bdl.providers.base import ProviderError

    with pytest.raises(ProviderError, match="Too many tags"):
        PROVIDERS["konachan"].raw_items({"success": False, "reason": "Too many tags"})
    assert PROVIDERS["gelbooru"].raw_items({"@attributes": {"limit": 100, "offset": 0, "count": 0}}) == []


def test_redact_url_and_konachan_net_error_messages() -> None:
    from bdl.providers.base import redact_url
    from bdl.providers.client import _denied_message, _status_message

    raw = "https://gelbooru.com/index.php?page=dapi&api_key=SECRET&user_id=99&tags=cat"
    redacted = redact_url(raw)
    assert "SECRET" not in redacted
    assert "user_id=99" not in redacted
    assert "tags=cat" in redacted
    assert redact_url("https://safebooru.org/index.php?tags=cat") == "https://safebooru.org/index.php?tags=cat"

    assert "KONACHAN_NET_API_KEY" in _status_message(PROVIDERS["konachan.net"], 404)
    assert "KONACHAN_NET_API_KEY" in _denied_message(PROVIDERS["konachan.net"], 403)


def test_extra_tag_filter_handles_zerochan_plus_and_top_fallback() -> None:
    from bdl.providers.client import _matches_extra_tags

    post = Post(id="1", source="zerochan", file_url="https://static.zerochan.net/1.jpg", tags=("Solo", "Long Hair"))
    assert _matches_extra_tags(post, ("Long+Hair",)) is True
    assert _matches_extra_tags(post, ("-Long+Hair",)) is False

    class _Client(ProviderClient):
        async def _fetch_json(self, url: str, provider) -> object:  # type: ignore[override]
            if "order%3Ascore" in url:
                return []
            return [
                {"id": 1, "file_url": "https://cdn.example/1.jpg", "tags": "a b c d e f keep_me", "score": 5},
                {"id": 2, "file_url": "https://cdn.example/2.jpg", "tags": "a b c d e f drop_me", "score": 99},
            ]

    async def scenario() -> list[str]:
        client = _Client(ClientSettingsShim(credentials={}))
        plan = PROVIDERS["konachan"].query_plan("a b c d e f keep_me", "top")
        posts = await client._top_fallback(PROVIDERS["konachan"], plan, {}, from_popular=True, limit=10)
        await client.close()
        return [p.id for p in posts]

    assert asyncio.run(scenario()) == ["1"]


def test_db_popular_samples_from_top_ranked_tags() -> None:
    from bdl.tags.store import TagData, db_popular

    names = [f"tag_{i}" for i in range(2000)]
    counts = list(range(2000, 0, -1))
    picks = db_popular(TagData(names=names, counts=counts, aliases={}), limit=20)
    assert len(picks) == 20
    # Top 500 tags are tag_0..tag_499; none from the zero/low-count tail should appear.
    assert all(int(name.split("_")[1]) < 500 for name in picks)


def test_downloader_e621_ua_content_type_and_scoped_part_cleanup(tmp_path: Path) -> None:
    from bdl.providers import E621_USER_AGENT

    seen_headers: dict[str, str] = {}

    class _StreamContent:
        async def iter_chunked(self, _size: int):
            yield b"\x89PNG\r\n\x1a\n" + b"0" * 64

    async def scenario() -> tuple[str, Path, bool]:
        db = Database(tmp_path / "dl.sqlite3")
        await db.open()
        dl = Downloader(db, out_root=tmp_path / "out", concurrency=2, dedup=False)

        resp = MagicMock()
        resp.status = 200
        resp.headers = {"Content-Type": "image/png"}
        resp.content_length = 72
        resp.content = _StreamContent()
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)

        def fake_get(_url: str, headers: dict[str, str] | None = None):
            seen_headers.update(headers or {})
            return resp

        fake_session = MagicMock()
        fake_session.get = fake_get
        fake_session.closed = False
        dl._session = fake_session

        # Unrelated .part file belonging to a sibling parallel board must stay untouched.
        sibling_part = tmp_path / "out" / "safe" / ".sibling.jpg.part"
        sibling_part.parent.mkdir(parents=True, exist_ok=True)
        sibling_part.write_bytes(b"busy")

        post = Post(id="77", source="e621", file_url="https://static1.e621.net/data/noext", rating="s", tags=("cat",))
        try:
            status, _err, meta = await dl.download_post(PROVIDERS["e621"], post)
            assert meta is not None
            await Downloader._cleanup_active_parts(set())
            return status, Path(meta[3]), sibling_part.exists()
        finally:
            dl._session = None
            await dl.close()
            await db.close()

    status, saved_path, sibling_exists = asyncio.run(scenario())
    assert status == "downloaded"
    assert saved_path.suffix == ".png"
    assert seen_headers.get("User-Agent") == E621_USER_AGENT
    assert sibling_exists is True


def test_cmd_search_continues_when_one_board_fails(tmp_path: Path, capsys) -> None:
    import argparse

    from bdl import cli
    from bdl.providers.base import ProviderError

    async def fake_collect(_client, key: str, _tags: str, _limit: int, _per_page: int, _order: str = ""):
        if key == "gelbooru":
            raise ProviderError("Gelbooru: HTTP 500")
        return [Post(id="1", source=key, file_url="https://safebooru.org/images/1/a.jpg", tags=("cat",))]

    args = argparse.Namespace(
        source="gelbooru,safebooru",
        tags="cat",
        limit=2,
        per_page=2,
        order="",
        no_tag_resolve=True,
        json=True,
        env_file=tmp_path / "missing.env",
        db=tmp_path / "db.sqlite3",
    )
    with patch("bdl.cli.Downloader.collect_posts", side_effect=fake_collect):
        rc = asyncio.run(cli.cmd_search(args))
    assert rc == 0
    out = capsys.readouterr().out
    assert "safebooru:1" in out


