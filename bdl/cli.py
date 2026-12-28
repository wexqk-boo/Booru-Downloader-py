"""Command line interface: search, dl, sync, status, blacklist, tags, tui."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json as jsonlib
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .blacklist import (
    add_tags,
    clear_user_blacklist,
    load_blacklist,
    remove_tags,
)
from .config import (
    DEFAULT_CONCURRENCY,
    TURBO_CONCURRENCY,
    ClientSettingsShim,
    clamp_concurrency,
    config_validator,
    default_concurrency,
    default_db_path,
    default_out_dir,
    env_first,
    get_setting,
    load_credentials,
    load_proxy,
    xdg_state_home,
)
from .db import Database
from .downloader import ADAPTIVE_INTERVAL, BatchStats, Downloader, TransferProgress
from .filters import AVATAR_ASPECT, WALLPAPER_ASPECT, parse_aspect_range
from .media import NSFW_RATINGS, SAFE_RATINGS, SUGGESTIVE_RATINGS
from .models import Post
from .notifier import notify
from .providers import ALL, PROVIDERS, CliProviderClient, Provider, ProviderError, resolve_sources
from .stdio import restore_blocking
from .tags.resolver import Resolution

LOG = logging.getLogger("bdl")
SOURCE_CHOICES = [*sorted(PROVIDERS), ALL]

#: How many boards download concurrently when several sources are selected.
#: Running 3 boards at once saturates a 100 Mbit/s line even when single hosts cap at ~1-3 MiB/s.
DEFAULT_PARALLEL_SOURCES = 3

CATEGORY_RATINGS = {
    "safe": SAFE_RATINGS,
    "suggestive": SUGGESTIVE_RATINGS,
    "nsfw": NSFW_RATINGS,
}


def _default_log_file() -> Path:
    raw = env_first("BDL_LOG_FILE", "BOORU_DL_LOG_FILE")
    if raw:
        return Path(raw).expanduser()
    return xdg_state_home() / "bdl" / "bdl.log"


def _setup_logging(verbose: bool, log_file: Path | None = None) -> None:
    from rich import get_console
    from rich.logging import RichHandler

    console_handler = RichHandler(
        console=get_console(),
        show_time=True,
        show_path=False,
        markup=False,
        rich_tracebacks=False,
        omit_repeated_times=False,
        log_time_format="%H:%M:%S",
    )
    console_handler.setFormatter(logging.Formatter("%(message)s"))
    handlers: list[logging.Handler] = [console_handler]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"))
        handlers.append(file_handler)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        handlers=handlers,
        force=True,
    )


def _common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="SQLite path (default: ~/.local/share/bdl/downloads.sqlite3)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help=".env file with API keys (default: ~/.config/bdl/.env, ./.env, or package dir)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="log file (default: ~/.local/state/bdl/bdl.log, or $BOORU_DL_LOG_FILE)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


def _add_batch_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, default=100, help="posts to fetch per source")
    parser.add_argument("--per-page", type=int, default=50, help="posts per API request")
    parser.add_argument("--out", type=Path, default=None, help="output root (one subfolder per source)")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help=f"parallel downloads (default: config, else {DEFAULT_CONCURRENCY})",
    )
    parser.add_argument(
        "--parallel-sources",
        type=int,
        default=DEFAULT_PARALLEL_SOURCES,
        help="how many boards to download in parallel (default: 3)",
    )
    parser.add_argument(
        "--turbo",
        action="store_true",
        help=f"shortcut for --concurrency {TURBO_CONCURRENCY} (fast lines)",
    )
    parser.add_argument(
        "--no-adaptive",
        action="store_true",
        help="keep the pool size fixed instead of tuning it to the measured speed",
    )
    parser.add_argument("--order", choices=["", "top"], default="", help="'top' = best of the week")
    parser.add_argument("--force", action="store_true", help="re-download files already recorded")
    parser.add_argument("--sidecar", action="store_true", help="write post metadata as JSON next to the file")
    parser.add_argument("--checksum", action="store_true", help="verify content sha256 (CPU heavy)")
    parser.add_argument("--min-score", type=int, default=None, help="skip posts scored lower")
    parser.add_argument("--max-size-mb", type=int, default=None, help="skip files larger than this")
    parser.add_argument(
        "--no-ai-filter",
        action="store_true",
        dest="no_ai_filter",
        help="keep machine-generated art instead of skipping it",
    )
    parser.add_argument(
        "--no-tag-resolve",
        action="store_true",
        dest="no_tag_resolve",
        help="send tags exactly as typed instead of mapping them per board",
    )
    parser.add_argument("--timeout", type=float, default=600.0, help="per-file download timeout, seconds")

    aspect = parser.add_mutually_exclusive_group()
    aspect.add_argument(
        "--wallpapers",
        action="store_true",
        help="wide images only (aspect 1.5-1.8, i.e. 16:9 and 16:10)",
    )
    aspect.add_argument(
        "--avatars",
        "--icons",
        "--pfp",
        action="store_true",
        help="square or mildly portrait images only (1:1, 3:4, 2:3)",
    )
    parser.add_argument(
        "--aspect-ratio",
        default=None,
        metavar="MIN:MAX",
        help="custom width/height window, e.g. 1.5:1.8, 0.6:1.05 or 16:9",
    )
    parser.add_argument(
        "--aspect-unknown",
        choices=["keep", "skip"],
        default="keep",
        help="posts whose board omits width/height: keep them (default) or skip",
    )
    parser.add_argument(
        "--blacklist",
        default=None,
        help="extra tags to exclude, comma separated (on top of ~/.config/bdl/blacklist.json)",
    )

    category = parser.add_mutually_exclusive_group()
    category.add_argument("--safe", action="store_true", help="safe ratings only (safe, s, general)")
    category.add_argument(
        "--suggestive",
        action="store_true",
        help="suggestive ratings only (questionable, q, sensitive)",
    )
    category.add_argument(
        "--nsfw",
        action="store_true",
        help="explicit ratings only (explicit, e)",
    )
    category.add_argument(
        "--rating-include",
        default=None,
        metavar="RATINGS",
        help="allowed ratings, comma separated (safe,suggestive,questionable,explicit)",
    )
    parser.add_argument("--no-progress", action="store_true", help="disable the progress display")
    parser.add_argument(
        "--no-preview",
        action="store_true",
        help="do not draw image previews (they appear automatically inside Kitty)",
    )
    parser.add_argument(
        "--proxy-media",
        action="store_true",
        help="route media downloads through PROXY_URL too (default: direct media, proxy only for API)",
    )
    parser.add_argument(
        "--no-proxy-media",
        action="store_true",
        help="download media directly, bypassing the proxy (now the default)",
    )
    parser.add_argument("--no-notify", action="store_true", help="do not send desktop notifications")
    parser.add_argument(
        "--sync-wallctl",
        action="store_true",
        help="run 'wallctl sync' after finishing the batch",
    )


def _prog_name() -> str:
    raw = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else ""
    return raw if raw in {"bdl", "booru-dl"} else "bdl"


def _install_uvloop() -> None:
    try:
        import uvloop
    except ImportError:
        LOG.debug("uvloop is not installed; keeping the default event loop")
        return
    uvloop.install()
    LOG.debug("event loop: uvloop")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_prog_name(),
        description="Async batch downloader and sync tool for booru boards.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"{parser.prog} {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sp = sub.add_parser(
        "search", parents=[_common_parser()], help="search without downloading", conflict_handler="resolve"
    )
    sp.add_argument("-s", "--source", required=True, help=f"comma separated sources, or '{ALL}'")
    sp.add_argument("-t", "--tags", required=True, help="space separated tags, quote them")
    sp.add_argument("--limit", type=int, default=50, help="posts to show per source")
    sp.add_argument("--per-page", type=int, default=50)
    sp.add_argument("--order", choices=["", "top"], default="")
    sp.add_argument(
        "--no-tag-resolve",
        action="store_true",
        dest="no_tag_resolve",
        help="send tags exactly as typed instead of mapping them per board",
    )
    sp.add_argument("--json", action="store_true", help="machine readable output")
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("dl", parents=[_common_parser()], help="download a batch", conflict_handler="resolve")
    sp.add_argument("-s", "--source", required=True, help=f"comma separated sources, or '{ALL}'")
    sp.add_argument("-t", "--tags", required=True, help="space separated tags, quote them")
    _add_batch_args(sp)
    sp.set_defaults(func=cmd_dl)

    sp = sub.add_parser(
        "sync",
        parents=[_common_parser()],
        help="periodically repeat a batch",
        conflict_handler="resolve",
    )
    sp.add_argument("-s", "--source", required=True, help=f"comma separated sources, or '{ALL}'")
    sp.add_argument("-t", "--tags", required=True, help="space separated tags, quote them")
    _add_batch_args(sp)
    sp.add_argument("--interval", type=int, default=3600, help="seconds between passes")
    sp.add_argument("--once", action="store_true", help="run a single pass and exit")
    sp.set_defaults(func=cmd_sync)

    sp = sub.add_parser("status", parents=[_common_parser()], help="download statistics", conflict_handler="resolve")
    sp.add_argument("--json", action="store_true", help="machine readable output")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser(
        "blacklist",
        parents=[_common_parser()],
        help="manage excluded tags",
        conflict_handler="resolve",
    )
    sp.add_argument(
        "action",
        choices=["list", "add", "remove", "clear"],
        help="list, add <tags...>, remove <tags...>, or clear the saved tags",
    )
    sp.add_argument(
        "tags",
        nargs="*",
        default=[],
        metavar="tag",
        help="one or more tags (add/remove); `clear` takes none",
    )
    sp.set_defaults(func=cmd_blacklist)

    sp = sub.add_parser(
        "alias",
        parents=[_common_parser()],
        help="manage custom tag aliases (~/.config/bdl/tag_aliases.json)",
        conflict_handler="resolve",
    )
    sp.add_argument(
        "action",
        choices=["list", "add", "remove"],
        help="list, add <from_tag> <to_tag>, or remove <from_tag>",
    )
    sp.add_argument("from_tag", nargs="?", default=None, help="source tag to map")
    sp.add_argument("to_tag", nargs="?", default=None, help="replacement tag (for add)")
    sp.add_argument(
        "-s",
        "--source",
        default="*",
        help="board key (e.g. yandere, konachan) or '*' for global",
    )
    sp.set_defaults(func=cmd_alias)

    sp = sub.add_parser(
        "prune-stale",
        parents=[_common_parser()],
        help="forget database rows whose files are gone",
        conflict_handler="resolve",
    )
    sp.add_argument("--dry-run", action="store_true", help="report only, do not modify")
    sp.add_argument("--all", action="store_true", help="check every recorded path, not just --out")
    sp.add_argument("--out", type=Path, default=None, help="limit the check to this output root")
    sp.add_argument("--json", action="store_true", help="machine readable output")
    sp.set_defaults(func=cmd_prune_stale)

    sp = sub.add_parser("config", parents=[_common_parser()], help="CLI settings", conflict_handler="resolve")
    sp.add_argument("action", choices=["get", "set", "show"], help="get <key> / set <key> <value> / show")
    sp.add_argument("key", nargs="?", default=None, help="setting name (e.g. out)")
    sp.add_argument("value", nargs="?", default=None, help="value for set")
    sp.set_defaults(func=cmd_config)

    sp = sub.add_parser(
        "tags",
        parents=[_common_parser()],
        help="tag suggestions (empty prefix lists popular tags; --source queries that site only)",
        conflict_handler="resolve",
    )
    sp.add_argument("prefix", nargs="?", default=None, help="tag fragment (empty lists popular tags)")
    sp.add_argument("-n", "--num", type=int, default=25, help="how many suggestions")
    sp.add_argument("--pick", action="store_true", help="pick through fzf")
    sp.add_argument("--source", default=None, help="search strictly native tags of one source (e.g. konachan)")
    sp.add_argument("--all", action="store_true", help="dump the whole local tag database")
    sp.add_argument("--update", action="store_true", help="force refresh of the tag database")
    sp.set_defaults(func=cmd_tags)

    sp = sub.add_parser(
        "migrate-layout",
        parents=[_common_parser()],
        help="move an old <source>/<rating> library into the wallpapers/avatars layout",
        conflict_handler="resolve",
    )
    sp.add_argument("--dry-run", action="store_true", help="report only, move nothing")
    sp.add_argument("--out", default=None, help="library root (default: the configured output folder)")
    sp.add_argument("--json", action="store_true", help="machine readable output")
    sp.add_argument("--keep-empty", action="store_true", help="leave the emptied source folders in place")
    sp.set_defaults(func=cmd_migrate_layout)

    sp = sub.add_parser(
        "dedupe",
        parents=[_common_parser()],
        help="find and optionally remove duplicate files (sha256 + pHash) in the library",
        conflict_handler="resolve",
    )
    sp.add_argument("--out", default=None, help="library root (default: the configured output folder)")
    sp.add_argument("--delete", action="store_true", help="delete duplicates (default: dry-run report only)")
    sp.add_argument("--exact-only", action="store_true", help="only check exact sha256 duplicates (skip pHash)")
    sp.add_argument("--threshold", type=int, default=8, help="max Hamming distance for pHash (default: 8)")
    sp.add_argument("--json", action="store_true", help="machine readable output")
    sp.set_defaults(func=cmd_dedupe)

    sp = sub.add_parser(
        "tui", parents=[_common_parser()], help="interactive wizard (questionary)", conflict_handler="resolve"
    )
    _add_batch_args(sp)
    sp.set_defaults(func=cmd_tui)

    return parser


def fmt_bytes(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def _label(key: str) -> str:
    provider = PROVIDERS.get(key)
    return provider.title if provider else key


def _print_failed_providers(failed: list[str]) -> None:
    if not failed:
        return
    print("\nSources with errors (the rest of the batch is unaffected):")
    for item in failed:
        print(f"  x {item}")


def _print_summary(all_stats: dict[str, BatchStats]) -> None:
    restore_blocking()
    if not all_stats:
        print("Nothing downloaded: every source failed.")
        return
    print("\n=== Batch summary ===")
    for key, stats in all_stats.items():
        print(
            f"  {_label(key)}: found={stats.found}, downloaded={stats.downloaded}, "
            f"skipped={stats.skipped}, filtered={stats.filtered}, failed={stats.failed}"
        )
        if stats.duplicates:
            print(f"      {stats.duplicates} of the skipped posts were reposts of art already in the library")
        if stats.blocked:
            print(
                f"      {stats.blocked} media requests were refused (HTTP 401/403) —"
                " Cloudflare is challenging this IP; try --proxy-media or PROXY_URL in .env"
            )
        if stats.unknown_aspect:
            print(f"      kept {stats.unknown_aspect} without board dimensions")
        if stats.reported == 0:
            print("      no results — the tag may not exist on this board")
        for post, error in stats.failures[:3]:
            print(f"      x {post.uid}: {error}")
        if len(stats.failures) > 3:
            print(f"      ... and {len(stats.failures) - 3} more errors")

    downloaded = sum(stats.downloaded for stats in all_stats.values())
    skipped = sum(stats.skipped for stats in all_stats.values())
    if downloaded == 0 and skipped > 0:
        print("Nothing new: everything is already downloaded. Try other tags or --force.")


def _notify_body(all_stats: dict[str, BatchStats]) -> str:
    lines = []
    total_new = total_skip = total_fail = 0
    for key, stats in all_stats.items():
        provider = PROVIDERS.get(key)
        lines.append(
            f"{provider.short if provider else key}: +{stats.downloaded}, "
            f"skipped {stats.skipped}, failed {stats.failed}"
        )
        total_new += stats.downloaded
        total_skip += stats.skipped
        total_fail += stats.failed
    return "\n".join([f"downloaded {total_new}, skipped {total_skip}, failed {total_fail}", *lines])


def resolve_aspect_range(args: argparse.Namespace) -> tuple[float, float] | None:
    preset = getattr(args, "aspect_range", None)
    if preset is not None:
        return preset
    if getattr(args, "aspect_ratio", None):
        return parse_aspect_range(args.aspect_ratio)
    if getattr(args, "wallpapers", False):
        return WALLPAPER_ASPECT
    if getattr(args, "avatars", False):
        return AVATAR_ASPECT
    return None


def resolve_rating_set(args: argparse.Namespace) -> set[str] | None:
    if getattr(args, "safe", False):
        return set(SAFE_RATINGS)
    if getattr(args, "suggestive", False):
        return set(SUGGESTIVE_RATINGS)
    if getattr(args, "nsfw", False):
        return set(NSFW_RATINGS)
    raw = getattr(args, "rating_include", None)
    if raw:
        ratings = {chunk.strip().lower() for chunk in raw.split(",") if chunk.strip()}
        if not ratings:
            raise ValueError("--rating-include names no ratings")
        return ratings
    return None


def resolve_concurrency(args: argparse.Namespace) -> int:
    turbo = bool(getattr(args, "turbo", False))
    explicit = getattr(args, "concurrency", None)
    if turbo and explicit is not None and explicit != TURBO_CONCURRENCY:
        print(
            f"warning: --turbo overrides --concurrency {explicit} (using {TURBO_CONCURRENCY})",
            file=sys.stderr,
        )
    if turbo:
        return TURBO_CONCURRENCY
    if explicit is not None:
        return clamp_concurrency(explicit)
    return default_concurrency()


def check_batch_args(args: argparse.Namespace) -> str | None:
    try:
        resolve_aspect_range(args)
    except ValueError as exc:
        return f"--aspect-ratio: {exc}"
    try:
        resolve_rating_set(args)
    except ValueError as exc:
        return str(exc)
    source = getattr(args, "source", None)
    if source is not None and getattr(args, "command", None) != "alias":
        try:
            resolve_sources(source)
        except ProviderError as exc:
            return str(exc)
    return None


async def _fixed_tags(tags: str) -> str:
    """Nudge likely typos towards real tags (only when tag resolution is skipped)."""
    from .tags.suggest import correct_typos

    fixed, changes = await asyncio.to_thread(correct_typos, tags)
    for typed, replacement in changes:
        LOG.info("tag %r is not in the dictionary; searching %r instead", typed, replacement)
    return fixed


async def _resolve_per_provider(
    providers: list[Provider],
    tags_by_provider: dict[str, str],
    shim: ClientSettingsShim,
    *,
    db_path: Path | None = None,
) -> dict[str, Resolution]:
    from .tags.resolver import TagCache, TagResolver

    resolver = TagResolver(shim, cache=TagCache(db_path or default_db_path()))
    try:
        tasks = [
            resolver.resolve(provider.key, tags_by_provider.get(provider.key, ""))
            for provider in providers
            if tags_by_provider.get(provider.key, "").strip()
        ]
        active_keys = [
            provider.key
            for provider in providers
            if tags_by_provider.get(provider.key, "").strip()
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await resolver.close()

    out: dict[str, Resolution] = {}
    for key, result in zip(active_keys, results, strict=True):
        if isinstance(result, BaseException):
            LOG.warning("tag resolution failed for %s: %s", key, result)
            out[key] = Resolution(tags=tags_by_provider.get(key, ""))
        else:
            out[key] = result
    return out


def _with_server_rating(
    provider: Provider,
    tags: str,
    rating_set: set[str] | None,
    creds: dict[str, str],
    order: str = "",
) -> str:
    """Append a server-side ``rating:`` tag when the board supports it and has tag budget."""
    if not rating_set or provider.kind == "zerochan":
        return tags
    tokens = tags.split()
    if any(tok.lower().lstrip("-").startswith("rating:") for tok in tokens):
        return tags

    if rating_set == set(SAFE_RATINGS):
        bucket = "safe"
    elif rating_set == set(SUGGESTIVE_RATINGS):
        bucket = "suggestive"
    elif rating_set == set(NSFW_RATINGS):
        bucket = "nsfw"
    else:
        return tags

    if provider.key == "gelbooru":
        tag = {"safe": "rating:general", "suggestive": "rating:questionable", "nsfw": "rating:explicit"}[bucket]
    elif provider.kind == "danbooru":
        tag = {"safe": "rating:g", "suggestive": "rating:q", "nsfw": "rating:e"}[bucket]
    elif provider.key in ("e621", "e926") or provider.kind == "moebooru":
        tag = {"safe": "rating:s", "suggestive": "rating:q", "nsfw": "rating:e"}[bucket]
    else:
        tag = {"safe": "rating:safe", "suggestive": "rating:questionable", "nsfw": "rating:explicit"}[bucket]

    max_tags = provider.effective_max_tags(creds)
    reserved = 1 if (order == "top" and (provider.key == "gelbooru" or provider.kind in ("danbooru", "moebooru"))) else 0
    if max_tags > 0 and len(tokens) + reserved + 1 > max_tags:
        return tags
    return f"{tags} {tag}".strip()


async def _execute_batch(args: argparse.Namespace, db: Database) -> tuple[dict[str, BatchStats], bool, list[str]]:
    creds = load_credentials(args.env_file)
    proxy = load_proxy(args.env_file)
    providers = resolve_sources(args.source)
    args.concurrency = resolve_concurrency(args)

    # Per-site tags from TUI win over the single shared `args.tags`.
    source_tags_map: dict[str, str] = dict(getattr(args, "source_tags", None) or {})
    tags_by_provider: dict[str, str] = {
        provider.key: source_tags_map.get(provider.key, args.tags) for provider in providers
    }
    if getattr(args, "no_tag_resolve", False):
        for key, raw_tags in list(tags_by_provider.items()):
            if raw_tags:
                tags_by_provider[key] = await _fixed_tags(raw_tags)

    aspect_range = resolve_aspect_range(args)
    # Sakugabooru — видео-борда; при выборе "all" для обоев/аватаров пропускаем её с явным логом
    if aspect_range is not None and ALL in [chunk.strip() for chunk in args.source.split(",")]:
        if any(p.key == "sakugabooru" for p in providers):
            LOG.info("sakugabooru skipped for wallpaper/avatar aspect filter (video-only board)")
        providers = [p for p in providers if p.key != "sakugabooru"]
    rating_set = resolve_rating_set(args)
    blacklist = load_blacklist()
    if args.blacklist:
        from .blacklist import expand_tag

        for chunk in args.blacklist.split(","):
            if chunk.strip():
                blacklist |= expand_tag(chunk)
    out_root = args.out or default_out_dir()
    shim = ClientSettingsShim(credentials=creds, proxy=proxy)

    pruned = await db.prune_stale(under=out_root)
    if pruned.get("total"):
        LOG.info("pruned %d rows for deleted files", pruned["total"])

    all_stats: dict[str, BatchStats] = {}
    all_sources_failed = False
    failed_providers: list[str] = []

    resolutions: dict[str, Resolution] = {}
    if not getattr(args, "no_tag_resolve", False) and any(v.strip() for v in tags_by_provider.values()):
        try:
            resolutions = await _resolve_per_provider(
                providers, tags_by_provider, shim, db_path=args.db or default_db_path()
            )
        except Exception as exc:
            LOG.warning("tag resolution unavailable: %s", exc)
            resolutions = {}

    for provider in providers:
        provider_tags = resolutions.get(provider.key)
        if provider_tags and provider_tags.summary_lines():
            LOG.info("tag mapping for %s:", provider.key)
            for line in provider_tags.summary_lines():
                LOG.info("%s", line)

    # Direct media downloads by default (PROXY_URL used only for API unless --proxy-media is set).
    use_proxy_media = bool(getattr(args, "proxy_media", False)) and not bool(getattr(args, "no_proxy_media", False))
    media_proxy = proxy if use_proxy_media else ""

    parallel_sources = max(1, min(int(getattr(args, "parallel_sources", DEFAULT_PARALLEL_SOURCES) or 1), 6))

    async with (
        CliProviderClient(shim, max_concurrency=max(4, parallel_sources * 2)) as client,
        Downloader(
            db,
            out_root=out_root,
            concurrency=args.concurrency,
            media_timeout=args.timeout,
            proxy=media_proxy,
            force=args.force,
            sidecar=args.sidecar,
            checksum=args.checksum,
            max_size_mb=args.max_size_mb,
            min_score=args.min_score,
            rating_include=rating_set,
            blacklist=blacklist,
            ai_filter=not args.no_ai_filter,
            aspect_range=aspect_range,
            aspect_unknown=args.aspect_unknown,
            progress=not args.no_progress,
            preview=not args.no_preview,
            adaptive=not args.no_adaptive,
            zerochan_username=shim.credentials_for("zerochan").get("login", ""),
        ) as downloader,
    ):
        if len(providers) == 1 or parallel_sources == 1:
            for provider in providers:
                provider_tags = resolutions.get(provider.key)
                raw_tags = tags_by_provider.get(provider.key, "")
                if raw_tags.strip() and provider_tags is not None and not provider_tags.tags.strip():
                    LOG.info("%s: skipped — tag not on this board (%s)", provider.key, raw_tags.strip())
                    all_stats[provider.key] = BatchStats()
                    continue
                tags = provider_tags.tags if provider_tags is not None else raw_tags
                tags = _with_server_rating(provider, tags, rating_set, shim.credentials_for(provider.key), args.order)
                run_id = await db.start_run(provider.key, tags)
                finished = False
                try:
                    stats = await downloader.run_batch(
                        client,
                        provider,
                        tags,
                        limit=args.limit,
                        per_page=args.per_page,
                        order=args.order,
                    )
                except ProviderError as exc:
                    all_sources_failed = True
                    msg = str(exc)
                    failed_providers.append(f"{provider.key} ({msg})")
                    if msg.startswith(provider.title):
                        LOG.warning("%s", msg)
                    else:
                        LOG.warning("%s: %s", provider.title, msg)
                    await db.finish_run(run_id, found=0, filtered=0, downloaded=0, skipped=0, failed=0)
                    finished = True
                    continue
                finally:
                    if not finished:
                        with contextlib.suppress(BaseException):
                            await asyncio.shield(
                                db.finish_run(run_id, found=0, filtered=0, downloaded=0, skipped=0, failed=0)
                            )
                await db.finish_run(
                    run_id,
                    found=stats.found,
                    filtered=stats.filtered,
                    downloaded=stats.downloaded,
                    skipped=stats.skipped,
                    failed=stats.failed,
                )
                finished = True
                all_stats[provider.key] = stats
        else:
            # Multi-source parallel mode: 2-3 boards stream concurrently through the shared pool.
            shared_bar = (
                TransferProgress() if (not args.no_progress) and sys.stdout.isatty() else None
            )
            if shared_bar is not None:
                downloader._bar = shared_bar
                shared_bar.start(f"{len(providers)} boards", 0)

            board_sem = asyncio.Semaphore(parallel_sources)

            async def _shared_monitor() -> None:
                seen_failures = 0
                while True:
                    await asyncio.sleep(ADAPTIVE_INTERVAL)
                    now = time.monotonic()
                    window = now - downloader._window_start
                    speed = downloader._window_bytes / window if window > 0 else 0.0
                    downloader._window_bytes = 0
                    downloader._window_start = now
                    if shared_bar is not None:
                        shared_bar.adaptive_note(downloader._pool.limit, speed)
                    current_failures = downloader._failure_count
                    await downloader._adapt_pool(speed, current_failures, seen_failures)
                    seen_failures = current_failures

            async def _run_one(provider: Provider) -> None:
                nonlocal all_sources_failed
                provider_tags = resolutions.get(provider.key)
                raw_tags = tags_by_provider.get(provider.key, "")
                if raw_tags.strip() and provider_tags is not None and not provider_tags.tags.strip():
                    LOG.info("%s: skipped — tag not on this board (%s)", provider.key, raw_tags.strip())
                    all_stats[provider.key] = BatchStats()
                    return
                tags = provider_tags.tags if provider_tags is not None else raw_tags
                tags = _with_server_rating(provider, tags, rating_set, shim.credentials_for(provider.key), args.order)
                async with board_sem:
                    run_id = await db.start_run(provider.key, tags)
                    finished = False
                    try:
                        stats = await downloader.run_batch(
                            client,
                            provider,
                            tags,
                            limit=args.limit,
                            per_page=args.per_page,
                            order=args.order,
                            shared_bar=shared_bar,
                        )
                    except ProviderError as exc:
                        all_sources_failed = True
                        msg = str(exc)
                        failed_providers.append(f"{provider.key} ({msg})")
                        if msg.startswith(provider.title):
                            LOG.warning("%s", msg)
                        else:
                            LOG.warning("%s: %s", provider.title, msg)
                        await db.finish_run(run_id, found=0, filtered=0, downloaded=0, skipped=0, failed=0)
                        finished = True
                        return
                    finally:
                        if not finished:
                            with contextlib.suppress(BaseException):
                                await asyncio.shield(
                                    db.finish_run(run_id, found=0, filtered=0, downloaded=0, skipped=0, failed=0)
                                )
                    await db.finish_run(
                        run_id,
                        found=stats.found,
                        filtered=stats.filtered,
                        downloaded=stats.downloaded,
                        skipped=stats.skipped,
                        failed=stats.failed,
                    )
                    finished = True
                    all_stats[provider.key] = stats

            monitor_task = asyncio.create_task(_shared_monitor()) if not args.no_adaptive else None
            try:
                await asyncio.gather(*(_run_one(provider) for provider in providers))
            finally:
                if monitor_task is not None:
                    monitor_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await monitor_task
                if shared_bar is not None:
                    shared_bar.stop()
                    downloader._bar = None

        downloader.show_previews()
    return all_stats, all_sources_failed, failed_providers


async def cmd_search(args: argparse.Namespace) -> int:
    shim = ClientSettingsShim(credentials=load_credentials(args.env_file), proxy=load_proxy(args.env_file))
    providers = resolve_sources(args.source)
    tags_by_provider = {provider.key: args.tags for provider in providers}
    resolutions: dict[str, Resolution] = {}
    if not getattr(args, "no_tag_resolve", False) and args.tags:
        try:
            resolutions = await _resolve_per_provider(
                providers, tags_by_provider, shim, db_path=args.db or default_db_path()
            )
        except Exception as exc:
            LOG.warning("tag resolution unavailable: %s", exc)
    else:
        args.tags = await _fixed_tags(args.tags)

    found: list[tuple[str, Post]] = []
    failed_sources: list[str] = []
    async with CliProviderClient(shim, max_concurrency=4) as client:
        for provider in providers:
            resolved = resolutions.get(provider.key)
            if args.tags.strip() and resolved is not None and not resolved.tags.strip():
                LOG.info("%s: skipped — tag not on this board (%s)", provider.key, args.tags.strip())
                continue
            query_tags = resolved.tags if resolved is not None else args.tags
            try:
                posts = await Downloader.collect_posts(
                    client, provider.key, query_tags, args.limit, args.per_page, args.order
                )
            except ProviderError as exc:
                failed_sources.append(f"{provider.key} ({exc})")
                LOG.warning("%s", exc)
                continue
            found.extend((provider.key, post) for post in posts)

    if args.json:
        payload = [
            {
                "source": src,
                "id": post.id,
                "uid": post.uid,
                "url": post.file_url,
                "tags": list(post.tags),
                "rating": post.rating,
                "width": post.width,
                "height": post.height,
                "score": post.score,
            }
            for src, post in found
        ]
        print(jsonlib.dumps(payload, ensure_ascii=False, indent=2))
    elif not found:
        print("No results (the tag may not exist on these boards).")
    else:
        for _, post in found:
            dims = f"{post.width}x{post.height}" if post.width and post.height else "-"
            score = post.score if post.score is not None else "-"
            print(f"{post.uid:<26} {dims:>10} r={post.rating or '-':<4} s={score}  {' '.join(post.tags[:6])}")
            print(f"    {post.file_url}")
    if failed_sources and not args.json:
        _print_failed_providers(failed_sources)
    return 1 if failed_sources and not found and len(failed_sources) == len(providers) else 0


def _maybe_sync_wallctl(args: argparse.Namespace) -> None:
    if not getattr(args, "sync_wallctl", False):
        return
    wallctl_bin = shutil.which("wallctl")
    if wallctl_bin is None:
        LOG.warning("wallctl binary not found in PATH; skipping --sync-wallctl")
        return
    LOG.info("Running wallctl sync...")
    try:
        result = subprocess.run([wallctl_bin, "sync"], check=False)
        if result.returncode != 0:
            LOG.warning("wallctl sync exited with code %d", result.returncode)
    except OSError as exc:
        LOG.warning("Failed to run wallctl sync: %s", exc)


async def cmd_dl(args: argparse.Namespace) -> int:
    db = Database(args.db or default_db_path())
    await db.open()
    try:
        all_stats, all_sources_failed, failed_providers = await _execute_batch(args, db)
    finally:
        await db.close()

    _print_summary(all_stats)
    _print_failed_providers(failed_providers)
    _maybe_sync_wallctl(args)
    if all_stats and not args.no_notify:
        await notify("bdl: batch finished", _notify_body(all_stats))
    return 1 if all_sources_failed and not all_stats else 0


async def cmd_sync(args: argparse.Namespace) -> int:
    while True:
        db = Database(args.db or default_db_path())
        await db.open()
        try:
            all_stats, all_sources_failed, failed_providers = await _execute_batch(args, db)
        finally:
            await db.close()

        _print_summary(all_stats)
        _print_failed_providers(failed_providers)
        _maybe_sync_wallctl(args)
        if all_stats and not args.no_notify:
            await notify("bdl: sync", _notify_body(all_stats))
        if args.once:
            return 1 if all_sources_failed and not all_stats else 0

        LOG.info("next pass in %d s (Ctrl+C to stop)", args.interval)
        try:
            await asyncio.sleep(args.interval)
        except asyncio.CancelledError:
            return 0


async def cmd_tui(args: argparse.Namespace) -> int:
    """Ask the wizard for a batch, then run it through the normal path."""
    from .i18n import t
    from .tui import run_wizard

    try:
        answers = await run_wizard(offer_presets=True)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not answers:
        print(t("tui.cancelled"))
        return 130

    args.source = ",".join(answers["sources"])
    args.tags = answers["tags"]
    args.source_tags = answers.get("source_tags") or {}
    args.limit = answers["limit"]
    args.out = answers.get("out") or args.out
    if answers.get("concurrency") and args.concurrency is None and not args.turbo:
        args.concurrency = answers["concurrency"]
    args.order = answers.get("order") or args.order
    options = answers.get("options") or {}
    args.sidecar = bool(options.get("sidecar"))
    args.checksum = bool(options.get("checksum"))
    args.force = bool(options.get("force"))
    args.no_notify = not options.get("notify", True)
    args.aspect_range = answers.get("aspect")
    args.aspect_ratio = None
    args.wallpapers = args.avatars = False
    extra_blacklist = (answers.get("blacklist") or set()) - load_blacklist()
    args.blacklist = ",".join(sorted(extra_blacklist)) if extra_blacklist else None
    rating = answers.get("rating")
    args.safe = rating == "safe"
    args.suggestive = rating == "suggestive"
    args.nsfw = rating == "nsfw"
    args.rating_include = None
    return await cmd_dl(args)


async def cmd_status(args: argparse.Namespace) -> int:
    db = Database(args.db or default_db_path())
    await db.open()
    try:
        summary = await db.summary()
    finally:
        await db.close()

    if args.json:
        print(jsonlib.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    print("== Files per source ==")
    if not summary["sources"]:
        print("  (empty — nothing downloaded yet)")
    for row in summary["sources"]:
        print(f"  {row['source']:<14} files={row['files']:<6} {fmt_bytes(row['bytes'])}")

    totals = summary["totals"]
    print(f"TOTAL: files={totals['files']}, {fmt_bytes(totals['bytes'])}")

    print("== Recent runs ==")
    for run in summary["runs"]:
        print(
            f"  #{run['id']} {run['source']:<12} '{run['tags'][:40]}' "
            f"found={run['found']} downloaded={run['downloaded']} "
            f"skipped={run['skipped']} failed={run['failed']}"
        )
    if summary["failures"]:
        print("== Failures per source ==")
        for failure in summary["failures"]:
            print(f"  {failure['source']}: {failure['count']} (last at {failure['last_at']})")
    return 0


async def cmd_blacklist(args: argparse.Namespace) -> int:
    from .blacklist import default_blacklist_path, split_blacklist

    if args.action == "list":
        user_tags, builtin_tags = split_blacklist(load_blacklist())
        print(f"== Saved tags ({len(user_tags)}) ==")
        if user_tags:
            _print_blacklist(user_tags)
        else:
            print(f"  none — add some with `bdl blacklist add <tag>` ({default_blacklist_path()})")
        print()
        print(f"== Built-in tags ({len(builtin_tags)}) ==")
        _print_blacklist(builtin_tags)
        return 0

    if args.action == "clear":
        removed = clear_user_blacklist()
        if removed:
            print(f"cleared {removed} saved tag(s); the built-in ones stay in place")
        else:
            print("the saved blacklist was already empty")
        return 0

    if not args.tags:
        print(f"Usage: bdl blacklist {args.action} <tag> [<tag> ...]", file=sys.stderr)
        return 2

    if args.action == "add":
        changed, added = add_tags(list(args.tags))
        if changed:
            print(f"added {changed} tag(s): {', '.join(added)}")
        else:
            print("nothing new — every tag was already blacklisted")
        return 0

    changed, removed = remove_tags(list(args.tags))
    if changed:
        print(f"removed the family of {', '.join(removed)}")
    else:
        print("nothing removed — those tags were not in the saved blacklist")
    return 0


async def cmd_alias(args: argparse.Namespace) -> int:
    from .tags.aliases import default_aliases_path, load_tag_aliases, remove_tag_alias, set_tag_alias

    scope = (args.source or "*").strip().lower()
    if scope != "*" and scope not in PROVIDERS:
        available = ", ".join(["*", *sorted(PROVIDERS)])
        print(f"Unknown source: {args.source!r} (available: {available})", file=sys.stderr)
        return 2

    if args.action == "list":
        aliases = load_tag_aliases()
        if not aliases:
            print(f"No tag aliases configured ({default_aliases_path()}).")
            return 0
        scopes = (["*"] if "*" in aliases else []) + sorted(s for s in aliases if s != "*")
        for sc in scopes:
            label = "global (*)" if sc == "*" else sc
            print(f"== {label} ==")
            for src, dst in sorted(aliases[sc].items()):
                print(f"  {src} -> {dst}")
        return 0

    if args.action == "add":
        if not args.from_tag or not args.to_tag:
            print("Usage: bdl alias add <from_tag> <to_tag> [--source <board>]", file=sys.stderr)
            return 2
        set_tag_alias(args.from_tag, args.to_tag, source=scope)
        print(f"alias [{scope}]: {args.from_tag.strip().lower()} -> {args.to_tag.strip()}")
        return 0

    if not args.from_tag:
        print("Usage: bdl alias remove <from_tag> [--source <board>]", file=sys.stderr)
        return 2
    if remove_tag_alias(args.from_tag, source=scope):
        print(f"removed alias [{scope}]: {args.from_tag.strip().lower()}")
    else:
        print(f"alias not found [{scope}]: {args.from_tag.strip().lower()}")
    return 0


def _print_blacklist(tags: set[str]) -> None:
    from .tags.families import TAG_FAMILIES, family_preview

    members: dict[str, str] = {}
    for family, extra in TAG_FAMILIES.items():
        for tag in extra:
            members.setdefault(tag, family)
    for family in TAG_FAMILIES:
        members.setdefault(family, family)

    known = sorted(tags, key=lambda tag: (members.get(tag, tag), tag))
    width = max((len(tag) for tag in known), default=0)
    for tag in known:
        family = members.get(tag)
        if tag in TAG_FAMILIES:
            print(f"  {tag:<{width}}  {family_preview(tag)}")
        elif family:
            print(f"  {tag:<{width}}  {family}")
        else:
            print(f"  {tag}")


async def cmd_prune_stale(args: argparse.Namespace) -> int:
    db = Database(args.db or default_db_path())
    await db.open()
    try:
        scope = None if args.all else (args.out or default_out_dir())
        result = await db.prune_stale(dry_run=args.dry_run, under=scope)
    finally:
        await db.close()

    if args.json:
        print(jsonlib.dumps(result, ensure_ascii=False, indent=2))
        return 0
    total = result.pop("total", 0)
    print(f"Prune: {'found' if args.dry_run else 'forgot'} {total} rows for deleted files")
    for source, count in sorted(result.items()):
        print(f"  {source}: {count}")
    return 0


async def cmd_dedupe(args: argparse.Namespace) -> int:
    from . import dedupe

    out_root = Path(args.out).expanduser() if args.out else default_out_dir()
    if not out_root.is_dir():
        message = f"nothing to dedupe: {out_root} is not a directory"
        print(jsonlib.dumps({"error": message}) if args.json else message, file=sys.stderr)
        return 2

    if args.json:
        report = dedupe.scan_library(
            out_root,
            use_phash=not args.exact_only,
            threshold=max(0, args.threshold),
        )
    else:
        from rich.progress import BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            transient=True,
        ) as progress:
            task = progress.add_task("Сканирование…", total=None)

            def _on_progress(stage: str, done: int, total: int) -> None:
                progress.update(task, description=stage, completed=done, total=max(total, 1))

            report = dedupe.scan_library(
                out_root,
                use_phash=not args.exact_only,
                threshold=max(0, args.threshold),
                on_progress=_on_progress,
            )
    dedupe.apply_dedupe(report, delete=args.delete)

    pruned = 0
    if args.delete and report.deleted:
        db = Database(args.db or default_db_path())
        await db.open()
        try:
            res = await db.prune_stale(dry_run=False, under=out_root)
            pruned = res.get("total", 0)
        finally:
            await db.close()

    summary = {
        "root": str(out_root),
        "dry_run": not args.delete,
        "scanned": report.scanned,
        "groups": len(report.groups),
        "duplicates": report.duplicate_count,
        "reclaimable_bytes": report.reclaimable_bytes,
        "deleted": len(report.deleted),
        "failed": len(report.failed),
        "db_rows_pruned": pruned,
    }
    if args.json:
        print(jsonlib.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if not report.failed else 1

    mode = "deleted" if args.delete else "found (dry-run)"
    print(
        f"Dedupe: scanned {report.scanned} files, {mode} {report.duplicate_count} duplicates "
        f"in {len(report.groups)} groups ({fmt_bytes(report.reclaimable_bytes)})"
    )
    for group in report.groups[:10]:
        print(f"  keep: {group.keeper.name} ({fmt_bytes(group.keeper_size)})")
        for dup in group.duplicates:
            tag = "exact" if dup.kind == "exact" else f"pHash d={dup.distance}"
            print(f"    - {dup.path.name} ({fmt_bytes(dup.size)}, {tag})")
    if len(report.groups) > 10:
        print(f"  ... and {len(report.groups) - 10} more groups")
    if pruned:
        print(f"  database rows pruned: {pruned}")
    return 0 if not report.failed else 1


async def cmd_migrate_layout(args: argparse.Namespace) -> int:
    from . import migrate

    out_root = Path(args.out).expanduser() if args.out else default_out_dir()
    if not out_root.is_dir():
        message = f"nothing to migrate: {out_root} is not a directory"
        print(jsonlib.dumps({"error": message}) if args.json else message, file=sys.stderr)
        return 2

    db = Database(args.db or default_db_path())
    await db.open()
    try:
        rows = await db.recorded_paths()
        plan = migrate.build_plan(out_root)
        result = migrate.apply_plan(plan, dry_run=args.dry_run)

        path_by_resolved = {str(move.source_path.resolve()): str(move.target_path) for move in result.moved}
        path_by_name = {move.source_path.name: str(move.target_path) for move in result.moved}
        updates: list[tuple[str, str]] = []
        for uid, file_path in rows:
            if not file_path:
                continue
            p = Path(file_path)
            target = path_by_resolved.get(str(p.resolve())) or path_by_name.get(p.name)
            if target is not None:
                updates.append((uid, target))
        rewritten = 0 if args.dry_run else await db.update_paths(updates)

        removed = [] if args.keep_empty else migrate.prune_empty_dirs(out_root, dry_run=args.dry_run)
    finally:
        await db.close()

    summary = {
        "root": str(out_root),
        "dry_run": bool(args.dry_run),
        "planned": plan.total,
        "moved": result.moved_count,
        "failed": len(result.failed),
        "conflicts": len(plan.conflicts),
        "skipped": len(plan.skipped),
        "buckets": plan.counts(),
        "db_rows_updated": rewritten,
        "empty_dirs_removed": len(removed),
    }
    if args.json:
        print(jsonlib.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if not result.failed else 1

    verb = "would move" if args.dry_run else "moved"
    print(f"Layout migration{' (dry run)' if args.dry_run else ''}: {verb} {result.moved_count} of {plan.total} files")
    for bucket, count in plan.counts().items():
        print(f"  {bucket}: {count}")
    if rewritten:
        print(f"  database rows updated: {rewritten}")
    if removed:
        print(f"  empty folders removed: {len(removed)}")
    for source, reason in plan.skipped[:5]:
        print(f"  skipped {source.name} ({reason})")
    for move, error in result.failed[:5]:
        print(f"  failed {move.source_path} -> {move.target_path}: {error}", file=sys.stderr)
    if plan.conflicts:
        print(
            f"  {len(plan.conflicts)} file(s) left in place: the destination already exists",
            file=sys.stderr,
        )
    return 0 if not result.failed else 1


async def cmd_config(args: argparse.Namespace) -> int:
    from .config import load_config, set_setting

    if args.action == "show":
        values = load_config()
        if not values:
            print("No settings (file: ~/.config/bdl/config.json)")
        for key, value in sorted(values.items()):
            print(f"{key}={value}")
        return 0
    if args.action == "get":
        if not args.key:
            print("Usage: bdl config get <key>", file=sys.stderr)
            return 2
        stored = get_setting(args.key)
        if args.key == "concurrency":
            print(default_concurrency())
        else:
            print(stored)
        return 0
    if args.action == "set":
        if not args.key or args.value is None:
            print("Usage: bdl config set <key> <value>", file=sys.stderr)
            return 2
        validator = config_validator(args.key)
        if validator is not None:
            error = validator(args.value)
            if error:
                print(error, file=sys.stderr)
                return 2
            if args.key == "concurrency":
                args.value = str(clamp_concurrency(int(args.value)))
        set_setting(args.key, args.value)
        print(f"{args.key}={args.value}")
        return 0
    return 0


async def cmd_tags(args: argparse.Namespace) -> int:
    from .tags.commands import local_hints_async, popular_tags
    from .tags.store import ensure_db, fetch_site_tags, open_tag_session
    from .tags.suggest import suggest_tags

    limit = max(1, min(args.num, 50))

    # Strict per-site mode: query ONLY the requested board's native tag API
    # without mixing in Danbooru CSV suggestions.
    if args.source:
        if args.source not in PROVIDERS:
            available = ", ".join(sorted(PROVIDERS))
            print(f"Unknown source: {args.source!r} (available: {available})", file=sys.stderr)
            return 2
        if not args.prefix:
            print(f"Pass a prefix to search native tags on {args.source}: bdl tags <prefix> --source {args.source}")
            return 2
        creds = load_credentials(args.env_file).get(args.source)
        session, resolver = open_tag_session(proxy=load_proxy(args.env_file), timeout=20.0)
        try:
            site_tags = await fetch_site_tags(
                args.source,
                session,
                args.prefix,
                creds.for_url() if creds else None,
            )
        finally:
            await session.close()
            await resolver.close()
        hints = site_tags[:limit]
    else:
        await ensure_db(force=args.update)

        if args.all:
            from .tags.store import load_db

            data = await load_db()
            hints = data.names if data is not None else await popular_tags(max(args.num, 100))
            for tag in hints:
                print(tag)
            return 0

        if args.prefix:
            hints = await local_hints_async(args.prefix, limit)
            if not hints:
                try:
                    hints = await suggest_tags(args.prefix, limit)
                finally:
                    from .tags.suggest import close_session

                    await close_session()
        else:
            hints = await popular_tags(limit)

    if not hints:
        print("No suggestions.")
        return 0

    if args.pick:
        try:
            proc = subprocess.run(
                ["fzf", "--multi", "--query", args.prefix or ""],
                input="\n".join(hints) + "\n",
                text=True,
                capture_output=True,
            )
        except FileNotFoundError:
            print("fzf not found, showing the list:")
        else:
            for line in proc.stdout.splitlines():
                if line.strip():
                    print(line.strip())
            return 0

    for i, tag in enumerate(hints, start=1):
        print(f"{i:>2}. {tag}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    restore_blocking()
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        if not sys.stdin.isatty():
            parser.print_help()
            return 2
        argv = ["tui"]
    args = parser.parse_args(argv)
    _setup_logging(args.verbose, args.log_file or _default_log_file())
    problem = check_batch_args(args)
    if problem:
        print(f"{_prog_name()}: error: {problem}", file=sys.stderr)
        return 2
    _install_uvloop()
    try:
        return asyncio.run(args.func(args))
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        with contextlib.suppress(OSError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


if __name__ == "__main__":
    sys.exit(main())
