from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bdl import __version__, cli
from bdl.config import ClientSettingsShim
from bdl.dedupe import scan_library
from bdl.providers import PROVIDERS
from bdl.providers.client import ProviderClient
from bdl.tags import store


def test_version_is_2_3_0() -> None:
    assert __version__ == "2.3.0"


def test_sync_wallctl_flag_parsed_on_dl_and_sync() -> None:
    parser = cli.build_parser()
    dl_args = parser.parse_args(["dl", "-s", "danbooru", "-t", "1girl", "--sync-wallctl"])
    sync_args = parser.parse_args(["sync", "-s", "danbooru", "-t", "1girl", "--sync-wallctl"])
    assert dl_args.sync_wallctl is True
    assert sync_args.sync_wallctl is True


def test_maybe_sync_wallctl_runs_when_present(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/local/bin/wallctl" if name == "wallctl" else None)

    def fake_run(cmd: list[str], *, check: bool = False) -> MagicMock:
        calls.append(cmd)
        return MagicMock(returncode=0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    args = cli.build_parser().parse_args(["dl", "-s", "danbooru", "-t", "1girl", "--sync-wallctl"])
    cli._maybe_sync_wallctl(args)
    assert calls == [["/usr/local/bin/wallctl", "sync"]]


def test_maybe_sync_wallctl_warns_when_missing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    args = cli.build_parser().parse_args(["dl", "-s", "danbooru", "-t", "1girl", "--sync-wallctl"])
    with caplog.at_level(logging.WARNING, logger="bdl"):
        cli._maybe_sync_wallctl(args)
    assert any("wallctl binary not found" in rec.message for rec in caplog.records)


def test_403_triggers_curl_cffi_fallback_for_any_provider() -> None:
    async def run() -> str:
        client = ProviderClient(ClientSettingsShim(credentials={}))
        resp = MagicMock()
        resp.status = 403
        resp.headers = {}
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)

        fake_session = MagicMock()
        fake_session.get = MagicMock(return_value=resp)
        fake_session.closed = False
        client._session = fake_session

        with patch("bdl.providers.client._curl_cffi_get", new=AsyncMock(return_value=(200, '[{"id": 1}]', {}))):
            return await client._read("https://danbooru.donmai.us/posts.json", PROVIDERS["danbooru"])

    body = asyncio.run(run())
    assert body == '[{"id": 1}]'


def test_tag_store_uses_json_and_removes_legacy_pkl(tmp_path: Path) -> None:
    csv_path = tmp_path / "danbooru-tags.csv"
    csv_path.write_text('hatsune_miku,0,10000,"miku"\n', encoding="utf-8")
    legacy_pkl = csv_path.with_suffix(".pkl")
    legacy_pkl.write_bytes(b"legacy-pickle-data")

    data = asyncio.run(store._load_or_dump(csv_path))
    assert data is not None
    assert data.names == ["hatsune_miku"]
    assert data.aliases == {"miku": "hatsune_miku"}
    assert not legacy_pkl.exists()

    json_cache = csv_path.with_suffix(".json")
    assert json_cache.is_file()
    payload = json.loads(json_cache.read_text(encoding="utf-8"))
    assert payload["names"] == ["hatsune_miku"]

    # Second load reads directly from JSON cache
    cached = asyncio.run(store._load_or_dump(csv_path))
    assert cached is not None
    assert cached.names == ["hatsune_miku"]


def test_parallel_dedupe_finds_exact_and_perceptual_duplicates(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    img_a = tmp_path / "a.png"
    img_b = tmp_path / "b.png"
    img_c = tmp_path / "c.jpg"

    Image.new("RGB", (64, 64), (10, 120, 220)).save(img_a)
    img_b.write_bytes(img_a.read_bytes())
    Image.new("RGB", (32, 32), (10, 120, 220)).save(img_c)

    report = scan_library(tmp_path, use_phash=True)
    assert report.scanned == 3
    assert len(report.groups) >= 1
