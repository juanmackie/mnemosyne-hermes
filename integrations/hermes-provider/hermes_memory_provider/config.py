"""Read-only config loader and SQLite store-path resolver for the Mnemosyne provider."""

from __future__ import annotations

import os
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

DEFAULT_NAMESPACE = "default"
CONFIG_KEYS = (
    "db_path",
    "profile_isolation",
    "default_scope",
    "tools",
    "sync_roles",
    "skip_contexts",
    "ignore_patterns",
    "prefetch_total_chars",
    "prefetch_identity_chars",
    "include_raw_tool_capture",
    "open_loops_max_age_days",
)
DEFAULTS: dict[str, Any] = {
    "db_path": None,
    "profile_isolation": False,
    "default_scope": "session",
    "tools": None,
    "sync_roles": ["user"],
    "skip_contexts": ["cron", "flush", "subagent", "background", "skill_loop"],
    "ignore_patterns": [],
    "prefetch_total_chars": 8000,
    "prefetch_identity_chars": 3200,
    "include_raw_tool_capture": False,
    "open_loops_max_age_days": 30,
}
ENV_KEYS = {
    "db_path": "MNEMOSYNE_DB_PATH",
    "profile_isolation": "MNEMOSYNE_PROFILE_ISOLATION",
    "default_scope": "MNEMOSYNE_DEFAULT_SCOPE",
    "tools": "MNEMOSYNE_TOOLS",
    "sync_roles": "MNEMOSYNE_SYNC_ROLES",
    "skip_contexts": "MNEMOSYNE_SKIP_CONTEXTS",
    "ignore_patterns": "MNEMOSYNE_IGNORE_PATTERNS",
    "prefetch_total_chars": "MNEMOSYNE_PREFETCH_TOTAL_CHARS",
    "prefetch_identity_chars": "MNEMOSYNE_PREFETCH_IDENTITY_CHARS",
    "include_raw_tool_capture": "MNEMOSYNE_INCLUDE_RAW_TOOL_CAPTURE",
    "open_loops_max_age_days": "MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS",
}
_PROFILE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")
_BOOL_KEYS = frozenset({"profile_isolation", "include_raw_tool_capture"})
_LIST_KEYS = frozenset({"tools", "sync_roles", "skip_contexts", "ignore_patterns"})
_INT_KEYS = frozenset(
    {"prefetch_total_chars", "prefetch_identity_chars", "open_loops_max_age_days"}
)


class ConfigError(ValueError):
    """The selected Hermes configuration cannot be resolved or parsed safely."""


def ensure_lite_importable() -> None:
    """Import mnemosyne_lite, falling back to the sibling repo's src/ when absent."""
    import importlib

    try:
        importlib.import_module("mnemosyne_lite")
        return
    except ImportError as first:
        error = first
    here = os.path.dirname(os.path.realpath(__file__))
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(here))), "src")
    if os.path.isfile(os.path.join(src, "mnemosyne_lite", "__init__.py")) and src not in sys.path:
        sys.path.append(src)
    try:
        importlib.import_module("mnemosyne_lite")
    except ImportError as exc:
        raise ConfigError(f"mnemosyne_lite is not importable: {exc or error}") from exc


def active_home(hermes_home: str | None = None) -> str:
    """Active Hermes home: explicit argument, then $HERMES_HOME, then ~/.hermes."""
    if hermes_home:
        return os.path.expanduser(str(hermes_home))
    env = (os.environ.get("HERMES_HOME") or "").strip()
    return os.path.expanduser(env) if env else os.path.expanduser("~/.hermes")


def _strip_comment(line: str) -> str:
    quote = ""
    for index, char in enumerate(line):
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def _scalar(raw: str) -> Any:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        import re

        return [_scalar(part) for part in re.findall(r'"[^"]*"|\'[^\']*\'|[^,]+', inner)]
    if value == "{}":
        return {}
    low = value.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "~", ""):
        return None
    for cast in (int, float):
        try:
            return cast(value)
        except ValueError:
            continue
    return value


def _minimal_yaml(text: str) -> Any:
    """Parse the indentation-based YAML subset used by Hermes config files."""
    lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if line.strip() and line.strip() not in ("---", "..."):
            lines.append((len(line) - len(line.lstrip(" ")), line.strip()))
    if not lines:
        return {}

    def parse(index: int, indent: int) -> tuple[Any, int]:
        if lines[index][1].startswith("- "):
            items: list[Any] = []
            while (
                index < len(lines)
                and lines[index][0] == indent
                and lines[index][1].startswith("- ")
            ):
                items.append(_scalar(lines[index][1][2:]))
                index += 1
            return items, index
        mapping: dict[str, Any] = {}
        while index < len(lines) and lines[index][0] == indent:
            body = lines[index][1]
            if body.startswith("- "):
                raise ValueError(f"mixed mapping and list at {body!r}")
            key, sep, rest = body.partition(":")
            if not sep:
                raise ValueError(f"unsupported YAML line: {body!r}")
            name, rest = str(_scalar(key)), rest.strip()
            index += 1
            if rest:
                mapping[name] = _scalar(rest)
            elif index < len(lines) and lines[index][0] > indent:
                mapping[name], index = parse(index, lines[index][0])
            else:
                mapping[name] = None
        return mapping, index

    value, index = parse(0, lines[0][0])
    if index != len(lines):
        raise ValueError("unexpected trailing YAML content")
    return value


def _load_yaml(text: str) -> Any:
    try:
        import yaml
    except ImportError:
        return _minimal_yaml(text)
    return yaml.safe_load(text)


def read_config(hermes_home: str | None = None) -> dict[str, Any]:
    """Read $HERMES_HOME/config.yaml as UTF-8 without ever creating it."""
    path = os.path.join(active_home(hermes_home), "config.yaml")
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"Cannot read Hermes config: {path}") from exc
    try:
        data = _load_yaml(text)
    except Exception as exc:
        raise ConfigError(f"Cannot parse Hermes config: {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"Hermes config must be a mapping: {path}")
    return data


def provider_section(hermes_home: str | None = None) -> dict[str, Any]:
    """Return the ``memory.mnemosyne`` mapping, or ``{}`` when absent."""
    data = read_config(hermes_home)
    memory = data.get("memory")
    if memory is None:
        return {}
    if not isinstance(memory, dict):
        raise ConfigError("Hermes config 'memory' must be a mapping")
    section = memory.get("mnemosyne")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError("Hermes config 'memory.mnemosyne' must be a mapping")
    return section


def as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, (bool, int, float)):
        return bool(value)
    lowered = str(value).strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off", ""):
        return False
    return default


def as_list(value: Any, default: list[str] | None = None) -> list[str]:
    if value is None:
        return list(default or [])
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("[") and text.endswith("]"):
            parsed = _scalar(text)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        return [part.strip() for part in text.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise ConfigError(f"expected a list, got {type(value).__name__}")


def as_int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ConfigError(f"expected an integer, got {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"expected an integer, got {value!r}") from exc


def validate_profile(profile: Any) -> str:
    """Validate a lowercase ASCII bank name (``[a-z0-9_-]``, max 64 chars)."""
    value = "default" if profile is None else str(profile)
    if not value or len(value) > 64 or any(ch not in _PROFILE_CHARS for ch in value):
        raise ConfigError(
            f"invalid profile name {profile!r}: use 1-64 lowercase ASCII chars from [a-z0-9_-]"
        )
    return value


def _clean_db_path(raw: str) -> str:
    value = str(raw).strip()
    if not value or "\x00" in value:
        raise ConfigError(f"invalid db_path: {raw!r}")
    if value == ":memory:":
        raise ConfigError("db_path must be a filesystem path, not ':memory:'")
    return os.path.expanduser(value)


def resolve_db_path(
    hermes_home: str | None = None,
    *,
    db_path: str | None = None,
    profile: str = "default",
    profile_isolation: Any = None,
    section: dict[str, Any] | None = None,
) -> str:
    """Resolve the SQLite store path. ``db_path`` always wins over isolation."""
    home = active_home(hermes_home)
    bank = validate_profile(profile)
    values = provider_section(home) if section is None else section
    explicit = db_path if db_path not in (None, "") else values.get("db_path")
    if explicit not in (None, ""):
        return _clean_db_path(str(explicit))
    env_path = (os.environ.get("MNEMOSYNE_DB_PATH") or "").strip()
    if env_path:
        return _clean_db_path(env_path)
    if profile_isolation is None:
        if "profile_isolation" in values and values.get("profile_isolation") is not None:
            profile_isolation = values.get("profile_isolation")
        elif ENV_KEYS["profile_isolation"] in os.environ:
            profile_isolation = os.environ[ENV_KEYS["profile_isolation"]]
        else:
            profile_isolation = False
    isolated = as_bool(profile_isolation) and bank != "default"
    data_dir = (os.environ.get("MNEMOSYNE_DATA_DIR") or "").strip()
    base = os.path.expanduser(data_dir) if data_dir else os.path.join(home, "mnemosyne", "data")
    if isolated:
        return os.path.join(base, "banks", bank, "mnemosyne.db")
    return os.path.join(base, "mnemosyne.db")


def _coerce(key: str, value: Any) -> Any:
    if key in _BOOL_KEYS:
        return as_bool(value, bool(DEFAULTS[key]))
    if key in _LIST_KEYS:
        return as_list(value, list(DEFAULTS[key] or []))
    if key in _INT_KEYS:
        return as_int(value, int(DEFAULTS[key]))
    return str(value).strip().lower() if key == "default_scope" else value


def load_settings(
    hermes_home: str | None = None, overrides: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Resolve all config keys: kwargs > config.yaml > env > defaults."""
    section, overrides = provider_section(hermes_home), overrides or {}
    settings: dict[str, Any] = {
        key: list(value) if isinstance(value, list) else value for key, value in DEFAULTS.items()
    }
    for key in CONFIG_KEYS:
        if key == "db_path":
            continue
        if ENV_KEYS[key] in os.environ:
            settings[key] = _coerce(key, os.environ[ENV_KEYS[key]])
        if key in section and section[key] is not None:
            settings[key] = _coerce(key, section[key])
        if key in overrides and overrides[key] is not None:
            settings[key] = _coerce(key, overrides[key])
    if settings["default_scope"] not in ("session", "global"):
        raise ConfigError(
            f"default_scope must be 'session' or 'global', got {settings['default_scope']!r}"
        )
    settings["prefetch_total_chars"] = max(0, int(settings["prefetch_total_chars"]))
    settings["prefetch_identity_chars"] = max(0, int(settings["prefetch_identity_chars"]))
    settings["open_loops_max_age_days"] = int(settings["open_loops_max_age_days"])
    return settings
