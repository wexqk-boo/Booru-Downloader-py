"""Interactive setup wizard built on ``questionary``.

The wizard collects every parameter the downloader needs and returns it as a
plain dictionary. All user-facing strings come from :mod:`bdl.i18n`; the only
file it writes outside itself is the tag blacklist, through its public helpers.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..blacklist import (
    BUILTIN_TAGS,
    expand_tag,
    load_user_blacklist,
    save_user_blacklist,
)
from ..config import (
    default_concurrency,
    default_out_dir,
    env_first,
    get_setting,
    load_credentials,
    load_proxy,
    set_setting,
)
from ..filters import AVATAR_ASPECT, WALLPAPER_ASPECT, parse_aspect_range
from ..i18n import t
from ..providers import ALL, PROVIDERS
from . import presets as preset_store
from . import style

if TYPE_CHECKING:
    from types import ModuleType

# Rating option codes mapped to the value stored in the result dictionary.
# ``all`` means "no restriction" and is reported as ``None``.
_RATING_OPTIONS: tuple[tuple[str, str | None, str], ...] = (
    ("safe", "safe", "tui.rating_safe"),
    ("suggestive", "suggestive", "tui.rating_suggestive"),
    ("nsfw", "nsfw", "tui.rating_nsfw"),
    ("all", None, "tui.rating_all"),
)

_GEOMETRY_WALLPAPERS = "wallpapers"
_GEOMETRY_AVATARS = "avatars"
_GEOMETRY_CUSTOM = "custom"
_GEOMETRY_NONE = "none"

_ORDER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("new", "tui.order_new"),
    ("top", "tui.order_top"),
)

#: Parallel transfers the wizard hands over when the user has not saved a
#: preference. The pool then tunes itself to the measured line speed.
DEFAULT_CONCURRENCY = 8

_DEFAULT_LIMIT = 50

#: Download switches the wizard no longer asks about: notification on, the
#: rest off. ``bdl dl`` still exposes every flag for anyone who wants them.
DEFAULT_OPTIONS: dict[str, bool] = {
    "sidecar": False,
    "checksum": False,
    "force": False,
    "notify": True,
}

#: Sentinel returned when the user cancels a prompt where ``None`` is also a
#: valid answer (e.g. "All ratings", "No aspect filter", "New search").
_CANCELLED = object()

#: How many blacklist entries the summary prints before collapsing the rest.
_SUMMARY_BLACKLIST = 8


def _load_questionary() -> ModuleType:
    """Import ``questionary`` lazily, translating a missing dependency."""
    try:
        import questionary
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise RuntimeError(t("error.questionary_missing")) from exc
    return questionary


def _positive_int(text: str) -> bool | str:
    """Validator: the answer must be a whole number greater than zero."""
    stripped = text.strip()
    if stripped.isdigit() and int(stripped) > 0:
        return True
    return t("tui.limit_invalid")


def _non_empty(text: str) -> bool | str:
    """Validator: something has to be typed in."""
    return True if text.strip() else t("tui.out_required")


def _aspect_range(text: str) -> bool | str:
    """Validator: the answer must parse through ``parse_aspect_range``."""
    stripped = text.strip()
    if not stripped:
        return t("tui.aspect_required")
    try:
        parse_aspect_range(stripped)
    except ValueError as exc:
        return t("tui.aspect_invalid", value=stripped, error=str(exc))
    return True


def _at_least_one(selected: list[str]) -> bool | str:
    """Validator for the source checkbox."""
    return True if selected else t("tui.sources_required")


def _parse_extra_tags(raw: str) -> list[str]:
    """Split a free-form tag line on commas and whitespace."""
    return [chunk.strip().lower() for chunk in re.split(r"[,\s]+", raw) if chunk.strip()]


def _tag_completer(provider_key: str | None = None) -> Any:
    """A prompt_toolkit completer tailored to *provider_key* (or the global DB).

    When a specific board is active, async completions query that board's own
    tag API (with DoH and 24h on-disk cache) so suggestions match the board's
    real tag taxonomy rather than mixing in Danbooru tags.
    """
    from prompt_toolkit.completion import Completer, Completion

    def typed_word(document: Any) -> str:
        return document.get_word_before_cursor(WORD=True).lower()

    def local_tags(word: str) -> list[str]:
        from ..tags.commands import local_hints

        try:
            return list(local_hints(word, limit=16))
        except Exception:  # pragma: no cover - the dictionary is optional
            return []

    def as_completions(word: str, hints: list[str]) -> list[Completion]:
        seen: set[str] = set()
        found: list[Completion] = []
        for hint in hints:
            if hint in seen:
                continue
            seen.add(hint)
            found.append(Completion(hint, start_position=-len(word)))
            if len(found) >= 16:
                break
        return found

    class _SiteAwareTags(Completer):
        def __init__(self) -> None:
            self._session: Any = None
            self._resolver: Any = None

        async def _get_site_session(self) -> Any:
            if self._session is None or self._session.closed:
                from ..tags.store import open_tag_session

                self._session, self._resolver = open_tag_session(proxy=load_proxy(), timeout=4.0)
            return self._session

        async def aclose(self) -> None:
            if self._session is not None and not self._session.closed:
                await self._session.close()
            self._session = None
            if self._resolver is not None:
                await self._resolver.close()
            self._resolver = None

        def get_completions(self, document: Any, complete_event: Any):
            word = typed_word(document)
            if len(word) < 2:
                return
            if provider_key is None:
                yield from as_completions(word, local_tags(word))

        async def get_completions_async(self, document: Any, complete_event: Any):
            word = typed_word(document)
            if len(word) < 2:
                return
            if provider_key is not None:
                try:
                    from ..tags.store import fetch_site_tags

                    creds = load_credentials().get(provider_key)
                    session = await self._get_site_session()
                    site_hints = await fetch_site_tags(
                        provider_key,
                        session,
                        word,
                        creds.for_url() if creds else None,
                    )
                    if site_hints:
                        for completion in as_completions(word, site_hints):
                            yield completion
                        return
                except (OSError, RuntimeError, ValueError):
                    pass

            hints = local_tags(word)
            if len(hints) < 16:
                try:
                    from ..tags.store import db_hints, load_db

                    data = await load_db()
                    if data is not None:
                        hints.extend(db_hints(data, word, 16))
                except (OSError, RuntimeError, ValueError):
                    pass
            for completion in as_completions(word, hints):
                yield completion

    return _SiteAwareTags()


async def _ask_sources(q: ModuleType, defaults: dict[str, Any]) -> list[str] | None:
    """Pick one or more sources (or ``all``)."""
    preset = {key for key in (defaults.get("sources") or []) if key in PROVIDERS or key == ALL}
    if not preset:
        preset = {ALL}
    choices = [
        *(q.Choice(title=PROVIDERS[key].title, value=key, checked=key in preset) for key in PROVIDERS),
        q.Choice(title=t("tui.source_all"), value=ALL, checked=ALL in preset),
    ]
    selected = await q.checkbox(
        t("tui.sources"),
        choices=choices,
        validate=_at_least_one,
        instruction=t("tui.sources_hint"),
        style=style.build_style(),
    ).ask_async()
    if selected is None:
        return None
    deduped = list(dict.fromkeys(selected))
    if ALL in deduped or len({k for k in deduped if k in PROVIDERS}) == len(PROVIDERS):
        return [ALL]
    return deduped


async def _ask_tags(
    q: ModuleType,
    defaults: dict[str, Any],
    sources: list[str] | None = None,
) -> tuple[str, dict[str, str]] | None:
    """Ask search tags, using live per-site autocomplete when specific boards are picked."""
    from prompt_toolkit.shortcuts import CompleteStyle

    specific = [key for key in (sources or []) if key in PROVIDERS]
    use_per_site_prompt = bool(sources) and ALL not in (sources or []) and len(specific) > 1

    if use_per_site_prompt:
        mode = await q.select(
            t("tui.tags_mode"),
            choices=[
                q.Choice(title=t("tui.tags_mode_per_site"), value="per_site"),
                q.Choice(title=t("tui.tags_mode_shared"), value="shared"),
            ],
            default="per_site",
            style=style.build_style(),
        ).ask_async()
        if mode is None:
            return None
        if mode == "per_site":
            per_site: dict[str, str] = {}
            preset_map = defaults.get("source_tags") or {}
            for key in specific:
                title = PROVIDERS[key].title
                completer = _tag_completer(provider_key=key)
                try:
                    answer = await q.text(
                        t("tui.tags_for_source", source=title),
                        default=str(preset_map.get(key) or defaults.get("tags") or ""),
                        instruction=t("tui.tags_hint_site", source=PROVIDERS[key].short or key),
                        style=style.build_style(),
                        completer=completer,
                        complete_style=CompleteStyle.MULTI_COLUMN,
                    ).ask_async()
                finally:
                    await completer.aclose()
                if answer is None:
                    return None
                per_site[key] = answer.strip()
            summary = " | ".join(f"{PROVIDERS[k].label}: {v or '-'}" for k, v in per_site.items())
            return summary, per_site

    single_site = specific[0] if (sources and ALL not in sources and len(specific) == 1) else None
    instruction = (
        t("tui.tags_hint_site", source=PROVIDERS[single_site].short or single_site)
        if single_site
        else t("tui.tags_hint")
    )
    completer = _tag_completer(provider_key=single_site)
    try:
        answer = await q.text(
            t("tui.tags"),
            default=str(defaults.get("tags") or ""),
            instruction=instruction,
            style=style.build_style(),
            completer=completer,
            complete_style=CompleteStyle.MULTI_COLUMN,
        ).ask_async()
    finally:
        await completer.aclose()
    if answer is None:
        return None
    return answer.strip(), ({single_site: answer.strip()} if single_site else {})


def _fix_typos(tags: str) -> str:
    """Correct obvious typos when explicitly invoked."""
    from ..tags.suggest import correct_typos

    fixed, changes = correct_typos(tags)
    for typed, replacement in changes:
        style.note(t("tui.tags_fixed", typed=typed, tag=replacement))
    return fixed


async def _ask_limit(q: ModuleType, defaults: dict[str, Any]) -> int | None:
    """Posts per source, a positive whole number."""
    preset = str(defaults.get("limit") or _DEFAULT_LIMIT)
    answer = await q.text(
        t("tui.limit"),
        default=preset,
        validate=_positive_int,
        instruction=t("tui.limit_hint"),
        style=style.build_style(),
    ).ask_async()
    if answer is None:
        return None
    return int(answer.strip())


async def _ask_order(q: ModuleType, defaults: dict[str, Any]) -> str | None:
    """How the board ranks the results."""
    preset = str(defaults.get("order") or "new").lower()
    choices = [q.Choice(title=t(label), value=code) for code, label in _ORDER_OPTIONS]
    answer = await q.select(
        t("tui.order"),
        choices=choices,
        default=preset if preset in {code for code, _ in _ORDER_OPTIONS} else "new",
        instruction=t("tui.order_hint"),
        style=style.build_style(),
    ).ask_async()
    return None if answer is None else ("" if answer == "new" else answer)


async def _ask_rating(q: ModuleType, defaults: dict[str, Any]) -> Any:
    """Allowed content category."""
    preset = str(defaults.get("rating") or "all").lower()
    choices = [q.Choice(title=t(label), value=code) for code, _, label in _RATING_OPTIONS]
    answer = await q.select(
        t("tui.category"),
        choices=choices,
        default=preset if preset in {code for code, _, _ in _RATING_OPTIONS} else "all",
        instruction=t("tui.category_hint"),
        style=style.build_style(),
    ).ask_async()
    if answer is None:
        return _CANCELLED
    for code, value, _ in _RATING_OPTIONS:
        if code == answer:
            return value
    return None


async def _ask_out(q: ModuleType, defaults: dict[str, Any]) -> Path | None:
    """Output root, asked once and then remembered in the config."""
    from_env = env_first("BDL_OUT", "BOORU_DL_OUT")
    if from_env:
        return Path(from_env).expanduser()
    saved = get_setting("out").strip()
    if saved:
        return Path(saved).expanduser()

    preset = str(defaults.get("out") or default_out_dir())
    answer = await q.text(
        t("tui.out"),
        default=preset,
        validate=_non_empty,
        instruction=t("tui.out_hint"),
        style=style.build_style(),
    ).ask_async()
    if answer is None:
        return None
    out = Path(answer.strip()).expanduser()
    set_setting("out", str(out))
    return out


async def _ask_aspect(q: ModuleType, defaults: dict[str, Any]) -> Any:
    """Aspect-ratio window, asked only for the custom option."""
    options = (
        (_GEOMETRY_WALLPAPERS, "tui.geometry_wallpapers"),
        (_GEOMETRY_AVATARS, "tui.geometry_avatars"),
        (_GEOMETRY_CUSTOM, "tui.geometry_custom"),
        (_GEOMETRY_NONE, "tui.geometry_none"),
    )
    preset = str(defaults.get("geometry") or _GEOMETRY_NONE).lower()
    choices = [q.Choice(title=t(label), value=code) for code, label in options]
    answer = await q.select(
        t("tui.geometry"),
        choices=choices,
        default=preset if preset in {code for code, _ in options} else _GEOMETRY_NONE,
        instruction=t("tui.geometry_hint"),
        style=style.build_style(),
    ).ask_async()
    if answer is None:
        return _CANCELLED
    if answer == _GEOMETRY_WALLPAPERS:
        return WALLPAPER_ASPECT
    if answer == _GEOMETRY_AVATARS:
        return AVATAR_ASPECT
    if answer != _GEOMETRY_CUSTOM:
        return None
    raw = await q.text(
        t("tui.aspect"),
        default=str(defaults.get("aspect_text") or ""),
        validate=_aspect_range,
        instruction=t("tui.aspect_hint"),
        style=style.build_style(),
    ).ask_async()
    if raw is None:
        return _CANCELLED
    return parse_aspect_range(raw)


def _blacklist_summary(saved: set[str]) -> str:
    if not saved:
        return t("tui.blacklist_none")
    shown = ", ".join(sorted(saved)[:6])
    if len(saved) > 6:
        shown = f"{shown} {t('tui.summary_more', count=len(saved) - 6)}"
    return f"{t('tui.blacklist_saved', count=len(saved))} — {shown}"


def _print_blacklist_sections(user: set[str], builtin: set[str]) -> None:
    from rich.console import Console

    console = Console()
    console.print(f"[bold]{t('tui.blacklist_user_header')}[/]")
    if user:
        for tag in sorted(user):
            console.print(f"  [cyan]{tag}[/]")
    else:
        console.print(f"[dim]{t('tui.blacklist_empty_user')}[/]")
    console.print(f"[bold]{t('tui.blacklist_builtin_header')}[/]")
    for tag in sorted(builtin):
        console.print(f"  [dim]{tag}[/]")


async def _ask_blacklist(q: ModuleType, defaults: dict[str, Any]) -> set[str] | None:
    saved = load_user_blacklist()
    while True:
        choice = await q.select(
            t("tui.blacklist") + " — " + _blacklist_summary(saved),
            choices=[
                q.Choice(title=t("tui.blacklist_use_saved"), value="use"),
                q.Choice(title=t("tui.blacklist_add"), value="add"),
                q.Choice(title=t("tui.blacklist_remove"), value="remove"),
                q.Choice(title=t("tui.blacklist_view"), value="view"),
            ],
            default="use",
            style=style.build_style(),
        ).ask_async()
        if choice is None:
            return None

        if choice == "use":
            return set(saved) | set(BUILTIN_TAGS)

        if choice == "view":
            _print_blacklist_sections(saved, set(BUILTIN_TAGS))
            await q.text(t("tui.blacklist_back"), default="", style=style.build_style()).ask_async()
            continue

        if choice == "add":
            raw = await q.text(
                t("tui.blacklist_add_prompt"),
                default="",
                instruction=t("tui.blacklist_add_hint"),
                style=style.build_style(),
            ).ask_async()
            if raw is None:
                return None
            typed = _parse_extra_tags(raw)
            if not typed:
                continue
            expanded: set[str] = set()
            for tag in typed:
                expanded |= expand_tag(tag)
            keep = await q.confirm(
                t("tui.blacklist_persist"), default=True, style=style.build_style()
            ).ask_async()
            if keep is None:
                return None
            if keep:
                saved |= expanded
                save_user_blacklist(saved)
            else:
                return set(saved) | set(BUILTIN_TAGS) | expanded
            continue

        if choice == "remove":
            if not saved:
                continue
            picked = await q.checkbox(
                t("tui.blacklist_remove_prompt"),
                choices=[q.Choice(title=tag, value=tag, checked=False) for tag in sorted(saved)],
                instruction=t("tui.blacklist_remove_hint"),
                style=style.build_style(),
            ).ask_async()
            if picked is None:
                return None
            if not picked:
                continue
            for tag in picked:
                saved -= expand_tag(tag)
            save_user_blacklist(saved)
            continue


def _describe_geometry(aspect: tuple[float, float] | None) -> str:
    if aspect is None:
        return t("tui.geometry_none")
    if aspect == WALLPAPER_ASPECT:
        return t("tui.geometry_wallpapers")
    if aspect == AVATAR_ASPECT:
        return t("tui.geometry_avatars")
    return f"{aspect[0]:g}–{aspect[1]:g}"


def _describe_rating(rating: str | None) -> str:
    return t(f"tui.cat_{rating or 'all'}")


def _describe_sources(sources: list[str]) -> str:
    names = [PROVIDERS[key].title if key in PROVIDERS else t("tui.source_all") for key in sources]
    return ", ".join(names)


def _print_summary(answers: dict[str, Any]) -> None:
    rows = (
        (t("tui.summary_sources"), _describe_sources(answers["sources"])),
        (t("tui.summary_tags"), answers["tags"] or t("tui.no_tags")),
        (t("tui.summary_limit"), str(answers["limit"])),
        (t("tui.summary_rating"), _describe_rating(answers["rating"])),
        (t("tui.summary_geometry"), _describe_geometry(answers["aspect"])),
        (t("tui.summary_out"), str(answers["out"])),
    )
    console = style.console()
    console.print(f"\n[bold #ff5f87]▌[/] [bold]{t('tui.summary')}[/]")
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        console.print(f"  [dim]{label:<{width}}[/]  {value}")
    if answers["blacklist"]:
        tags = sorted(answers["blacklist"])
        shown = ", ".join(tags[:_SUMMARY_BLACKLIST]) if len(tags) > 1 else tags[0]
        if len(tags) > _SUMMARY_BLACKLIST:
            shown = f"{shown} {t('tui.summary_more', count=len(tags) - _SUMMARY_BLACKLIST)}"
        console.print(f"  [dim]{t('tui.summary_blacklist'):<{width}}[/]  {shown}")


async def _pick_preset(q: ModuleType) -> Any:
    """Предлагает выбрать сохранённый пресет или начать новый поиск."""
    while True:
        saved = preset_store.load_presets()
        if not saved:
            return {}
        choices = [q.Choice(title=t("tui.preset_new"), value="__new__")]
        for name, item in saved.items():
            tags = str(item.get("tags") or "-")
            sources = ", ".join(item.get("sources") or []) or ALL
            choices.append(q.Choice(title=f"⚡ {name} ({sources}: {tags})", value=name))
        choices.append(q.Choice(title=t("tui.preset_delete"), value="__delete__"))

        picked = await q.select(
            t("tui.preset_select"),
            choices=choices,
            default="__new__",
            style=style.build_style(),
        ).ask_async()
        if picked is None:
            return _CANCELLED
        if picked == "__new__":
            return {}
        if picked == "__delete__":
            target = await q.select(
                t("tui.preset_delete_pick"),
                choices=[q.Choice(title=name, value=name) for name in saved],
                style=style.build_style(),
            ).ask_async()
            if target is None:
                return _CANCELLED
            if target:
                preset_store.delete_preset(target)
            continue
        return preset_store.preset_to_defaults(saved[picked])


async def run_wizard(defaults: dict[str, Any] | None = None, *, offer_presets: bool = False) -> dict[str, Any] | None:
    """Run the interactive wizard and return the download parameters."""
    q = _load_questionary()
    preset: dict[str, Any] = dict(defaults or {})
    try:
        style.banner()
        if offer_presets and not defaults:
            picked = await _pick_preset(q)
            if picked is _CANCELLED:
                return None
            preset = picked
        style.section("tui.step_sources")
        sources = await _ask_sources(q, preset)
        if sources is None:
            return None

        style.section("tui.step_search")
        tag_result = await _ask_tags(q, preset, sources)
        if tag_result is None:
            return None
        tags, source_tags = tag_result
        limit = await _ask_limit(q, preset)
        if limit is None:
            return None
        order = await _ask_order(q, preset)
        if order is None:
            return None
        rating = await _ask_rating(q, preset)
        if rating is _CANCELLED:
            return None

        style.section("tui.step_geometry")
        aspect = await _ask_aspect(q, preset)
        if aspect is _CANCELLED:
            return None

        style.section("tui.step_blacklist")
        blacklist = await _ask_blacklist(q, preset)
        if blacklist is None:
            return None

        out = await _ask_out(q, preset)
        if out is None:
            return None

        answers = {
            "sources": list(sources),
            "tags": tags.strip(),
            "source_tags": source_tags,
            "limit": limit,
            "order": order,
            "out": out,
            "concurrency": default_concurrency(),
            "rating": rating,
            "aspect": aspect,
            "blacklist": blacklist,
            "options": dict(DEFAULT_OPTIONS),
        }
        style.section("tui.step_review")
        _print_summary(answers)
        confirmed = await q.confirm(t("tui.confirm"), default=True, style=style.build_style()).ask_async()
        if confirmed and offer_presets:
            want_save = await q.confirm(t("tui.preset_save"), default=False, style=style.build_style()).ask_async()
            if want_save:
                name = await q.text(
                    t("tui.preset_name"),
                    default="",
                    style=style.build_style(),
                ).ask_async()
                if name and name.strip():
                    preset_store.save_preset(name.strip(), answers)
    except (KeyboardInterrupt, EOFError):
        return None
    if not confirmed:
        return None
    return answers


__all__ = ["DEFAULT_CONCURRENCY", "DEFAULT_OPTIONS", "run_wizard"]
