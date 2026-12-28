"""Lightweight CLI configuration: board credentials from .env, default paths.

Self-contained: the .env parser and provider credentials live here.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .providers import CREDENTIAL_PREFIXES, PROVIDERS

LOG = logging.getLogger(__name__)

DEFAULT_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

#: Name used under every XDG directory (config / data / cache / state).
APP_DIR = "bdl"

#: Parallel media transfers when neither config.json nor a flag says otherwise.
#: 8 keeps a 100 Mbit line busy without opening a socket storm.
DEFAULT_CONCURRENCY = 8

#: ``--turbo`` and the ceiling the adaptive ramp may climb to: for the fat
#: pipes (1-5 Gbit/s) where a small pool leaves the line idle.
TURBO_CONCURRENCY = 20

#: Hard cap, so a typo in config.json or a flag cannot open 10 000 sockets.
MAX_CONCURRENCY = 64

#: Loopback hostnames checked for reachability before handing PROXY_URL to aiohttp.
_LOCAL_PROXY_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True, slots=True)
class ProviderCredentials:
    api_key: str = ""
    user_id: str = ""
    login: str = ""

    def for_url(self) -> dict[str, str]:
        data = {"api_key": self.api_key.strip()}
        if self.user_id.strip():
            data["user_id"] = self.user_id.strip()
        if self.login.strip():
            data["login"] = self.login.strip()
        return {key: value for key, value in data.items() if value}


def _parse_value(raw: str) -> str:
    """Handle VALUE, "quoted" and 'quoted', stripping inline comments."""
    raw = raw.strip()
    if raw[:1] in {'"', "'"}:
        quote = raw[0]
        end = raw.find(quote, 1)
        return raw[1:end] if end != -1 else raw[1:]
    return raw.split(" #", 1)[0].split("\t#", 1)[0].strip()


def load_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env parser: KEY=VALUE, # comments, quotes, export."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return values

    for raw in raw_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        values[key] = _parse_value(value)
    return values


def _env_or_dotenv(name: str, dotenv: dict[str, str]) -> str:
    value = os.environ.get(name)
    return (value or dotenv.get(name, "")).strip()


def credential_prefix(key: str) -> str:
    """The ``.env`` prefix a provider's credentials live under.

    Usually the upper-cased key, but a dotted name such as ``konachan.net``
    would look for ``KONACHAN.NET_API_KEY`` — a variable nobody writes. The
    alias table spells those out as ``KONACHAN_NET_API_KEY``.
    """
    return CREDENTIAL_PREFIXES.get(key, key.upper())


def xdg_config_home() -> Path:
    return Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"))


def xdg_data_home() -> Path:
    return Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local" / "share"))


def xdg_cache_home() -> Path:
    return Path(os.getenv("XDG_CACHE_HOME", Path.home() / ".cache"))


def xdg_state_home() -> Path:
    return Path(os.getenv("XDG_STATE_HOME", Path.home() / ".local" / "state"))


def resolve_env_file(env_file: str | Path | None = None) -> Path:
    """Locate the active ``.env`` file.

    Explicit ``--env-file`` always wins. Otherwise checks:
    1. ``~/.config/bdl/.env`` (works cleanly under ``pipx`` installs);
    2. ``./.env`` in the current working directory;
    3. the package-adjacent ``DEFAULT_ENV_FILE``.
    """
    if env_file:
        return Path(env_file).expanduser()
    candidates = (
        xdg_config_home() / APP_DIR / ".env",
        Path.cwd() / ".env",
        DEFAULT_ENV_FILE,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return DEFAULT_ENV_FILE


def _load_merged_dotenv(env_file: str | Path | None = None) -> dict[str, str]:
    """Merge project .env with ~/.config/bdl/.env (config wins), or read explicit --env-file."""
    if env_file:
        return load_dotenv(Path(env_file).expanduser())
    merged: dict[str, str] = {}
    for candidate in (DEFAULT_ENV_FILE, Path.cwd() / ".env", xdg_config_home() / APP_DIR / ".env"):
        merged.update(load_dotenv(candidate))
    return merged


def load_credentials(env_file: str | Path | None = None) -> dict[str, ProviderCredentials]:
    """Read .env (or the real environment) and collect credentials per provider."""
    dotenv = _load_merged_dotenv(env_file)
    credentials: dict[str, ProviderCredentials] = {}
    for key in PROVIDERS:
        prefix = credential_prefix(key)
        api_key = _env_or_dotenv(f"{prefix}_API_KEY", dotenv)
        user_id = _env_or_dotenv(f"{prefix}_USER_ID", dotenv)
        login = _env_or_dotenv(f"{prefix}_LOGIN", dotenv)
        if key == "e926":
            api_key = api_key or _env_or_dotenv("E621_API_KEY", dotenv)
            login = login or _env_or_dotenv("E621_LOGIN", dotenv)
        elif key == "zerochan":
            login = login or _env_or_dotenv("ZEROCHAN_USERNAME", dotenv)
        credentials[key] = ProviderCredentials(
            api_key=api_key,
            user_id=user_id,
            login=login,
        )
    return credentials


def load_zerochan_username(env_file: str | Path | None = None) -> str:
    """Return configured ZEROCHAN_USERNAME for User-Agent identification."""
    dotenv = _load_merged_dotenv(env_file)
    return _env_or_dotenv("ZEROCHAN_USERNAME", dotenv)


def is_local_proxy_reachable(proxy: str, timeout: float = 0.4) -> bool:
    """Return False when *proxy* points to a closed loopback port.

    Switching from a local proxy client (e.g. Happ/Hiddify on 127.0.0.1:10808)
    to a system VPN (like HideMy) leaves ``PROXY_URL`` pointing at a dead local
    port, which would otherwise fail every single request immediately.
    """
    try:
        parts = urlsplit(proxy)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return True
    if host not in _LOCAL_PROXY_HOSTS:
        return True
    if port is None:
        return True
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def load_proxy(env_file: str | Path | None = None, *, check_local: bool = True) -> str:
    dotenv = _load_merged_dotenv(env_file)
    proxy = _env_or_dotenv("PROXY_URL", dotenv) or _env_or_dotenv("HTTPS_PROXY", dotenv)
    if proxy and check_local and not is_local_proxy_reachable(proxy):
        LOG.warning(
            "PROXY_URL (%s) is unreachable (local proxy client is off); connecting directly",
            proxy,
        )
        return ""
    return proxy


def default_db_path() -> Path:
    """SQLite download state: ~/.local/share/bdl/downloads.sqlite3."""
    return xdg_data_home() / APP_DIR / "downloads.sqlite3"


def env_first(*names: str) -> str:
    """First non-empty environment variable among ``names``."""
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def config_path() -> Path:
    """~/.config/bdl/config.json — CLI settings."""
    return xdg_config_home() / APP_DIR / "config.json"


def load_config() -> dict[str, str]:
    path = config_path()
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def atomic_write_text(path: Path, text: str, *, prefix: str | None = None) -> Path:
    """Write UTF-8 text atomically via temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=prefix or f".{path.name}-",
        suffix=".tmp",
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


def save_config(values: dict[str, str]) -> None:
    atomic_write_text(config_path(), json.dumps(values, ensure_ascii=False, indent=2) + "\n", prefix=".config-")


def get_setting(name: str) -> str:
    return load_config().get(name, "")


def set_setting(name: str, value: str) -> None:
    values = load_config()
    values[name] = value
    save_config(values)


#: Settings ``bdl config set`` accepts, with a validator and a short help line.
#: Anything else is stored verbatim, which keeps the command useful for
#: settings added later without a code change.
_CONFIG_VALIDATORS: dict[str, Callable[[str], str | None]] = {}


def _concurrency_validator(raw: str) -> str | None:
    value = parse_concurrency(raw)
    if value is None:
        return f"concurrency must be a whole number between 1 and {MAX_CONCURRENCY}"
    return None


_CONFIG_VALIDATORS["concurrency"] = _concurrency_validator


def config_validator(key: str) -> Callable[[str], str | None] | None:
    """Return the checker for a config key, or None when it needs no checking."""
    return _CONFIG_VALIDATORS.get(key)


def default_out_dir() -> Path:
    """Default root folder: BDL_OUT, then config.json ``out``, then ~/Pictures/booru.

    Every command that takes ``--out`` falls back to this, so both the
    environment and ``bdl config set out ...`` behave as expected.
    """
    raw = env_first("BDL_OUT", "BOORU_DL_OUT") or get_setting("out").strip()
    return Path(raw).expanduser() if raw else Path.home() / "Pictures" / "booru"


def clamp_concurrency(value: int) -> int:
    """Keep a pool size inside sane bounds, whatever the source."""
    return max(1, min(MAX_CONCURRENCY, value))


def parse_concurrency(raw: str) -> int | None:
    """Read a concurrency setting, or None when it is absent or unusable.

    A bad value in config.json must not stop a download: the caller falls back
    to the default and the user finds out through ``bdl config get``.
    """
    text = raw.strip()
    if not text:
        return None
    try:
        return clamp_concurrency(int(text))
    except ValueError:
        return None


def default_concurrency() -> int:
    """Pool size to start a run with: BDL_CONCURRENCY, config.json, then 8.

    The environment wins because it is the per-invocation escape hatch, and the
    saved setting is what ``bdl config set concurrency N`` writes.
    """
    from_env = parse_concurrency(env_first("BDL_CONCURRENCY"))
    if from_env is not None:
        return from_env
    from_config = parse_concurrency(get_setting("concurrency"))
    return from_config if from_config is not None else DEFAULT_CONCURRENCY


@dataclass(frozen=True, slots=True)
class ClientSettingsShim:
    """Duck-typed settings for ``ProviderClient`` (``bdl.providers.client``).

    ``ProviderClient`` only reads ``cache_ttl``, ``max_cache_entries``,
    ``proxy`` and ``credentials_for()``, so the full settings object is overkill here.
    """

    credentials: dict[str, ProviderCredentials]
    cache_ttl: float = 180.0
    max_cache_entries: int = 256
    proxy: str = ""

    def credentials_for(self, provider_key: str) -> dict[str, str]:
        creds = self.credentials.get(provider_key)
        return creds.for_url() if creds else {}
