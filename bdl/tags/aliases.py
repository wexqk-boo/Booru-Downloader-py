"""User-defined per-board and global tag aliases stored in ``~/.config/bdl/tag_aliases.json``.

Format::

    {
      "*": {"foot_focus": "feet"},
      "yandere": {"foot_focus": "barefoot"}
    }

Writes are atomic (``mkstemp`` + ``fsync`` + ``os.replace``) so an interrupted
save never corrupts the file.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..config import atomic_write_text, xdg_config_home


def default_aliases_path() -> Path:
    """Default location: ``~/.config/bdl/tag_aliases.json``."""
    return xdg_config_home() / "bdl" / "tag_aliases.json"


def _norm(tag: str) -> str:
    return tag.strip().lower().replace(" ", "_")


def load_tag_aliases(path: Path | str | None = None) -> dict[str, dict[str, str]]:
    """Load user tag aliases; missing or broken file yields an empty mapping."""
    file_path = Path(path).expanduser() if path else default_aliases_path()
    if not file_path.is_file():
        return {}
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    cleaned: dict[str, dict[str, str]] = {}
    for scope, mapping in payload.items():
        if not isinstance(scope, str) or not isinstance(mapping, dict):
            continue
        scope_key = scope.strip().lower() or "*"
        inner: dict[str, str] = {}
        for src, dst in mapping.items():
            if not isinstance(src, str) or not isinstance(dst, str):
                continue
            s_norm = _norm(src)
            d_clean = dst.strip()
            if s_norm and d_clean:
                inner[s_norm] = d_clean
        if inner:
            cleaned[scope_key] = inner
    return cleaned


def save_tag_aliases(aliases: dict[str, dict[str, str]], path: Path | str | None = None) -> Path:
    """Write tag aliases atomically and return the file path."""
    file_path = Path(path).expanduser() if path else default_aliases_path()
    file_path.parent.mkdir(parents=True, exist_ok=True)
    normalized: dict[str, dict[str, str]] = {}
    for scope in sorted(aliases):
        mapping = aliases[scope]
        if not mapping:
            continue
        normalized[scope] = {k: mapping[k] for k in sorted(mapping)}
    payload = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
    return atomic_write_text(file_path, payload, prefix=".tag_aliases-")


def lookup_user_alias(
    provider: str,
    tag: str,
    aliases: dict[str, dict[str, str]] | None = None,
    *,
    path: Path | str | None = None,
) -> str | None:
    """Return user replacement for *tag* on *provider* (board-specific wins over ``*``)."""
    data = aliases if aliases is not None else load_tag_aliases(path)
    key = _norm(tag)
    if not key:
        return None
    board_map = data.get(provider.strip().lower())
    if board_map and key in board_map:
        return board_map[key]
    global_map = data.get("*")
    if global_map and key in global_map:
        return global_map[key]
    return None


def set_tag_alias(
    from_tag: str,
    to_tag: str,
    *,
    source: str = "*",
    path: Path | str | None = None,
) -> Path:
    """Add or update a tag alias for *source* (``*`` for global)."""
    scope = source.strip().lower() or "*"
    src = _norm(from_tag)
    dst = to_tag.strip()
    if not src or not dst:
        raise ValueError("both from_tag and to_tag must be non-empty")
    aliases = load_tag_aliases(path)
    aliases.setdefault(scope, {})[src] = dst
    return save_tag_aliases(aliases, path)


def remove_tag_alias(
    from_tag: str,
    *,
    source: str = "*",
    path: Path | str | None = None,
) -> bool:
    """Remove a tag alias from *source*; returns True if it existed."""
    scope = source.strip().lower() or "*"
    src = _norm(from_tag)
    aliases = load_tag_aliases(path)
    bucket = aliases.get(scope)
    if not bucket or src not in bucket:
        return False
    del bucket[src]
    if not bucket:
        del aliases[scope]
    save_tag_aliases(aliases, path)
    return True
