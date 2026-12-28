"""Streaming download engine.

Files are written in 128 KiB chunks against a ~2 MiB buffer, so a stalled or
oversized transfer never holds more than a slice of the file in memory. The
HTTP session uses a DoH resolver because local DNS often refuses the boards'
CDNs (``img4.gelbooru.com``, ``api-cdn.rule34.xxx``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from collections.abc import Iterable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import aiofiles
import aiohttp
from rich import get_console
from rich.cells import cell_len, set_cell_size
from rich.console import RenderableType
from rich.progress import Progress, Task
from rich.text import Text

from . import USER_AGENT, XBOORU_HEADERS, preview
from .config import DEFAULT_CONCURRENCY
from .db import Database
from .filters import AI_ART_TAGS, EXPLICIT_CONTENT_TAGS, aspect_state, blacklist_hits
from .media import SIDECAR_DIR, VIDEO_EXTENSIONS, media_kind, media_paths, media_subdir, rating_bucket
from .meta import ext_for_file_url, ext_from_content_type, filename_for, write_sidecar
from .models import Post
from .net.doh import DoHResolver, build_connector
from .perceptual import is_duplicate, phash_of_file
from .providers import E621_USER_AGENT, Provider, ProviderClient, ProviderError, zerochan_user_agent

LOG = logging.getLogger(__name__)

CHUNK_SIZE = 128 * 1024
BUFFER_SIZE = 2 * 1024 * 1024
MAX_ATTEMPTS = 3
MAX_429_ATTEMPTS = 5
BATCH_SIZE = 20

#: Adaptive pool tuning. Tuned so a 100 Mbit/s line (~11-12 MiB/s) actively
#: scales up past the initial pool while backing off immediately on 429/timeout.
ADAPTIVE_INTERVAL = 1.5
#: Sustained throughput above which the pool is allowed to grow (~28 Mbit/s).
SCALE_UP_SPEED = 3.5 * 1024 * 1024
#: Below this the line is quiet and extra sockets are reclaimed back to floor.
SCALE_DOWN_SPEED = 1.0 * 1024 * 1024
#: A short window, so one fast file cannot permanently inflate the pool.
SPEED_WINDOW = 0.5
#: Seconds a host stays throttled after a 429 or a timeout before the pool is
#: allowed to grow again. Backing off must be instant; recovering must be slow.
COOLDOWN = 20.0
#: The pool never grows past this multiple of what the user asked for, so an
#: adaptive run cannot quietly open dozens of sockets on a modest connection.
ADAPTIVE_HEADROOM = 2.5
#: Absolute ceiling, matching the config's own cap.
MAX_POOL = 20

_ACTIVE_PARTS: ContextVar[set[Path] | None] = ContextVar("bdl_active_parts", default=None)

DOWNLOADED = "downloaded"
SKIPPED = "skipped"
DUPLICATE = "duplicate"
BLOCKED = "blocked"
FAILED = "failed"

# Re-exported so callers that used the old layout module keep working.
VIDEO_EXTS = VIDEO_EXTENSIONS
__all__ = [
    "BATCH_SIZE",
    "BLOCKED",
    "DOWNLOADED",
    "DUPLICATE",
    "FAILED",
    "SIDECAR_DIR",
    "SKIPPED",
    "AdaptivePool",
    "BatchStats",
    "Downloader",
    "TransferProgress",
    "media_paths",
    "media_subdir",
    "rating_bucket",
]


def _fmt_bytes(n: int | float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def _fmt_speed(bps: float) -> str:
    return f"{_fmt_bytes(bps)}/s" if bps else "—"


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _blocks(pct: float, width: int = 16) -> str:
    filled = max(0, min(width, round(pct / 100 * width)))
    return "█" * filled + "░" * (width - filled)


# Braille spinner: one frame per rendered tick, so it animates while bytes land.
_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _spinner() -> str:
    return _SPINNER_FRAMES[int(time.monotonic() * 12) % len(_SPINNER_FRAMES)]


def _gauge(pct: float, width: int) -> tuple[str, str]:
    """Тонкая линия прогресса: заполненная `━` и пустая `─`."""
    filled = max(0, min(width, round(pct / 100 * width)))
    return "━" * filled, "─" * (width - filled)


def _clip(text: str, width: int) -> str:
    """Trim *text* to a terminal cell budget, with an ellipsis when cut."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    return set_cell_size(text, width - 1) + "…"


def _pad(text: str, width: int) -> str:
    """Pad by rendered cell width, so wide characters keep the columns aligned."""
    clipped = _clip(text, width)
    return clipped + " " * max(0, width - cell_len(clipped))


_BAR_CELLS = 13
_NUM_CELLS = 10
_SPEED_CELLS = 12
_COUNTER_CELLS = 10


def _cell(text: str, width: int) -> str:
    """Right-align *text* in a fixed cell, clipping rather than overflowing."""
    if cell_len(text) >= width:
        return _clip(text, width)
    return " " * (width - cell_len(text)) + text


def _num(n: int | float) -> str:
    """A byte figure padded to a fixed width, keeping the unit right-aligned."""
    return _cell(_fmt_bytes(n), _NUM_CELLS)


def _speed_cell(bps: float) -> str:
    return _cell(_fmt_speed(bps), _SPEED_CELLS)


class _TransferDisplay(Progress):
    """Progress that draws every row as one hard-clipped line."""

    def __init__(self) -> None:
        super().__init__(transient=True)
        self.total_bytes = 0
        self.speed = 0.0
        self.planned_bytes = 0
        self.pool_limit = 0
        self.window_speed = 0.0

    def _width(self) -> int:
        live = getattr(self, "live", None)
        console = live.console if live is not None else get_console()
        return max(24, console.width)

    def get_renderables(self) -> Iterable[RenderableType]:
        width = self._width()
        lines: list[Text] = []
        file_tasks: list[Task] = []
        for task in self.tasks:
            if not task.visible:
                continue
            if task.fields.get("aggregate"):
                line = self._aggregate_line(task, width)
                line.truncate(width)
                lines.append(line)
            else:
                file_tasks.append(task)

        max_rows = 6
        for task in file_tasks[:max_rows]:
            line = self._file_line(task, width)
            line.truncate(width)
            lines.append(line)
        if len(file_tasks) > max_rows:
            extra = len(file_tasks) - max_rows
            lines.append(Text(f"  … и ещё {extra} в загрузке", style="dim"))
        yield Text("\n").join(lines) if lines else Text("")

    def _file_line(self, task: Task, width: int) -> Text:
        total = float(task.total or 0)
        pct = min(task.completed / total * 100, 100) if total else 0.0
        filled, empty = _gauge(pct, _BAR_CELLS)
        speed = float(task.fields.get("speed", 0.0))
        sizes = f"{_num(task.completed)} / {_num(total)}"
        if speed > 0 and total > task.completed:
            eta = f" {_fmt_duration((total - task.completed) / speed):>5}"
        else:
            eta = "      "
        fixed = 2 + _BAR_CELLS + 1 + 4 + 3 + _SPEED_CELLS + 3 + cell_len(sizes) + len(eta) + 3
        name_width = max(8, width - fixed)
        bar_color = "green" if pct >= 100 else "cyan"
        return Text.assemble(
            ("✔ " if pct >= 100 else _spinner() + " ", bar_color),
            (filled, bar_color),
            (empty, "grey30"),
            " ",
            (f"{pct:>3.0f}%", bar_color if pct >= 100 else ""),
            (" │ ", "grey37"),
            (_speed_cell(speed), ""),
            (" │ ", "grey37"),
            (sizes, ""),
            (eta, "dim"),
            (" │ ", "grey37"),
            (_pad(str(task.description), name_width), bar_color if pct >= 100 else ""),
        )

    def _aggregate_line(self, task: Task, width: int) -> Text:
        gauge_width = max(8, min(20, width // 5))
        processed, listed = float(task.completed), float(task.total or 0)
        pct = min(processed / listed * 100, 100) if listed else 0.0
        filled, empty = _gauge(pct, gauge_width)
        bar_color = "green" if pct >= 100 else "cyan"
        lead = "✔ " if pct >= 100 else _spinner() + " "
        line = Text.assemble(
            (lead, bar_color),
            (filled, bar_color),
            (empty, "grey30"),
            " ",
            (f"{pct:>3.0f}%", f"bold {bar_color}"),
            " ",
            (_cell(f"{int(processed)} / {int(listed)}", _COUNTER_CELLS), "bold"),
            (" │ ", "grey37"),
            (_cell(_fmt_bytes(self.total_bytes), _NUM_CELLS), f"bold {bar_color}"),
            (" │ ", "grey37"),
            (_speed_cell(self.speed), bar_color),
        )
        if self.planned_bytes > self.total_bytes and self.speed > 0:
            remaining = (self.planned_bytes - self.total_bytes) / self.speed
            line.append_text(Text.assemble("  ", (f"ETA {_fmt_duration(remaining)}", "dim")))
        dl_cnt = task.fields.get("dl")
        if dl_cnt is not None:
            skip_cnt = int(task.fields.get("skip", 0))
            fail_cnt = int(task.fields.get("fail", 0))
            dup_cnt = int(task.fields.get("dup", 0))
            blk_cnt = int(task.fields.get("blk", 0))
            line.append_text(Text.assemble("  ", (f"✓{dl_cnt}", "green")))
            if skip_cnt:
                line.append_text(Text.assemble(" ", (f"={skip_cnt}", "yellow")))
            if dup_cnt:
                line.append_text(Text.assemble(" ", (f"~{dup_cnt}", "cyan")))
            if blk_cnt:
                line.append_text(Text.assemble(" ", (f"!{blk_cnt}", "magenta")))
            if fail_cnt:
                line.append_text(Text.assemble(" ", (f"✗{fail_cnt}", "bold red")))
        else:
            line.append_text(Text.assemble("  ", (str(task.fields.get("counts", "")), "green")))
        if self.pool_limit:
            line.append_text(Text.assemble("  ", (f"⇅{self.pool_limit}", "magenta")))
        line.append_text(Text.assemble("  ", (_fmt_duration(task.elapsed), "dim")))
        return line


class TransferProgress:
    """One aggregate line plus a row per file that is still in flight."""

    def __init__(self) -> None:
        self._progress = _TransferDisplay()
        self._agg_task: int | None = None
        self._total_bytes = 0
        self._speed = 0.0
        self._planned_bytes = 0
        self._w_start = time.monotonic()
        self._w_bytes = 0
        self._console = get_console()
        self._total_items = 0
        self._processed = 0
        self._downloaded = 0
        self._skipped = 0
        self._failed = 0
        self._duplicates = 0
        self._blocked = 0

    def _task(self, task_id: int) -> Task | None:
        for task in self._progress.tasks:
            if task.id == task_id:
                return task
        return None

    def start(self, label: str, total: int) -> None:
        self._total_items = total
        self._progress.start()
        self._agg_task = self._progress.add_task(label, total=total, aggregate=True)

    def add_total(self, delta: int) -> None:
        self._total_items += max(0, delta)
        if self._agg_task is not None:
            self._progress.update(self._agg_task, total=self._total_items)

    def set_planned(self, total_bytes: int) -> None:
        self._planned_bytes = max(0, total_bytes)
        self._progress.planned_bytes = self._planned_bytes

    def add_planned(self, extra_bytes: int) -> None:
        self._planned_bytes += max(0, extra_bytes)
        self._progress.planned_bytes = self._planned_bytes

    def adaptive_note(self, limit: int, speed: float) -> None:
        self._progress.pool_limit = limit
        self._progress.window_speed = speed

    def _refresh_speed(self) -> None:
        now = time.monotonic()
        if (window := now - self._w_start) >= 0.4:
            instant = self._w_bytes / window
            self._speed = instant if self._speed == 0 else self._speed * 0.6 + instant * 0.4
            self._w_start = now
            self._w_bytes = 0
        self._progress.speed = self._speed

    def record_outcome(self, status: str) -> None:
        """Increment shared counters safely when multiple boards run concurrently."""
        self._processed += 1
        if status == DOWNLOADED:
            self._downloaded += 1
        elif status == SKIPPED:
            self._skipped += 1
        elif status == DUPLICATE:
            self._duplicates += 1
        elif status == BLOCKED:
            self._blocked += 1
        else:
            self._failed += 1
        self.update_aggregate(
            self._processed,
            self._downloaded,
            self._skipped,
            self._failed,
            self._duplicates,
            self._blocked,
        )

    def update_aggregate(
        self,
        processed: int,
        downloaded: int,
        skipped: int,
        failed: int,
        duplicates: int = 0,
        blocked: int = 0,
    ) -> None:
        if self._agg_task is None:
            return
        self._refresh_speed()
        counts = f"+{downloaded} ={skipped} x{failed}"
        if duplicates:
            counts += f" ~{duplicates}"
        if blocked:
            counts += f" !{blocked}"
        self._progress.update(
            self._agg_task,
            completed=processed,
            counts=counts,
            dl=downloaded,
            skip=skipped,
            fail=failed,
            dup=duplicates,
            blk=blocked,
        )

    def add_bytes(self, n: int) -> None:
        self._total_bytes += n
        self._w_bytes += n
        self._progress.total_bytes = self._total_bytes
        self._refresh_speed()

    def begin_file(self, name: str, content_length: int | None) -> int:
        short = name if len(name) <= 42 else name[:39] + "…"
        now = time.monotonic()
        return self._progress.add_task(short, total=content_length, speed=0.0, w_start=now, w_bytes=0)

    def chunk(self, task_id: int, nbytes: int) -> None:
        task = self._task(task_id)
        if task is None:
            return
        now = time.monotonic()
        self._progress.update(task_id, advance=nbytes)
        window = now - float(task.fields.get("w_start", now))
        w_bytes = int(task.fields.get("w_bytes", 0)) + nbytes
        if window >= 0.4:
            instant = w_bytes / window
            prev = float(task.fields.get("speed", 0.0))
            self._progress.update(task_id, speed=prev * 0.6 + instant * 0.4, w_start=now, w_bytes=0)
        else:
            self._progress.update(task_id, w_bytes=w_bytes)
        self.add_bytes(nbytes)

    def finish_file(self, task_id: int) -> None:
        if self._task(task_id) is None:
            return
        self._progress.remove_task(task_id)

    def log(self, message: str, *args: object) -> None:
        self._console.print(message % args if args else message, markup=False, highlight=False, style="dim")

    def stop(self) -> None:
        self._progress.stop()


class AdaptivePool:
    """A pool whose size follows the line, with a separate leash per host."""

    def __init__(self, initial: int, *, ceiling: int, floor: int | None = None) -> None:
        self._limit = max(1, initial)
        self._floor = max(1, floor if floor is not None else initial)
        self._ceiling = max(self._floor, ceiling)
        self._in_flight = 0
        self._cond = asyncio.Condition()
        self._host_used: dict[str, int] = {}
        self._base_host_cap: dict[str, int] = {
            "static.zerochan.net": 2,
            "s3.zerochan.net": 2,
            "www.zerochan.net": 2,
        }
        self._host_cap: dict[str, int] = {}
        self._penalised: dict[str, float] = {}

    @staticmethod
    def host_key(url: str) -> str:
        try:
            return urlsplit(url).netloc.lower()
        except ValueError:
            return ""

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_flight(self) -> int:
        return self._in_flight

    def _base_cap_for(self, host: str) -> int:
        if host in self._base_host_cap:
            return self._base_host_cap[host]
        if host == "zerochan.net" or host.endswith(".zerochan.net"):
            return 2
        return self._limit

    def host_cap(self, host: str) -> int:
        base = self._base_cap_for(host)
        dynamic = self._host_cap.get(host, self._limit)
        return min(self._limit, base, dynamic)

    def penalised(self, host: str, now: float | None = None) -> bool:
        until = self._penalised.get(host)
        if until is None:
            return False
        return (time.monotonic() if now is None else now) < until

    def penalise(self, host: str, seconds: float = COOLDOWN) -> int:
        cap = max(1, self.host_cap(host) // 2)
        self._host_cap[host] = cap
        self._penalised[host] = time.monotonic() + seconds
        return cap

    def relax(self, host: str, step: int = 1) -> bool:
        """Give a previously penalised host back one place after its cooldown expires."""
        if self.penalised(host):
            return False
        current = self._host_cap.get(host)
        ceiling = min(self._limit, self._base_cap_for(host))
        if current is None or current >= ceiling:
            self._host_cap.pop(host, None)
            self._penalised.pop(host, None)
            return False
        self._host_cap[host] = min(ceiling, current + max(1, step))
        if self._host_cap[host] >= ceiling:
            self._host_cap.pop(host, None)
            self._penalised.pop(host, None)
        return True

    async def set_limit(self, target: int, *, notify: bool = True) -> bool:
        target = max(self._floor, min(self._ceiling, target))
        if target == self._limit:
            return False
        self._limit = target
        if notify:
            async with self._cond:
                self._cond.notify_all()
        return True

    async def acquire(self, host: str = "") -> None:
        async with self._cond:
            while True:
                if self._in_flight < self._limit and self._host_used.get(host, 0) < self.host_cap(host):
                    self._in_flight += 1
                    self._host_used[host] = self._host_used.get(host, 0) + 1
                    return
                await self._cond.wait()

    async def release(self, host: str = "") -> None:
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            if host in self._host_used:
                self._host_used[host] = max(0, self._host_used[host] - 1)
            self._cond.notify_all()

    def throttled_hosts(self) -> list[str]:
        """Hosts currently serving an active cooldown."""
        return [host for host in self._penalised if self.penalised(host)]

    def capped_hosts(self) -> list[str]:
        """Hosts with a lowered per-host cap (including ones ready to relax)."""
        return list(self._host_cap)


class _PoolGuard:
    """Context manager that always gives its transfer place back."""

    __slots__ = ("_host", "_pool")

    def __init__(self, pool: AdaptivePool, host: str) -> None:
        self._pool = pool
        self._host = host

    async def __aenter__(self) -> None:
        await self._pool.acquire(self._host)

    async def __aexit__(self, *exc: object) -> None:
        await self._pool.release(self._host)


@dataclass(slots=True)
class BatchStats:
    found: int = 0
    reported: int = 0
    filtered: int = 0
    downloaded: int = 0
    skipped: int = 0
    duplicates: int = 0
    blocked: int = 0
    failed: int = 0
    unknown_aspect: int = 0
    failures: list[tuple[Post, str]] = field(default_factory=list)


class Downloader:
    def __init__(
        self,
        db: Database,
        *,
        out_root: Path,
        concurrency: int = DEFAULT_CONCURRENCY,
        adaptive: bool = True,
        media_timeout: float = 600.0,
        proxy: str = "",
        force: bool = False,
        sidecar: bool = False,
        checksum: bool = False,
        max_size_mb: int | None = None,
        min_score: int | None = None,
        rating_include: set[str] | None = None,
        blacklist: set[str] | None = None,
        ai_filter: bool = True,
        aspect_range: tuple[float, float] | None = None,
        aspect_unknown: str = "keep",
        progress: bool = False,
        dedup: bool = True,
        preview: bool = False,
        zerochan_username: str = "",
    ) -> None:
        self._db = db
        self._out_root = out_root
        self._requested_concurrency = max(1, concurrency)
        self._adaptive = adaptive
        self._pool = AdaptivePool(
            self._requested_concurrency,
            ceiling=self._pool_ceiling(),
            floor=self._pool_floor(),
        )
        self._window_bytes = 0
        self._window_start = time.monotonic()
        self._failure_count = 0
        self._media_timeout = media_timeout
        self._proxy = proxy or None
        self._force = force
        self._sidecar = sidecar
        self._checksum = checksum
        self._max_bytes = max_size_mb * 1024 * 1024 if max_size_mb else None
        self._min_score = min_score
        self._rating_include = rating_include
        self._blacklist = {tag.lower() for tag in (blacklist or set())}
        self._ai_filter = ai_filter
        self._aspect_range = aspect_range
        self._aspect_unknown = aspect_unknown
        self._progress_enabled = progress
        self._dedup = dedup
        self._preview = preview
        self._zerochan_username = zerochan_username.strip()
        self._preview_paths: list[Path] = []
        self._phashes: list[tuple[str, str]] | None = None
        self._phash_lock = asyncio.Lock()
        self._bar: TransferProgress | None = None
        self._session: aiohttp.ClientSession | None = None
        self._resolver = DoHResolver(proxy=self._proxy)

    async def open(self) -> None:
        if self._session is not None and not self._session.closed:
            return
        connector, session_proxy = build_connector(self._proxy, self._resolver, limit=48, limit_per_host=20)
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self._media_timeout, connect=10, sock_read=90),
            connector=connector,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            proxy=session_proxy,
        )

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        await self._resolver.close()

    async def __aenter__(self) -> Downloader:
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    @staticmethod
    async def collect_posts(
        client: ProviderClient,
        provider_key: str,
        tags: str,
        limit: int,
        per_page: int,
        order: str = "",
    ) -> list[Post]:
        posts: list[Post] = []
        seen: set[str] = set()
        max_pages = max(1, (limit + per_page - 1) // per_page + 5)
        for page in range(1, max_pages + 1):
            if len(posts) >= limit:
                break
            result = await client.search(provider_key, tags, page, per_page, order)
            fresh = [post for post in result.posts if post.uid not in seen]
            if not fresh:
                break
            for post in fresh:
                if len(posts) >= limit:
                    break
                seen.add(post.uid)
                posts.append(post)
            if result.exhausted:
                break
        return posts

    def aspect_verdict(self, post: Post) -> bool | None:
        if self._aspect_range is None:
            return True
        return aspect_state(post, *self._aspect_range)

    def passes_filters(self, post: Post) -> bool:
        score_ok = self._min_score is None or (post.score is not None and post.score >= self._min_score)
        rating_ok = self._rating_include is None or post.rating in self._rating_include
        # Если пользователь просил safe/suggestive (без explicit/e), режем явные 18+ теги
        explicit_ok = True
        if self._rating_include is not None and not (self._rating_include & {"explicit", "e"}):
            explicit_ok = not blacklist_hits(post.tags, EXPLICIT_CONTENT_TAGS)
        blacklist_ok = not blacklist_hits(post.tags, self._blacklist)
        ai_ok = not (self._ai_filter and blacklist_hits(post.tags, AI_ART_TAGS))
        verdict = self.aspect_verdict(post)
        aspect_ok = verdict is True or (verdict is None and self._aspect_unknown == "keep")
        return score_ok and rating_ok and explicit_ok and blacklist_ok and ai_ok and aspect_ok

    @staticmethod
    def _sha256_of_file(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(CHUNK_SIZE), b""):
                digest.update(chunk)
        return digest.hexdigest()

    async def _already_have(self, post: Post, final_path: Path) -> bool:
        if self._force:
            return False

        if await self._db.has(post.uid):
            if not self._checksum:
                return True
            recorded_path, recorded_hash = await self._db.file_and_hash(post.uid)
            if recorded_path and recorded_hash:
                path = Path(recorded_path)
                if not await asyncio.to_thread(path.is_file):
                    self._warn("recorded file is gone, re-downloading: %s", path)
                elif await asyncio.to_thread(self._sha256_of_file, path) == recorded_hash:
                    return True
                else:
                    self._warn("checksum mismatch, re-downloading: %s", path)
        elif await asyncio.to_thread(final_path.is_file):
            LOG.debug("file on disk but not in database: %s", final_path)
            return True

        if self._checksum and await asyncio.to_thread(final_path.is_file):
            digest = await asyncio.to_thread(self._sha256_of_file, final_path)
            if await self._db.has_sha256(digest, exclude_uid=post.uid):
                LOG.debug("same content already stored under another uid: %s", final_path)
                return True
        return False

    def _warn(self, message: str, *args: object) -> None:
        if self._bar is not None:
            self._bar.log(message, *args)
        else:
            LOG.warning(message, *args)

    def _is_duplicate_picture(self, phash: str, uid: str = "") -> bool:
        if self._phashes is None:
            return False
        return any(is_duplicate(phash, known) for known_uid, known in self._phashes if known_uid != uid)

    async def _load_phashes(self) -> None:
        if not self._dedup or self._phashes is not None:
            return
        async with self._phash_lock:
            if self._phashes is None:
                self._phashes = await self._db.all_phashes()

    def _remember_phash(self, uid: str, phash: str | None) -> None:
        if self._phashes is not None and phash:
            self._phashes.append((uid, phash))

    def collect_preview(self, path: Path) -> None:
        self._preview_paths.append(path)

    def show_previews(self) -> None:
        paths, self._preview_paths = self._preview_paths, []
        if not paths or not preview.available():
            return
        try:
            preview.show_many(paths)
        except (OSError, ValueError) as exc:
            LOG.debug("previews failed: %s", exc)

    async def _curl_cffi_download(
        self,
        url: str,
        headers: dict[str, str],
        tmp_path: Path,
        digest: hashlib._Hash | None,
    ) -> tuple[int, int, str] | None:
        """Optional media download fallback via ``curl_cffi`` on HTTP 403.

        Returns ``(status, written_bytes, content_type)`` or ``None`` if unavailable.
        """
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError:
            return None
        proxies = {"http": self._proxy, "https": self._proxy} if self._proxy else None
        try:
            async with AsyncSession(impersonate="chrome", timeout=min(self._media_timeout, 120.0)) as session:
                resp = await session.get(url, headers=headers, proxies=proxies)
                status = int(resp.status_code)
                content_type = str(resp.headers.get("content-type") or resp.headers.get("Content-Type") or "")
                if status >= 400:
                    return status, 0, content_type
                content = resp.content or b""
                if self._max_bytes is not None and len(content) > self._max_bytes:
                    return status, len(content), content_type
                if digest is not None:
                    digest.update(content)
                await asyncio.to_thread(tmp_path.write_bytes, content)
                self._window_bytes += len(content)
                return status, len(content), content_type
        except Exception as exc:
            LOG.debug("curl_cffi media fallback failed for %s: %s", url, exc)
            await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
            return None

    async def download_post(
        self,
        provider: Provider,
        post: Post,
        *,
        bar: TransferProgress | None = None,
        active_parts: set[Path] | None = None,
    ) -> tuple[str, str | None, tuple | None]:
        """Download one post; returns ``(status, error, metadata_row)``."""
        active_bar = bar if bar is not None else self._bar
        if active_parts is None:
            active_parts = _ACTIVE_PARTS.get()
        ext = ext_for_file_url(post.file_url) or ".bin"
        filename = filename_for(post, ext)
        media_dir, sidecar_dir = media_paths(
            self._out_root, provider.key, post, ext, kind=media_kind(post, self._aspect_range, ext)
        )
        final_path = media_dir / filename
        tmp_path = media_dir / f".{filename}.part"

        if await self._already_have(post, final_path):
            return SKIPPED, None, None

        media_dir.mkdir(parents=True, exist_ok=True)
        if self._sidecar:
            sidecar_dir.mkdir(parents=True, exist_ok=True)

        headers = {"Referer": f"{provider.base_url.rstrip('/')}/"}
        if provider.key == "xbooru":
            headers = dict(XBOORU_HEADERS)
            headers["Referer"] = f"{provider.base_url.rstrip('/')}/"
        elif provider.key == "zerochan":
            headers["User-Agent"] = zerochan_user_agent(self._zerochan_username)
        elif provider.key in ("e621", "e926"):
            headers["User-Agent"] = E621_USER_AGENT
        last_error: Exception | None = None
        candidates = (post.file_url, *post.alternate_urls)
        cand_index = 0
        attempt = 0
        rate_attempts = 0
        size = 0
        digest: hashlib._Hash | None = None
        transferred = False

        while attempt < MAX_ATTEMPTS and rate_attempts < MAX_429_ATTEMPTS:
            url = candidates[cand_index]
            host = AdaptivePool.host_key(url)
            retry_pause: float | None = None
            try:
                async with self._pool_guard(host), self._session.get(url, headers=headers) as resp:  # type: ignore[union-attr]
                    if resp.status == 429:
                        retry_pause = _retry_after(resp.headers.get("Retry-After"), rate_attempts)
                        cap = self._pool.penalise(host)
                        LOG.debug(
                            "%s: rate limited, backing off to %d parallel and sleeping %.1fs",
                            host or url,
                            cap,
                            retry_pause,
                        )
                    elif resp.status == 404:
                        cand_index += 1
                        if cand_index < len(candidates):
                            continue
                        return FAILED, "404 — removed from the board", None
                    elif resp.status >= 500:
                        raise _RetryableError(f"HTTP {resp.status}")
                    elif resp.status == 403:
                        digest = hashlib.sha256() if self._checksum else None
                        if active_parts is not None:
                            active_parts.add(tmp_path)
                        cffi = await self._curl_cffi_download(url, headers, tmp_path, digest)
                        if cffi is None or cffi[0] >= 400:
                            if active_parts is not None:
                                active_parts.discard(tmp_path)
                            await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
                            return BLOCKED, f"HTTP {resp.status}", None
                        _c_status, size, c_type = cffi
                        chosen_ext = ext_for_file_url(url) or ".bin"
                        if chosen_ext == ".bin":
                            chosen_ext = ext_from_content_type(c_type, fallback=".bin")
                        if chosen_ext != ext:
                            ext = chosen_ext
                            filename = filename_for(post, ext)
                            media_dir, sidecar_dir = media_paths(
                                self._out_root, provider.key, post, ext, kind=media_kind(post, self._aspect_range, ext)
                            )
                            new_final = media_dir / filename
                            new_tmp = media_dir / f".{filename}.part"
                            if await self._already_have(post, new_final):
                                if active_parts is not None:
                                    active_parts.discard(tmp_path)
                                await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
                                return SKIPPED, None, None
                            media_dir.mkdir(parents=True, exist_ok=True)
                            if self._sidecar:
                                sidecar_dir.mkdir(parents=True, exist_ok=True)
                            if tmp_path != new_tmp and tmp_path.is_file():
                                await asyncio.to_thread(os.replace, tmp_path, new_tmp)
                                if active_parts is not None:
                                    active_parts.discard(tmp_path)
                                    active_parts.add(new_tmp)
                            final_path, tmp_path = new_final, new_tmp
                        transferred = True
                        break
                    elif resp.status == 401:
                        return BLOCKED, f"HTTP {resp.status}", None
                    elif resp.status >= 400:
                        return FAILED, f"HTTP {resp.status}", None
                    else:
                        chosen_ext = ext_for_file_url(url) or ".bin"
                        if chosen_ext == ".bin":
                            chosen_ext = ext_from_content_type(resp.headers.get("Content-Type", ""), fallback=".bin")
                        if chosen_ext != ext:
                            ext = chosen_ext
                            filename = filename_for(post, ext)
                            media_dir, sidecar_dir = media_paths(
                                self._out_root, provider.key, post, ext, kind=media_kind(post, self._aspect_range, ext)
                            )
                            final_path = media_dir / filename
                            tmp_path = media_dir / f".{filename}.part"
                            if await self._already_have(post, final_path):
                                return SKIPPED, None, None
                            media_dir.mkdir(parents=True, exist_ok=True)
                            if self._sidecar:
                                sidecar_dir.mkdir(parents=True, exist_ok=True)

                        length = resp.content_length
                        if self._max_bytes is not None and length is not None and length > self._max_bytes:
                            return FAILED, f"exceeds --max-size-mb ({length} bytes)", None

                        progress_task = (
                            active_bar.begin_file(f"{filename}", resp.content_length) if active_bar is not None else None
                        )
                        digest = hashlib.sha256() if self._checksum else None
                        if active_parts is not None:
                            active_parts.add(tmp_path)
                        try:
                            size = await self._stream_to_file(resp, tmp_path, digest, active_bar, progress_task)
                        except BaseException:
                            if active_parts is not None:
                                active_parts.discard(tmp_path)
                            await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
                            raise
                        finally:
                            if progress_task is not None and active_bar is not None:
                                active_bar.finish_file(progress_task)
                        transferred = True
                        break
            except (_RetryableError, TimeoutError, aiohttp.ClientError) as exc:
                attempt += 1
                last_error = exc
                cap = self._pool.penalise(host) if isinstance(exc, TimeoutError) else self._pool.host_cap(host)
                self._warn(
                    "%s: network error (%s), attempt %d/%d (cap %d)",
                    host or url,
                    exc,
                    attempt,
                    MAX_ATTEMPTS,
                    cap,
                )
                await asyncio.sleep(_backoff(attempt - 1))
                continue

            if retry_pause is not None:
                rate_attempts += 1
                last_error = _RetryableError("HTTP 429")
                await asyncio.sleep(retry_pause)

        if not transferred:
            if active_parts is not None:
                active_parts.discard(tmp_path)
            return FAILED, str(last_error) if last_error else "net-error", None

        # Post-processing runs *outside* the network pool guard so Pillow pHash
        # decoding and disk renames never occupy a download slot.
        if self._max_bytes is not None and size > self._max_bytes:
            if active_parts is not None:
                active_parts.discard(tmp_path)
            await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
            return FAILED, f"exceeds --max-size-mb ({size} bytes)", None
        if size == 0:
            if active_parts is not None:
                active_parts.discard(tmp_path)
            await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
            return FAILED, "empty file", None

        phash = await asyncio.to_thread(phash_of_file, tmp_path) if self._dedup else None
        reserved_phash = False
        if phash is not None:
            async with self._phash_lock:
                if self._is_duplicate_picture(phash, post.uid):
                    if active_parts is not None:
                        active_parts.discard(tmp_path)
                    await asyncio.to_thread(tmp_path.unlink, missing_ok=True)
                    return DUPLICATE, None, None
                self._remember_phash(post.uid, phash)
                reserved_phash = True

        try:
            await asyncio.to_thread(os.replace, tmp_path, final_path)
        except BaseException:
            if reserved_phash and self._phashes is not None:
                with suppress(ValueError):
                    self._phashes.remove((post.uid, phash))
            raise
        if active_parts is not None:
            active_parts.discard(tmp_path)
        sha256 = digest.hexdigest() if digest else None
        if self._sidecar:
            await asyncio.to_thread(
                write_sidecar, sidecar_dir / f"{filename}.json", post, time.time(), sha256
            )
        if self._preview:
            await asyncio.to_thread(self.collect_preview, final_path)
        return (
            DOWNLOADED,
            None,
            self._metadata_row(post, final_path, size, filename, sha256, phash),
        )

    def _pool_guard(self, host: str) -> _PoolGuard:
        return _PoolGuard(self._pool, host)

    def _pool_ceiling(self) -> int:
        if not self._adaptive:
            return self._requested_concurrency
        return min(MAX_POOL, max(self._requested_concurrency, int(self._requested_concurrency * ADAPTIVE_HEADROOM)))

    def _pool_floor(self) -> int:
        return self._requested_concurrency

    async def _adapt_pool(self, speed: float, failures: int, previous_failures: int) -> None:
        """Grow or shrink the pool from the throughput the last window saw."""
        if not self._adaptive:
            return
        if failures > previous_failures:
            before = self._pool.limit
            await self._pool.set_limit(max(self._pool_floor(), before - 2))
            if self._pool.limit != before:
                LOG.debug("adaptive: a transfer failed, pool %d -> %d", before, self._pool.limit)
            return

        # Always relax any host whose cooldown has expired on a clean window,
        # regardless of whether overall throughput is above SCALE_DOWN_SPEED.
        relaxed = False
        for host in self._pool.capped_hosts():
            if self._pool.relax(host):
                relaxed = True
        if relaxed:
            async with self._pool._cond:
                self._pool._cond.notify_all()

        if speed >= SCALE_UP_SPEED:
            before = self._pool.limit
            await self._pool.set_limit(min(self._pool_ceiling(), before + 2))
            if self._pool.limit != before:
                LOG.debug(
                    "adaptive: %.1f MiB/s is fast enough, pool %d -> %d",
                    speed / (1024 * 1024),
                    before,
                    self._pool.limit,
                )
        elif speed < SCALE_DOWN_SPEED:
            before = self._pool.limit
            await self._pool.set_limit(max(self._pool_floor(), before - 1))
            if self._pool.limit != before:
                LOG.debug(
                    "adaptive: %.1f MiB/s is not saturating the line, pool %d -> %d",
                    speed / (1024 * 1024),
                    before,
                    self._pool.limit,
                )

    async def _stream_to_file(
        self,
        resp: aiohttp.ClientResponse,
        tmp_path: Path,
        digest: hashlib._Hash | None,
        bar: TransferProgress | None,
        progress_task: int | None,
    ) -> int:
        """Write the response body to disk in buffered chunks."""
        written = 0
        buffer = bytearray()
        async with aiofiles.open(tmp_path, "wb") as handle:
            async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                buffer.extend(chunk)
                written += len(chunk)
                if digest is not None:
                    digest.update(chunk)
                if progress_task is not None and bar is not None:
                    bar.chunk(progress_task, len(chunk))
                self._window_bytes += len(chunk)
                if len(buffer) >= BUFFER_SIZE:
                    await handle.write(bytes(buffer))
                    buffer.clear()
                if self._max_bytes is not None and written > self._max_bytes:
                    break
            if buffer:
                await handle.write(bytes(buffer))
        return written

    @staticmethod
    def _metadata_row(
        post: Post,
        final_path: Path,
        size: int,
        filename: str,
        sha256: str | None,
        phash: str | None = None,
    ) -> tuple:
        return (
            post.uid,
            post.source,
            post.id,
            str(final_path),
            size,
            Path(filename).suffix,
            json.dumps(list(post.tags), ensure_ascii=False),
            post.rating,
            post.width,
            post.height,
            post.score,
            post.file_url,
            sha256,
            phash,
            time.time(),
        )

    @staticmethod
    async def _cleanup_active_parts(parts: set[Path]) -> None:
        if not parts:
            return
        pending = list(parts)
        parts.clear()

        def cleanup() -> None:
            for part in pending:
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    LOG.debug("could not remove %s", part)

        await asyncio.to_thread(cleanup)

    async def run_batch(
        self,
        client: ProviderClient,
        provider: Provider,
        tags: str,
        *,
        limit: int,
        per_page: int,
        order: str = "",
        shared_bar: TransferProgress | None = None,
    ) -> BatchStats:
        stats = BatchStats()
        known = set() if self._force else await self._db.all_uids()
        todo: list[Post] = []
        seen: set[str] = set()
        filtered = 0
        unknown_aspect = 0
        already = 0
        max_pages = max(10, (limit + per_page - 1) // per_page + 20)
        page = 1
        while len(todo) < limit and page <= max_pages:
            try:
                result = await client.search(provider.key, tags, page, per_page, order)
            except ProviderError as exc:
                if page > 1 and "HTTP 404" in str(exc):
                    LOG.debug("%s: page %d returned 404, treating listing as exhausted", provider.key, page)
                    break
                raise
            for post in result.posts:
                if post.uid in seen:
                    continue
                seen.add(post.uid)
                if post.uid in known:
                    already += 1
                    continue
                if not self.passes_filters(post):
                    filtered += 1
                    continue
                if self.aspect_verdict(post) is None:
                    unknown_aspect += 1
                todo.append(post)
                if len(todo) >= limit:
                    break
            if result.exhausted:
                break
            page += 1
        stats.found = len(todo) + filtered
        stats.reported = len(seen)
        stats.skipped = already
        stats.filtered = filtered
        stats.unknown_aspect = unknown_aspect

        own_bar = shared_bar is None
        if own_bar:
            active_bar = TransferProgress() if self._progress_enabled and todo and sys.stdout.isatty() else None
            self._bar = active_bar
            if active_bar is not None:
                active_bar.start(provider.title, len(todo))
        else:
            active_bar = shared_bar
            if todo:
                active_bar.add_total(len(todo))

        await self._load_phashes()

        if len(todo) > 3 and any(post.file_size is not None for post in todo):
            todo.sort(key=lambda post: post.file_size or 0)
            if active_bar is not None:
                planned = sum(post.file_size or 0 for post in todo)
                if own_bar:
                    active_bar.set_planned(planned)
                else:
                    active_bar.add_planned(planned)

        processed = downloaded_n = skipped_n = failed_n = duplicates_n = blocked_n = 0
        batch_meta: list[tuple] = []
        active_parts: set[Path] = set()

        async def monitor() -> None:
            nonlocal failed_n
            seen_failures = 0
            while True:
                await asyncio.sleep(ADAPTIVE_INTERVAL)
                now = time.monotonic()
                window = now - self._window_start
                speed = self._window_bytes / window if window > 0 else 0.0
                self._window_bytes = 0
                self._window_start = now
                if active_bar is not None:
                    active_bar.adaptive_note(self._pool.limit, speed)
                await self._adapt_pool(speed, failed_n, seen_failures)
                seen_failures = failed_n

        async def worker(post: Post) -> tuple[str, str | None, tuple | None]:
            nonlocal processed, downloaded_n, skipped_n, failed_n, duplicates_n, blocked_n
            status, error, meta = (
                await self.download_post(provider, post)
                if own_bar
                else await self.download_post(provider, post, bar=active_bar)
            )
            processed += 1
            if status == DOWNLOADED:
                downloaded_n += 1
                if meta is not None:
                    batch_meta.append(meta)
                    if len(batch_meta) >= BATCH_SIZE:
                        await self._flush(batch_meta)
            elif status == SKIPPED:
                skipped_n += 1
            elif status == DUPLICATE:
                duplicates_n += 1
            elif status == BLOCKED:
                blocked_n += 1
            else:
                failed_n += 1
                self._failure_count += 1
            if active_bar is not None:
                if own_bar:
                    active_bar.update_aggregate(processed, downloaded_n, skipped_n, failed_n, duplicates_n, blocked_n)
                else:
                    active_bar.record_outcome(status)
            return status, error, meta

        monitor_task = (
            asyncio.create_task(monitor())
            if own_bar and self._adaptive and len(todo) > self._requested_concurrency
            else None
        )
        parts_token = _ACTIVE_PARTS.set(active_parts)
        tasks = [asyncio.create_task(worker(post)) for post in todo]
        try:
            results = await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if batch_meta:
                with suppress(BaseException):
                    await asyncio.shield(self._flush(batch_meta))
            raise
        finally:
            _ACTIVE_PARTS.reset(parts_token)
            if monitor_task is not None:
                monitor_task.cancel()
                with suppress(asyncio.CancelledError):
                    await monitor_task
            if batch_meta:
                with suppress(BaseException):
                    await asyncio.shield(self._flush(batch_meta))
            if own_bar and active_bar is not None:
                active_bar.stop()
                self._bar = None
            await self._cleanup_active_parts(active_parts)

        failures_batch: list[tuple] = []
        for (status, error, _meta), post in zip(results, todo, strict=True):
            if status == DOWNLOADED:
                stats.downloaded += 1
            elif status == SKIPPED:
                stats.skipped += 1
            elif status == DUPLICATE:
                stats.skipped += 1
                stats.duplicates += 1
            elif status == BLOCKED:
                stats.failed += 1
                stats.blocked += 1
            else:
                stats.failed += 1
                stats.failures.append((post, error or "unknown"))
                self._warn("failed %s: %s", post.uid, error)
                row = (post.uid, post.source, post.id, (error or "unknown")[:500], time.time())
                failures_batch.append(row)
        if failures_batch:
            await self._db.record_failure_batch(failures_batch)
        return stats

    async def _flush(self, batch: list[tuple]) -> None:
        rows, batch[:] = list(batch), []
        await self._db.record_download_batch(rows)


class _RetryableError(RuntimeError):
    pass


def _backoff(attempt: int) -> float:
    return min(0.4 * (2**attempt), 4.0)


def _retry_after(raw: str | None, attempt: int = 0) -> float:
    if raw:
        try:
            return min(max(float(raw), 0.5), 30.0)
        except (TypeError, ValueError):
            pass
    return min(2.0 * (2**attempt), 16.0)
