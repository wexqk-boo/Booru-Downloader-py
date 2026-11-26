"""Сохранённые пресеты поиска для интерактивного мастера ``bdl tui``."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from ..config import xdg_config_home


def default_presets_path() -> Path:
    return xdg_config_home() / "bdl" / "presets.json"


def load_presets(path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    file_path = Path(path).expanduser() if path else default_presets_path()
    if not file_path.is_file():
        return {}
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(k): v for k, v in payload.items() if isinstance(v, dict)}


def _write_presets(presets: dict[str, dict[str, Any]], file_path: Path) -> Path:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(presets, ensure_ascii=False, indent=2) + "\n"
    handle, tmp_name = tempfile.mkstemp(dir=str(file_path.parent), prefix=".presets-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, file_path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return file_path


def save_preset(name: str, answers: dict[str, Any], path: Path | str | None = None) -> Path:
    clean = name.strip()
    if not clean:
        raise ValueError("Preset name cannot be empty")
    file_path = Path(path).expanduser() if path else default_presets_path()
    presets = load_presets(file_path)
    aspect = answers.get("aspect")
    presets[clean] = {
        "sources": list(answers.get("sources") or []),
        "tags": str(answers.get("tags") or ""),
        "source_tags": dict(answers.get("source_tags") or {}),
        "limit": int(answers.get("limit") or 50),
        "order": str(answers.get("order") or ""),
        "rating": answers.get("rating"),
        "aspect": list(aspect) if aspect else None,
        "out": str(answers["out"]) if answers.get("out") else "",
    }
    return _write_presets(presets, file_path)


def delete_preset(name: str, path: Path | str | None = None) -> bool:
    file_path = Path(path).expanduser() if path else default_presets_path()
    presets = load_presets(file_path)
    if name not in presets:
        return False
    del presets[name]
    _write_presets(presets, file_path)
    return True


def preset_to_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    """Преобразует сохранённый JSON-пресет в словарь ``defaults`` для ``run_wizard``."""
    data = dict(raw)
    aspect = data.get("aspect")
    if isinstance(aspect, list) and len(aspect) == 2:
        data["aspect"] = (float(aspect[0]), float(aspect[1]))
    else:
        data["aspect"] = None
    return data
