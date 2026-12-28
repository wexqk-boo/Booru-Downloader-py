"""Поиск и удаление дубликатов в уже скачанной библиотеке.

Двухуровневая проверка:
1. Точные дубли по размеру + ``sha256`` (мгновенно для любых файлов).
2. Визуальные дубли картинок по 64-битному ``pHash`` (ресайз, пережатие, кросспосты).

В каждой группе сохраняется файл с наибольшим размером (при равенстве — более ранний по mtime).
"""

from __future__ import annotations

import hashlib
import os
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .perceptual import DUPLICATE_DISTANCE, distance, phash_of_file

ProgressFn = Callable[[str, int, int], None]

_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp"})
_SKIP_DIRS = frozenset({"json", ".git", "__pycache__"})


@dataclass(frozen=True, slots=True)
class DuplicateEntry:
    path: Path
    size: int
    kind: str  # "exact" | "perceptual"
    distance: int = 0


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    keeper: Path
    keeper_size: int
    duplicates: tuple[DuplicateEntry, ...]


@dataclass(slots=True)
class DedupeReport:
    root: Path
    scanned: int = 0
    groups: list[DuplicateGroup] = field(default_factory=list)
    deleted: list[Path] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)

    @property
    def duplicate_count(self) -> int:
        return sum(len(g.duplicates) for g in self.groups)

    @property
    def reclaimable_bytes(self) -> int:
        return sum(d.size for g in self.groups for d in g.duplicates)


def _iter_media_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.name.startswith(".") or path.suffix.lower() in {".tmp", ".part"}:
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in _SKIP_DIRS for part in rel_parts[:-1]):
            continue
        files.append(path)
    return sorted(files)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _keeper_sort_key(path: Path) -> tuple[int, float, str]:
    stat = path.stat()
    # Больший размер лучше; при равенстве — более старый файл оставляем
    return (-stat.st_size, stat.st_mtime, str(path))


def scan_library(
    root: Path,
    *,
    use_phash: bool = True,
    threshold: int = DUPLICATE_DISTANCE,
    on_progress: ProgressFn | None = None,
) -> DedupeReport:
    """Сканирует *root* и возвращает группы точных и визуальных дубликатов."""
    if on_progress:
        on_progress("Поиск файлов…", 0, 1)
    files = _iter_media_files(root)
    report = DedupeReport(root=root, scanned=len(files))
    if len(files) < 2:
        if on_progress:
            on_progress("Готово", 1, 1)
        return report

    by_size: dict[int, list[Path]] = defaultdict(list)
    for path in files:
        try:
            by_size[path.stat().st_size].append(path)
        except OSError:
            continue

    marked_duplicate: set[Path] = set()

    workers = min(8, os.cpu_count() or 4)

    # 1. Точные дубликаты (одинаковый размер + sha256)
    size_candidates = [paths for paths in by_size.values() if len(paths) >= 2]
    all_sha_paths = [p for group in size_candidates for p in group]
    total_sha = len(all_sha_paths)
    sha_map: dict[Path, str] = {}
    if total_sha:
        if on_progress:
            on_progress("Проверка SHA-256…", 0, total_sha)

        def _safe_sha(p: Path) -> tuple[Path, str | None]:
            try:
                return p, _sha256(p)
            except OSError:
                return p, None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for done_sha, (path, digest) in enumerate(pool.map(_safe_sha, all_sha_paths), start=1):
                if digest is not None:
                    sha_map[path] = digest
                if on_progress:
                    on_progress("Проверка SHA-256…", done_sha, total_sha)

    for same_size in size_candidates:
        size = same_size[0].stat().st_size
        by_hash: dict[str, list[Path]] = defaultdict(list)
        for path in same_size:
            digest = sha_map.get(path)
            if digest is not None:
                by_hash[digest].append(path)
        for group_paths in by_hash.values():
            if len(group_paths) < 2:
                continue
            ordered = sorted(group_paths, key=_keeper_sort_key)
            keeper = ordered[0]
            dups = tuple(DuplicateEntry(path=p, size=size, kind="exact", distance=0) for p in ordered[1:])
            report.groups.append(DuplicateGroup(keeper=keeper, keeper_size=size, duplicates=dups))
            marked_duplicate.update(ordered[1:])

    if not use_phash:
        return report

    # 2. Визуальные дубликаты (pHash для оставшихся изображений)
    image_candidates = [p for p in files if p not in marked_duplicate and p.suffix.lower() in _IMAGE_EXTS]
    hashed: list[tuple[Path, int, str]] = []
    if image_candidates:
        if on_progress:
            on_progress("Расчёт pHash…", 0, len(image_candidates))

        def _safe_phash(p: Path) -> tuple[Path, int, str] | None:
            ph = phash_of_file(p)
            if ph is None:
                return None
            try:
                return p, p.stat().st_size, ph
            except OSError:
                return None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for idx, item in enumerate(pool.map(_safe_phash, image_candidates), start=1):
                if item is not None:
                    hashed.append(item)
                if on_progress:
                    on_progress("Расчёт pHash…", idx, len(image_candidates))

    # Сортируем от самых крупных к мелким: крупный файл становится keeper'ом
    hashed.sort(key=lambda item: (-item[1], str(item[0])))
    used: set[Path] = set()
    for idx, (keeper, keeper_size, keeper_hash) in enumerate(hashed):
        if keeper in used:
            continue
        dups_list: list[DuplicateEntry] = []
        for cand, cand_size, cand_hash in hashed[idx + 1 :]:
            if cand in used:
                continue
            gap = distance(keeper_hash, cand_hash)
            if gap is not None and gap <= threshold:
                dups_list.append(DuplicateEntry(path=cand, size=cand_size, kind="perceptual", distance=gap))
                used.add(cand)
        if dups_list:
            used.add(keeper)
            report.groups.append(
                DuplicateGroup(keeper=keeper, keeper_size=keeper_size, duplicates=tuple(dups_list))
            )

    return report


def apply_dedupe(report: DedupeReport, *, delete: bool = False) -> DedupeReport:
    """Удаляет найденные дубликаты (если ``delete=True``) и их json-сайдкары."""
    if not delete:
        return report

    json_dir = report.root / "json"
    for group in report.groups:
        for entry in group.duplicates:
            try:
                entry.path.unlink(missing_ok=True)
                report.deleted.append(entry.path)
                for sidecar in (
                    entry.path.parent / "json" / f"{entry.path.name}.json",
                    entry.path.parent / "json" / f"{entry.path.stem}.json",
                    json_dir / f"{entry.path.stem}.json",
                ):
                    if sidecar.is_file():
                        sidecar.unlink(missing_ok=True)
            except OSError as exc:
                report.failed.append((entry.path, str(exc)))
    return report
