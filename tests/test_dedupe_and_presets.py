"""Тесты для bdl dedupe и пресетов TUI."""

from __future__ import annotations

import argparse
import asyncio
import json

from PIL import Image

from bdl import cli, dedupe
from bdl.downloader import Downloader
from bdl.media import SUGGESTIVE_RATINGS
from bdl.models import Post
from bdl.tui import presets


def _write_img(path, color: tuple[int, int, int], size: tuple[int, int] = (64, 64)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=color)
    img.save(path, format="PNG")


def test_dedupe_exact_and_perceptual(tmp_path):
    # Две одинаковые по байтам картинки (разные имена) + одна контрастная
    f1 = tmp_path / "a.png"
    f2 = tmp_path / "b.png"
    img1 = Image.new("RGB", (64, 64), color=(20, 20, 20))
    for x in range(64):
        for y in range(64):
            if (x // 8 + y // 8) % 2 == 0:
                img1.putpixel((x, y), (240, 40, 40))
    img1.save(f1, format="PNG")
    f2.write_bytes(f1.read_bytes())

    # Actual sidecar layout: <parent>/json/<filename>.json
    json_dir = tmp_path / "json"
    json_dir.mkdir(exist_ok=True)
    sidecar_a = json_dir / "a.png.json"
    sidecar_b = json_dir / "b.png.json"
    sidecar_a.write_text("{}", encoding="utf-8")
    sidecar_b.write_text("{}", encoding="utf-8")

    f3 = tmp_path / "other.png"
    img3 = Image.new("RGB", (64, 64), color=(10, 220, 10))
    for x in range(64):
        for y in range(64):
            if x < y:
                img3.putpixel((x, y), (255, 255, 255))
    img3.save(f3, format="PNG")

    report = dedupe.scan_library(tmp_path, use_phash=True)
    assert report.scanned == 3
    assert report.duplicate_count == 1
    assert f1.exists() and f2.exists()

    dedupe.apply_dedupe(report, delete=True)
    assert len(report.deleted) == 1
    assert f1.exists() != f2.exists()
    assert sidecar_a.exists() == f1.exists()
    assert sidecar_b.exists() == f2.exists()
    assert f3.exists()


def test_cmd_dedupe_json(tmp_path, capsys):
    f1 = tmp_path / "x.png"
    f2 = tmp_path / "y.png"
    _write_img(f1, (100, 100, 200))
    f2.write_bytes(f1.read_bytes())

    args = argparse.Namespace(
        out=str(tmp_path),
        delete=False,
        exact_only=True,
        threshold=8,
        json=True,
        db=str(tmp_path / "state.sqlite3"),
    )
    rc = asyncio.run(cli.cmd_dedupe(args))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["duplicates"] == 1
    assert payload["deleted"] == 0


def test_presets_crud(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert presets.load_presets() == {}

    answers = {
        "sources": ["gelbooru", "danbooru"],
        "tags": "hatsune_miku",
        "source_tags": {},
        "limit": 30,
        "order": "top",
        "rating": "safe",
        "aspect": (1.5, 1.8),
        "out": tmp_path / "out",
    }
    presets.save_preset("miku_wp", answers)
    loaded = presets.load_presets()
    assert "miku_wp" in loaded
    defaults = presets.preset_to_defaults(loaded["miku_wp"])
    assert defaults["aspect"] == (1.5, 1.8)
    assert defaults["geometry"] == "wallpapers"
    assert defaults["limit"] == 30

    custom_defaults = presets.preset_to_defaults({"aspect": [0.75, 1.25]})
    assert custom_defaults["geometry"] == "custom"
    assert custom_defaults["aspect_text"] == "0.75:1.25"
    assert presets.preset_to_defaults({"aspect": None})["geometry"] == "none"

    assert presets.delete_preset("miku_wp") is True
    assert presets.delete_preset("miku_wp") is False
    assert presets.load_presets() == {}


def test_suggestive_blocks_explicit_tags(tmp_path):
    dl = Downloader.__new__(Downloader)
    dl._min_score = None
    dl._rating_include = set(SUGGESTIVE_RATINGS)
    dl._blacklist = frozenset()
    dl._ai_filter = False
    dl._aspect_range = None
    dl._aspect_unknown = "keep"

    bad = Post(id="1", source="rule34", file_url="https://x/1.jpg", rating="q", tags=("1girl", "pussy", "sex"))
    ok = Post(id="2", source="rule34", file_url="https://x/2.jpg", rating="q", tags=("1girl", "bikini", "swimsuit"))
    assert dl.passes_filters(bad) is False
    assert dl.passes_filters(ok) is True
