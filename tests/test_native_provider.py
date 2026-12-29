"""Contract tests for the native Mnemosyne Hermes provider backed by mnemosyne_lite v4."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PROVIDER_ROOT = ROOT / "integrations" / "hermes-provider"
PROVIDER_DIR = PROVIDER_ROOT / "hermes_memory_provider"
if str(PROVIDER_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVIDER_ROOT))

from hermes_memory_provider import (  # noqa: E402
    ALL_TOOLS,
    CORE_TOOLS,
    EXTRA_TOOLS,
    MnemosyneMemoryProvider,
    config,
)
from hermes_memory_provider import cli as provider_cli  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in list(os.environ):
        if key.startswith("MNEMOSYNE_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))


def _make_provider(
    tmp_path: Path, session_id: str = "s1", db_name: str = "mem.db", **kwargs: object
) -> tuple[MnemosyneMemoryProvider, Path]:
    db_path = tmp_path / db_name
    provider = MnemosyneMemoryProvider()
    provider.initialize(
        session_id,
        hermes_home=str(tmp_path / "hermes-home"),
        db_path=str(db_path),
        **kwargs,
    )
    return provider, db_path


def _call(provider: MnemosyneMemoryProvider, name: str, **arguments: object) -> dict:
    return json.loads(provider.handle_tool_call(name, arguments))  # type: ignore[arg-type]


def _load_spec_module(name: str):
    spec = importlib.util.spec_from_file_location(
        name,
        str(PROVIDER_DIR / "__init__.py"),
        submodule_search_locations=[str(PROVIDER_DIR)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


class _Collector:
    def __init__(self) -> None:
        self.providers: list[object] = []
        self.cli: list[dict] = []

    def register_memory_provider(self, provider: object) -> None:
        self.providers.append(provider)

    def register_cli_command(self, **kwargs: object) -> None:
        self.cli.append(dict(kwargs))


# --------------------------------------------------------------------------- #
# 1. Plugin loader + dependency hygiene
# --------------------------------------------------------------------------- #


def test_plugin_register_registers_one_available_provider_and_cli():
    module = _load_spec_module("_hermes_user_memory.mnemosyne_native_loader")
    ctx = _Collector()
    module.register(ctx)
    assert len(ctx.providers) == 1
    provider = ctx.providers[0]
    assert provider.name == "mnemosyne"
    assert provider.is_available() is True
    assert provider.unavailable_reason() == ""
    assert [entry["name"] for entry in ctx.cli] == ["mnemosyne"]
    assert callable(ctx.cli[0]["setup_fn"]) and callable(ctx.cli[0]["handler_fn"])

    second = _Collector()
    module.register_memory_provider(second)
    assert len(second.providers) == 1


def test_provider_tree_has_no_engine_or_heavy_dependencies():
    pyproject = (PROVIDER_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for forbidden in ("mnemosyne-memory", "fastembed", "sqlite-vec", "uvicorn"):
        assert forbidden not in pyproject
    assert "mnemosyne-lite" in pyproject
    plugin = (PROVIDER_DIR / "plugin.yaml").read_text(encoding="utf-8")
    assert "name: mnemosyne" in plugin
    for hook in ("on_pre_compress", "on_session_switch", "on_delegation"):
        assert hook in plugin
    for removed in (
        "VENDORED_FROM.json",
        "PATCHES.md",
        "CONTRACT_AUDIT.md",
        "LIVE_VERIFICATION.md",
        "UPSTREAM_METADATA.txt",
        "LICENSE.upstream",
    ):
        assert not (PROVIDER_ROOT / removed).exists()
    kept = sorted(path.name for path in PROVIDER_DIR.iterdir() if path.is_file())
    assert kept == ["__init__.py", "cli.py", "config.py", "plugin.yaml"]


def test_provider_imports_without_site_packages_and_finds_sibling_src():
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(PROVIDER_ROOT)!r})\n"
        "import hermes_memory_provider as p\n"
        "assert 'mnemosyne_lite' not in sys.modules\n"
        "assert p.MnemosyneMemoryProvider().is_available() is True\n"
        "print('ok')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-S", "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "ok" in completed.stdout


def test_provider_loads_from_symlinked_plugin_dir_without_site_packages(tmp_path: Path):
    link = tmp_path / "plugins" / "mnemosyne"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(PROVIDER_DIR, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable on this host")
    code = f"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location(
    "_hermes_user_memory.mnemosyne", {str(link / "__init__.py")!r},
    submodule_search_locations=[{str(link)!r}])
mod = importlib.util.module_from_spec(spec)
sys.modules["_hermes_user_memory.mnemosyne"] = mod
spec.loader.exec_module(mod)
assert mod.MnemosyneMemoryProvider().is_available() is True
print("ok")
"""
    completed = subprocess.run(
        [sys.executable, "-S", "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "ok" in completed.stdout


# --------------------------------------------------------------------------- #
# 2. Config and DB path precedence
# --------------------------------------------------------------------------- #


def test_db_path_precedence_and_profile_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "config.yaml"
    cfg.write_text(
        "memory:\n  mnemosyne:\n    db_path: "
        + str(tmp_path / "cfg.db")
        + "\n    profile_isolation: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MNEMOSYNE_DB_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("MNEMOSYNE_DATA_DIR", str(tmp_path / "data"))

    # 1. explicit kwarg > config db_path > env
    assert config.resolve_db_path(
        str(home), db_path=str(tmp_path / "kw.db"), profile="work"
    ) == str(tmp_path / "kw.db")
    assert config.resolve_db_path(str(home), profile="work") == str(tmp_path / "cfg.db")

    # 2. config without db_path: env var beats data dir
    cfg.write_text("memory:\n  mnemosyne:\n    profile_isolation: true\n", encoding="utf-8")
    assert config.resolve_db_path(str(home), profile="work") == str(tmp_path / "env.db")

    # 3. MNEMOSYNE_DATA_DIR + profile isolation
    monkeypatch.delenv("MNEMOSYNE_DB_PATH")
    assert config.resolve_db_path(str(home), profile="work") == str(
        tmp_path / "data" / "banks" / "work" / "mnemosyne.db"
    )
    assert config.resolve_db_path(str(home), profile="default") == str(
        tmp_path / "data" / "mnemosyne.db"
    )

    # 4. default under HERMES_HOME, with profile banks
    monkeypatch.delenv("MNEMOSYNE_DATA_DIR")
    assert config.resolve_db_path(str(home), profile="work") == str(
        home / "mnemosyne" / "data" / "banks" / "work" / "mnemosyne.db"
    )
    assert config.resolve_db_path(str(home), profile="default") == str(
        home / "mnemosyne" / "data" / "mnemosyne.db"
    )

    # db_path always wins over profile_isolation
    assert config.resolve_db_path(
        str(home), db_path=str(tmp_path / "explicit.db"), profile="work"
    ) == str(tmp_path / "explicit.db")


@pytest.mark.parametrize("profile", ["", "Work", "../escape", "a/b", "a" * 65, "work.space", " "])
def test_invalid_profile_names_are_rejected(tmp_path: Path, profile: str):
    with pytest.raises(ValueError):
        config.resolve_db_path(str(tmp_path), profile=profile, db_path=str(tmp_path / "x.db"))


def test_config_read_is_read_only_and_minimal_yaml_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "config.yaml"
    text = (
        "# comment\n"
        "memory:\n"
        "  mnemosyne:\n"
        "    default_scope: global  # inline\n"
        '    tools: ["mnemosyne_recall"]\n'
        "    profile_isolation: true\n"
        "    sync_roles:\n"
        "      - user\n"
        "      - delegation\n"
        "    prefetch_total_chars: 321\n"
        "    prefetch_identity_chars: 222\n"
    )
    cfg.write_text(text, encoding="utf-8")
    before = (cfg.read_bytes(), cfg.stat().st_mtime_ns)

    monkeypatch.setitem(sys.modules, "yaml", None)  # force the stdlib subset parser
    settings = config.load_settings(str(home))

    assert settings["default_scope"] == "global"
    assert settings["tools"] == ["mnemosyne_recall"]
    assert settings["profile_isolation"] is True
    assert settings["sync_roles"] == ["user", "delegation"]
    assert settings["prefetch_total_chars"] == 321
    assert settings["prefetch_identity_chars"] == 222
    assert (cfg.read_bytes(), cfg.stat().st_mtime_ns) == before
    assert sorted(path.name for path in home.iterdir()) == ["config.yaml"]


def test_resolve_never_creates_config_or_store(tmp_path: Path):
    home = tmp_path / "fresh-home"
    resolved = config.resolve_db_path(str(home))
    assert resolved == str(home / "mnemosyne" / "data" / "mnemosyne.db")
    assert not home.exists()


def test_malformed_config_fails_before_opening_database(tmp_path: Path):
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text("memory: []\n", encoding="utf-8")
    db_path = tmp_path / "never-created.db"
    with pytest.raises(ValueError):
        MnemosyneMemoryProvider().initialize("s1", hermes_home=str(home), db_path=str(db_path))
    assert not db_path.exists()


def test_skip_context_does_not_open_database(tmp_path: Path):
    db_path = tmp_path / "skipped.db"
    provider = MnemosyneMemoryProvider()
    provider.initialize(
        "s1",
        hermes_home=str(tmp_path / "hermes-home"),
        db_path=str(db_path),
        agent_context="cron",
    )
    assert provider._storage is None
    assert not db_path.exists()
    assert provider.prefetch("anything") == ""
    assert provider.system_prompt_block() == ""
    assert _call(provider, "mnemosyne_recall", query="anything")["ok"] is False
    provider.sync_turn("must not store", "nope")
    assert not db_path.exists()


# --------------------------------------------------------------------------- #
# 3. Tool exposure, round-trips, importance, cross-session privacy
# --------------------------------------------------------------------------- #


def test_tool_exposure_modes_and_validation(tmp_path: Path):
    provider, _ = _make_provider(tmp_path)
    assert [schema["name"] for schema in provider.get_tool_schemas()] == list(CORE_TOOLS)
    assert provider.has_tool("mnemosyne_get") is False
    block = provider.system_prompt_block()
    for name in CORE_TOOLS:
        assert name in block
    for name in EXTRA_TOOLS:
        assert name not in block
    provider.shutdown()

    provider, _ = _make_provider(tmp_path, db_name="all.db", tools=["*"])
    assert [schema["name"] for schema in provider.get_tool_schemas()] == list(ALL_TOOLS)
    assert provider.has_tool("mnemosyne_get") and provider.has_tool("mnemosyne_update")
    full_block = provider.system_prompt_block()
    for name in ALL_TOOLS:
        assert name in full_block
    provider.shutdown()

    provider, _ = _make_provider(tmp_path, db_name="none.db", tools=[])
    assert provider.get_tool_schemas() == []
    assert provider.has_tool("mnemosyne_recall") is False
    assert not any(name in provider.system_prompt_block() for name in ALL_TOOLS)
    response = _call(provider, "mnemosyne_recall", query="hello")
    assert response["ok"] is False and "Unknown Mnemosyne tool" in response["error"]
    provider.shutdown()

    provider, _ = _make_provider(tmp_path, db_name="subset.db", tools=["mnemosyne_recall"])
    assert [schema["name"] for schema in provider.get_tool_schemas()] == ["mnemosyne_recall"]
    provider.shutdown()

    for bad_tools in (["mnemosyne_nope"], ["*", "mnemosyne_recall"]):
        with pytest.raises(ValueError):
            MnemosyneMemoryProvider().initialize(
                "s1",
                hermes_home=str(tmp_path / "hermes-home"),
                db_path=str(tmp_path / "bad.db"),
                tools=bad_tools,
            )


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [(0.0, 0), (0.5, 5), (0.9, 9), (1.0, 10), (0, 0), (1, 1), (7, 7), (10, 10)],
    ids=lambda value: f"{type(value).__name__}-{value}",
)
def test_importance_accepts_0_10_ints_and_0_1_floats(
    tmp_path: Path, supplied: float, expected: int
) -> None:
    provider, _ = _make_provider(tmp_path, db_name=f"imp-{type(supplied).__name__}-{supplied}.db")
    response = _call(
        provider, "mnemosyne_remember", content="importance probe", importance=supplied
    )
    assert response["ok"] is True
    assert response["importance"] == expected
    provider.shutdown()


def test_tool_round_trips_filters_and_lifecycle(tmp_path: Path):
    provider, db_path = _make_provider(tmp_path, tools=["*"])

    identity = _call(
        provider,
        "mnemosyne_remember",
        content="User is Ada Lovelace",
        importance=0.95,
        kind="identity",
        scope="global",
        metadata={"origin": "test"},
    )
    assert identity["ok"] is True and identity["importance"] == 10
    fact = _call(
        provider,
        "mnemosyne_remember",
        content="The deploy window is Wednesday",
        importance=8,
        kind="fact",
        scope="session",
    )
    loop = _call(
        provider,
        "mnemosyne_remember",
        content="Open loop: finish the provider cutover",
        importance=7,
        kind="open_loop",
        scope="session",
    )
    summary = _call(
        provider,
        "mnemosyne_remember",
        content="Summary: the migration plan was reviewed",
        importance=6,
        kind="summary",
        scope="global",
    )
    assert identity["ok"] and fact["ok"] and loop["ok"] and summary["ok"]

    # recall: limit/top_k, kinds, scope/include_global
    assert _call(provider, "mnemosyne_recall", query="deploy window", limit=1)["count"] == 1
    assert _call(provider, "mnemosyne_recall", query="deploy window", top_k=5)["count"] == 1
    kinds = _call(provider, "mnemosyne_recall", query="migration", kinds=["summary"])
    assert [row["id"] for row in kinds["results"]] == [summary["memory_id"]]
    session_only = _call(provider, "mnemosyne_recall", query="Ada Lovelace", include_global=False)
    assert session_only["results"] == []
    global_only = _call(provider, "mnemosyne_recall", query="Ada Lovelace", scope="global")
    assert [row["id"] for row in global_only["results"]] == [identity["memory_id"]]

    # get / update / supersede
    fetched = _call(provider, "mnemosyne_get", memory_id=fact["memory_id"])
    assert (
        fetched["ok"] is True and fetched["memory"]["content"] == "The deploy window is Wednesday"
    )
    updated = _call(
        provider,
        "mnemosyne_update",
        memory_id=fact["memory_id"],
        content="The deploy window is Thursday",
        importance=0.9,
        metadata={"edited": True},
    )
    assert updated["ok"] is True
    assert updated["memory"]["content"] == "The deploy window is Thursday"
    assert updated["memory"]["importance"] == 9
    replacement = _call(
        provider,
        "mnemosyne_remember",
        content="The deploy window is Friday",
        supersedes=fact["memory_id"],
        importance=8,
    )
    assert replacement["ok"] is True
    recalled = _call(provider, "mnemosyne_recall", query="deploy window")
    assert [row["id"] for row in recalled["results"]] == [replacement["memory_id"]]

    # valid_until ISO and epoch, expired excluded unless requested
    expired = _call(
        provider,
        "mnemosyne_remember",
        content="Temporary badge code is 4411",
        valid_until="2020-01-01",
    )
    assert expired["ok"] is True
    assert _call(provider, "mnemosyne_recall", query="temporary badge code")["results"] == []
    with_expired = _call(
        provider,
        "mnemosyne_recall",
        query="temporary badge code",
        include_expired=True,
    )
    assert [row["id"] for row in with_expired["results"]] == [expired["memory_id"]]
    future = _call(
        provider,
        "mnemosyne_remember",
        content="Future badge code is 7788",
        valid_until="2099-01-01T00:00:00Z",
    )
    assert future["ok"] is True
    assert future["valid_until"] is not None and future["valid_until"] > 0
    epoch = _call(
        provider,
        "mnemosyne_remember",
        content="Epoch badged item 9900",
        valid_until=4102444800.0,
    )
    assert epoch["ok"] is True and epoch["valid_until"] == 4102444800.0

    # stats
    stats = _call(provider, "mnemosyne_stats")
    assert stats["ok"] is True
    assert Path(stats["db_path"]) == db_path
    assert stats["schema_version"] == 4
    assert stats["memory_count"] >= 6
    assert "diagnostics" in stats and "prefetch" in stats

    # forget
    assert _call(provider, "mnemosyne_forget", memory_id=loop["memory_id"])["ok"] is True
    assert _call(provider, "mnemosyne_get", memory_id=loop["memory_id"])["ok"] is False
    provider.shutdown()


def test_cross_session_privacy(tmp_path: Path):
    db_path = str(tmp_path / "shared.db")
    home = str(tmp_path / "hermes-home")
    owner = MnemosyneMemoryProvider()
    other = MnemosyneMemoryProvider()
    owner.initialize("session-a", hermes_home=home, db_path=db_path, tools=["*"])
    other.initialize("session-b", hermes_home=home, db_path=db_path, tools=["*"])

    private = _call(owner, "mnemosyne_remember", content="private note alpha", scope="session")
    global_row = _call(owner, "mnemosyne_remember", content="global note alpha", scope="global")
    assert private["ok"] and global_row["ok"]

    other_recall = _call(other, "mnemosyne_recall", query="note alpha")
    contents = [row["content"] for row in other_recall["results"]]
    assert "private note alpha" not in contents
    assert "global note alpha" in contents

    assert _call(other, "mnemosyne_get", memory_id=private["memory_id"])["ok"] is False
    assert (
        _call(
            other,
            "mnemosyne_update",
            memory_id=private["memory_id"],
            content="hijacked",
        )["ok"]
        is False
    )
    assert _call(other, "mnemosyne_forget", memory_id=private["memory_id"])["ok"] is False

    fetched = _call(owner, "mnemosyne_get", memory_id=private["memory_id"])
    assert fetched["ok"] is True and fetched["memory"]["content"] == "private note alpha"
    assert _call(owner, "mnemosyne_forget", memory_id=private["memory_id"])["ok"] is True
    owner.shutdown()
    other.shutdown()


def test_tool_errors_are_explicit_json(tmp_path: Path):
    provider, _ = _make_provider(tmp_path)
    cases = [
        ("mnemosyne_remember", {"content": "   "}),
        ("mnemosyne_remember", {"content": "x", "importance": 11}),
        ("mnemosyne_remember", {"content": "x", "kind": "bogus"}),
        ("mnemosyne_remember", {"content": "x", "scope": "bogus"}),
        ("mnemosyne_remember", {"content": "x", "supersedes": "missing-id"}),
        ("mnemosyne_recall", {"query": ""}),
        ("mnemosyne_forget", {"memory_id": "missing"}),
        ("mnemosyne_nope", {}),
    ]
    for name, arguments in cases:
        payload = json.loads(provider.handle_tool_call(name, arguments))
        assert payload["ok"] is False, (name, arguments, payload)
        assert isinstance(payload["error"], str) and payload["error"]
    provider.shutdown()

    uninitialized = MnemosyneMemoryProvider()
    payload = json.loads(uninitialized.handle_tool_call("mnemosyne_recall", {"query": "x"}))
    assert payload["ok"] is False
    assert "unavailable" in payload["error"].lower() or "Unknown" in payload["error"]


# --------------------------------------------------------------------------- #
# 4. Bounded prefetch, zero writes, diagnostics
# --------------------------------------------------------------------------- #


def test_prefetch_sections_priority_and_raw_tool_exclusion(tmp_path: Path):
    provider, _ = _make_provider(tmp_path, sync_roles=["user", "tool"])
    _call(
        provider,
        "mnemosyne_remember",
        content="User is Ada Lovelace",
        kind="identity",
        scope="global",
    )
    _call(
        provider,
        "mnemosyne_remember",
        content="Open loop: finish the billing migration",
        kind="open_loop",
        scope="session",
    )
    _call(
        provider,
        "mnemosyne_remember",
        content="The billing service uses SQLite",
        kind="fact",
        scope="session",
    )
    provider.sync_turn(
        "Please check the billing SQLite work",
        None,
        messages=[{"role": "tool", "name": "bash", "content": "RAW TOOL OUTPUT marker"}],
    )

    context = provider.prefetch("billing SQLite")
    positions = [
        context.index("## Identity"),
        context.index("## Open Loops"),
        context.index("## Relevant Memories"),
        context.index("## Recent Context"),
    ]
    assert positions == sorted(positions)
    assert "User is Ada Lovelace" in context
    assert "The billing service uses SQLite" in context
    assert "RAW TOOL OUTPUT marker" not in context
    assert "```" not in context
    provider.shutdown()

    # Opt-in raw tool capture surfaces the capture in recent context.
    raw_provider, _ = _make_provider(
        tmp_path,
        db_name="raw.db",
        sync_roles=["user", "tool"],
        include_raw_tool_capture=True,
    )
    raw_provider.sync_turn(
        "normal turn",
        None,
        messages=[{"role": "tool", "name": "bash", "content": "RAW TOOL OUTPUT marker"}],
    )
    raw_context = raw_provider.prefetch("RAW TOOL OUTPUT marker")
    assert "RAW TOOL OUTPUT marker" in raw_context
    raw_provider.shutdown()


def test_prefetch_is_read_only_bounded_and_pii_free(tmp_path: Path):
    provider, db_path = _make_provider(tmp_path, prefetch_total_chars=120)
    _call(
        provider,
        "mnemosyne_remember",
        content="User is Ada Lovelace",
        kind="identity",
        scope="global",
    )
    _call(
        provider,
        "mnemosyne_remember",
        content="Sensitive alpha detail " * 20,
        kind="fact",
        scope="session",
    )
    before_bytes = db_path.read_bytes()
    before_count = provider._storage.count()
    assert provider.recall_status() is None

    context = provider.prefetch("Sensitive alpha detail")
    assert 0 < len(context) <= 120
    assert "… [truncated]" in context
    assert "User is Ada Lovelace" in context
    assert db_path.read_bytes() == before_bytes
    assert provider._storage.count() == before_count

    diagnostics = provider.get_prefetch_diagnostics()
    assert set(diagnostics) == {"calls", "returned_chars", "truncated", "last_ms", "errors"}
    assert diagnostics["calls"] == 1
    assert diagnostics["returned_chars"] == len(context)
    assert diagnostics["truncated"] is True
    assert diagnostics["errors"] == 0
    assert diagnostics["last_ms"] >= 0.0
    assert "Sensitive alpha detail" not in json.dumps(diagnostics)
    assert "Ada Lovelace" not in json.dumps(diagnostics)

    status = provider.recall_status()
    assert isinstance(status, str) and status and "Mnemosyne" in status
    provider.shutdown()


def test_prefetch_default_and_env_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    provider, _ = _make_provider(tmp_path, db_name="default.db")
    _call(
        provider,
        "mnemosyne_remember",
        content="huge memory " * 1000,
        kind="fact",
    )
    context = provider.prefetch("huge memory")
    assert 0 < len(context) <= 8000
    assert "… [truncated]" in context
    provider.shutdown()

    monkeypatch.setenv("MNEMOSYNE_PREFETCH_TOTAL_CHARS", "64")
    env_provider, _ = _make_provider(tmp_path, db_name="env.db")
    _call(env_provider, "mnemosyne_remember", content="huge memory " * 100, kind="fact")
    env_context = env_provider.prefetch("huge memory")
    assert 0 < len(env_context) <= 64
    assert env_provider.get_prefetch_diagnostics()["truncated"] is True
    env_provider.shutdown()


def test_prefetch_identity_budget_leaves_room_for_other_sections(tmp_path: Path):
    provider, _ = _make_provider(tmp_path, prefetch_identity_chars=30)
    for i in range(6):
        _call(
            provider,
            "mnemosyne_remember",
            content=f"identity filler {i} " + "x" * 40,
            kind="identity",
            scope="global",
            importance=1,
        )
    _call(
        provider,
        "mnemosyne_remember",
        content="Pinned identity fact",
        kind="identity",
        scope="global",
        importance=10,
    )
    _call(
        provider,
        "mnemosyne_remember",
        content="The billing service uses SQLite",
        kind="fact",
        scope="global",
    )

    context = provider.prefetch("billing SQLite")
    assert "Pinned identity fact" in context
    assert "identity filler" not in context
    assert "## Relevant Memories" in context
    assert "The billing service uses SQLite" in context
    provider.shutdown()


def test_prefetch_empty_store_reports_no_status(tmp_path: Path):
    provider, _ = _make_provider(tmp_path)
    assert provider.prefetch("nothing here") == ""
    assert provider.recall_status() is None
    diagnostics = provider.get_prefetch_diagnostics()
    assert diagnostics["calls"] == 1 and diagnostics["returned_chars"] == 0
    assert diagnostics["errors"] == 0
    provider.shutdown()


def test_prefetch_error_is_counted_and_pii_free(tmp_path: Path, monkeypatch):
    provider, _ = _make_provider(tmp_path)
    _call(provider, "mnemosyne_remember", content="User is Ada", kind="identity", scope="global")

    def boom(*_args, **_kwargs):
        raise RuntimeError("store broke on private text")

    monkeypatch.setattr(provider._storage, "prefetch_context", boom)
    assert provider.prefetch("private text") == ""
    assert provider.recall_status() is None
    diagnostics = provider.get_prefetch_diagnostics()
    assert diagnostics["calls"] == 1 and diagnostics["errors"] == 1
    assert diagnostics["returned_chars"] == 0 and diagnostics["truncated"] is False
    assert "private text" not in json.dumps(diagnostics)
    provider.shutdown()


# --------------------------------------------------------------------------- #
# 5. sync_turn
# --------------------------------------------------------------------------- #


def test_sync_turn_user_only_default_skip_dedup_redaction_and_ignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    provider, _ = _make_provider(tmp_path, ignore_patterns=["^secret", "password"])
    provider.sync_turn("normal question", "assistant answer")
    provider.sync_turn("normal question", "assistant answer")
    rows = provider._storage.list_memories(limit=10)
    assert len(rows) == 1
    assert rows[0]["content"] == "normal question"
    assert "assistant answer" not in [row["content"] for row in rows]

    provider.sync_turn("secret project code", "answer")
    provider.sync_turn("my password is hunter2", "answer")
    assert provider._storage.count() == 1

    provider.sync_turn("please sync api_key=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", "ok")
    rows = provider._storage.list_memories(limit=10)
    contents = [row["content"] for row in rows]
    assert any("[REDACTED]" in text for text in contents)
    assert all("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" not in text for text in contents)

    # Skip context via argument and via config.
    count_before = provider._storage.count()
    provider.sync_turn("skipped message", "answer", agent_context="cron")
    assert provider._storage.count() == count_before
    provider.shutdown()

    provider, _ = _make_provider(
        tmp_path,
        db_name="roles.db",
        sync_roles=["user", "assistant"],
        skip_contexts=[],
    )
    provider.sync_turn("question", "answer", agent_context="cron")
    assert provider._storage.count() == 2
    provider.shutdown()

    with pytest.raises(ValueError, match="invalid ignore_patterns"):
        MnemosyneMemoryProvider().initialize(
            "s1",
            hermes_home=str(tmp_path / "hermes-home"),
            db_path=str(tmp_path / "bad-regex.db"),
            ignore_patterns=["["],
        )


# --------------------------------------------------------------------------- #
# 6. on_memory_write mirrors
# --------------------------------------------------------------------------- #


def test_on_memory_write_add_replace_remove_only_owned(tmp_path: Path):
    provider, _ = _make_provider(tmp_path, tools=["*"])
    # New signature: (action, content, *, metadata=...)
    provider.on_memory_write("add", "fact one", metadata={"target": "memory"})
    assert provider._storage.count() == 1
    provider.on_memory_write(
        "replace",
        "fact two",
        metadata={"target": "memory", "previous_content": "fact one"},
    )
    rows = provider._storage.list_memories(limit=10)
    assert [row["content"] for row in rows] == ["[HERMES NATIVE MEMORY] fact two"]
    provider.on_memory_write(
        "remove",
        "",
        metadata={"target": "memory", "previous_content": "fact two"},
    )
    assert provider._storage.count() == 0

    # Legacy positional form: (action, target, content, metadata)
    provider.on_memory_write("add", "user", "old profile fact", {"session_id": "hs-1"})
    provider.on_memory_write(
        "replace",
        "user",
        "new profile fact",
        {"session_id": "hs-1", "previous_content": "old profile fact"},
    )
    rows = provider._storage.list_memories(limit=10)
    assert [row["content"] for row in rows] == ["[HERMES NATIVE USER] new profile fact"]

    # A same-text mirror in a different transcript session must not be retired.
    provider.on_memory_write(
        "remove",
        "user",
        "",
        {"session_id": "hs-2", "previous_content": "new profile fact"},
    )
    assert provider._storage.count() == 1

    # An unowned ordinary memory with the same text must never be touched.
    stored = _call(
        provider,
        "mnemosyne_remember",
        content="new profile fact",
        scope="session",
    )
    assert stored["ok"] is True
    provider.on_memory_write(
        "remove",
        "user",
        "",
        {"session_id": "hs-1", "previous_content": "new profile fact"},
    )
    remaining = [row["content"] for row in provider._storage.list_memories(limit=10)]
    assert remaining == ["new profile fact"]
    provider.shutdown()


def test_on_memory_write_entry_id_retires_exact_mirror_across_sessions(tmp_path: Path):
    provider, _ = _make_provider(tmp_path)
    provider.on_memory_write(
        "add", "profile fact", metadata={"entry_id": "entry-42", "target": "user"}
    )
    provider.on_memory_write(
        "replace",
        "corrected profile fact",
        metadata={"entry_id": "entry-42", "target": "user"},
    )
    rows = provider._storage.list_memories(limit=10)
    assert [row["content"] for row in rows] == ["[HERMES NATIVE USER] corrected profile fact"]

    provider.on_memory_write(
        "remove",
        "",
        metadata={"entry_id": "entry-42", "session_id": "other-transcript"},
    )
    assert provider._storage.count() == 0
    provider.shutdown()


def test_on_memory_write_retires_mirror_older_than_1000_ordinary_rows(tmp_path: Path):
    provider, _ = _make_provider(tmp_path)
    provider.on_memory_write(
        "add", "old fact", metadata={"target": "memory", "entry_id": "entry-old"}
    )
    conn = provider._storage._conn()
    conn.executemany(
        "INSERT INTO memories "
        "(id, content, namespace, importance, context, created_at, kind, scope, session_id, source) "
        "VALUES (?, ?, ?, 5, NULL, ?, 'fact', 'session', ?, 'user')",
        [
            (f"filler-{i}", f"ordinary {i}", "default", 9_000_000_000.0 + i, "s1")
            for i in range(1050)
        ],
    )
    conn.commit()
    provider.on_memory_write("remove", "", metadata={"target": "memory", "entry_id": "entry-old"})
    assert provider._storage.count() == 1050
    provider.shutdown()


# --------------------------------------------------------------------------- #
# 7. Config read surfaces and lifecycle
# --------------------------------------------------------------------------- #


def test_backup_paths_and_identity_signature_are_read_only(tmp_path: Path):
    home = tmp_path / "hermes-home"
    home.mkdir()
    cfg = home / "config.yaml"
    cfg.write_text(
        "memory:\n  mnemosyne:\n    db_path: " + str(tmp_path / "external" / "store.db") + "\n",
        encoding="utf-8",
    )
    provider = MnemosyneMemoryProvider()
    assert provider.backup_paths() == [str(tmp_path / "external" / "store.db")]
    assert not (tmp_path / "external").exists()
    assert provider._storage is None

    first = provider.identity_signature()
    assert isinstance(first, str)
    assert "store.db" in first
    assert provider.identity_signature() == first

    cfg.write_text(
        "memory:\n  mnemosyne:\n    db_path: "
        + str(tmp_path / "external" / "other.db")
        + '\n    tools: ["mnemosyne_recall"]\n',
        encoding="utf-8",
    )
    second = provider.identity_signature()
    assert second != first and "other.db" in second
    assert not (tmp_path / "external").exists()
    assert not (home / "mnemosyne").exists()


def test_on_session_switch_pre_compress_session_end_and_shutdown(tmp_path: Path):
    provider, _ = _make_provider(tmp_path)
    stored = _call(provider, "mnemosyne_remember", content="session one secret", scope="session")
    assert stored["ok"] is True
    assert provider.prefetch("session one secret")
    assert provider.recall_status() is not None

    provider.on_session_switch("s2", reset=True)
    assert provider._session_id == "s2"
    assert provider.recall_status() is None
    assert _call(provider, "mnemosyne_recall", query="session one secret")["results"] == []
    assert _call(provider, "mnemosyne_get", memory_id=stored["memory_id"])["ok"] is False

    excerpt = provider.on_pre_compress(
        [
            {"role": "system", "content": "ignored"},
            {"role": "user", "content": "remember this"},
            {"role": "assistant", "content": "noted"},
        ]
    )
    assert "remember this" in excerpt and "noted" in excerpt
    assert provider.on_session_end([{"role": "user", "content": "bye"}]) is None
    assert provider.queue_prefetch("warm") is None

    provider.shutdown()
    provider.shutdown()
    assert provider._storage is None
    closed = _call(provider, "mnemosyne_recall", query="session one secret")
    assert closed["ok"] is False


def test_on_delegation_is_opt_in_and_bounded(tmp_path: Path):
    provider, _ = _make_provider(tmp_path)
    provider.on_delegation("task alpha", "result alpha", child_session_id="child-1")
    assert provider._storage.count() == 0
    provider.shutdown()

    provider, _ = _make_provider(
        tmp_path, db_name="delegation.db", sync_roles=["user", "delegation"]
    )
    provider.on_delegation("task " + "t" * 5000, "result " + "r" * 5000, child_session_id="child-1")
    rows = provider._storage.list_memories(limit=10)
    assert len(rows) == 1
    assert "task " in rows[0]["content"] and "result " in rows[0]["content"]
    assert len(rows[0]["content"]) <= 4096
    assert "child-1" in (rows[0]["metadata_json"] or "")
    provider.shutdown()


def test_reinitialization_resets_state(tmp_path: Path):
    provider = MnemosyneMemoryProvider()
    provider.initialize(
        "s1",
        hermes_home=str(tmp_path / "hermes-home"),
        db_path=str(tmp_path / "one.db"),
        tools=["*"],
    )
    assert _call(provider, "mnemosyne_remember", content="first store")["ok"] is True
    assert provider.prefetch("first")
    assert provider.get_prefetch_diagnostics()["calls"] == 1
    assert provider.has_tool("mnemosyne_get")

    provider.initialize(
        "s2",
        hermes_home=str(tmp_path / "hermes-home"),
        db_path=str(tmp_path / "two.db"),
        tools=[],
    )
    assert provider._session_id == "s2"
    assert provider.get_prefetch_diagnostics()["calls"] == 0
    assert provider.get_tool_schemas() == []
    assert provider.has_tool("mnemosyne_get") is False
    provider.shutdown()


# --------------------------------------------------------------------------- #
# 8. Native CLI
# --------------------------------------------------------------------------- #


def _cli(argv: list[str]) -> tuple[int, str, str]:
    parser = argparse.ArgumentParser()
    provider_cli.register_cli(parser)
    args = parser.parse_args(argv)
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = provider_cli.mnemosyne_command(args)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    return int(code or 0), out.getvalue(), err.getvalue()


def test_cli_doctor_fresh_missing_is_read_only_exit_zero(tmp_path: Path):
    home = tmp_path / "hermes-home"
    db_path = home / "mnemosyne" / "data" / "mnemosyne.db"
    code, out, err = _cli(["doctor", "--no-fix", "--format", "json"])
    assert (code, err) == (0, ""), (code, out, err)
    payload = json.loads(out)
    assert payload["state"] == "missing" and payload["exit_code"] == 0
    assert payload["writable"] is True
    assert payload["db_path"] == str(db_path)
    assert payload["provider_package"] == str(PROVIDER_DIR)
    assert not db_path.exists() and not db_path.parent.exists()
    assert not (home / "config.yaml").exists()

    code, out, _ = _cli(["doctor", "--no-fix"])
    assert code == 0
    assert str(db_path) in out and "missing" in out
    assert str(PROVIDER_DIR) in out


def test_cli_doctor_current_legacy_foreign_and_not_sqlite(tmp_path: Path):
    from mnemosyne_lite.storage import PythonMemoryStorage

    db_path = tmp_path / "hermes-home" / "mnemosyne" / "data" / "mnemosyne.db"
    db_path.parent.mkdir(parents=True)
    storage = PythonMemoryStorage(str(db_path))
    storage.remember("hello world", "default", 5)
    storage.close()

    code, out, _ = _cli(["doctor", "--no-fix", "--format", "json"])
    assert code == 0
    assert json.loads(out)["state"] == "current"

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    legacy_before = db_path.read_bytes()
    code, out, _ = _cli(["doctor", "--no-fix", "--format", "json"])
    assert code == 1
    assert json.loads(out)["state"] == "legacy"
    assert db_path.read_bytes() == legacy_before

    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    conn.commit()
    conn.close()
    foreign_before = foreign.read_bytes()
    code, out, _ = _cli(["doctor", "--no-fix", "--format", "json", "--db-path", str(foreign)])
    assert code == 2
    assert json.loads(out)["state"] == "foreign"
    assert foreign.read_bytes() == foreign_before

    not_sqlite = tmp_path / "notes.txt"
    not_sqlite.write_text("not a database\n", encoding="utf-8")
    not_sqlite_before = not_sqlite.read_bytes()
    code, out, _ = _cli(["doctor", "--no-fix", "--db-path", str(not_sqlite)])
    assert code == 2
    assert "not-sqlite" in out
    assert not_sqlite.read_bytes() == not_sqlite_before


def test_cli_stats_recall_inspect_and_backup(tmp_path: Path):
    provider, db_path = _make_provider(tmp_path, tools=["*"])
    stored = _call(
        provider,
        "mnemosyne_remember",
        content="The CLI can recall this sentence",
        kind="fact",
        scope="global",
    )
    provider.shutdown()

    db_arg = str(db_path)
    code, out, _ = _cli(["stats", "--format", "json", "--db-path", db_arg])
    assert code == 0
    stats = json.loads(out)
    assert stats["ok"] is True and stats["memory_count"] == 1 and stats["schema_version"] == 4
    assert stats["db_path"] == db_arg

    code, out, _ = _cli(
        ["recall", "sentence", "--limit", "5", "--format", "json", "--db-path", db_arg]
    )
    assert code == 0
    recalled = json.loads(out)
    assert recalled["count"] == 1 and "sentence" in recalled["results"][0]["content"]

    code, out, _ = _cli(["recall", "sentence", "--format", "cards", "--db-path", db_arg])
    assert code == 0 and "mnemosyne-lite recall" in out and "sentence" in out

    code, out, _ = _cli(["recall", "sentence", "--db-path", db_arg])
    assert code == 0 and "sentence" in out

    code, out, _ = _cli(
        ["inspect", "--id", stored["memory_id"], "--format", "json", "--db-path", db_arg]
    )
    assert code == 0
    inspected = json.loads(out)
    assert inspected["ok"] is True and inspected["id"] == stored["memory_id"]
    assert inspected["content"] == "The CLI can recall this sentence"

    backup_path = tmp_path / "backup.db"
    code, out, _ = _cli(["backup", "--output", str(backup_path), "--db-path", db_arg])
    assert code == 0 and backup_path.is_file()
    assert json.loads(out)["ok"] is True
    conn = sqlite3.connect(backup_path)
    row = conn.execute("SELECT content FROM memories").fetchone()
    conn.close()
    assert row is not None and "sentence" in row[0]

    # Missing stores are refused, never fabricated by read commands.
    missing = str(tmp_path / "missing" / "store.db")
    code, _out, err = _cli(["stats", "--db-path", missing])
    assert code == 1 and "no Mnemosyne database" in err
    assert not Path(missing).exists()


def _make_beam_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE working_memory ("
        "id TEXT PRIMARY KEY, content TEXT, source TEXT, timestamp TEXT, "
        "session_id TEXT, importance REAL, metadata_json TEXT, valid_until TEXT, "
        "superseded_by TEXT, scope TEXT, recall_count INTEGER, last_recalled TEXT)"
    )
    conn.execute(
        "INSERT INTO working_memory "
        "(id, content, source, timestamp, session_id, importance, scope) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "wm-1",
            "Migrated legacy fact.",
            "identity",
            "2026-01-02T03:04:05",
            "legacy-session",
            0.9,
            "global",
        ),
    )
    conn.commit()
    conn.close()
    return path


def test_cli_migrate_from_beam_end_to_end(tmp_path: Path):
    source = _make_beam_db(tmp_path / "legacy-beam.db")
    source_before = source.read_bytes()
    target = tmp_path / "hermes-home" / "mnemosyne" / "data" / "mnemosyne.db"

    code, out, _ = _cli(
        ["migrate-from-beam", "--source", str(source), "--dry-run", "--format", "json"]
    )
    assert code == 0
    dry = json.loads(out)
    assert dry["ok"] is True and dry["dry_run"] is True and dry["would_migrate"] == 1
    assert dry["migrated"] == 0 and dry["target_db_path"] == str(target)
    assert not target.exists()

    code, out, _ = _cli(["migrate-from-beam", "--source", str(source), "--format", "json"])
    assert code == 0
    migrated = json.loads(out)
    assert migrated["ok"] is True and migrated["migrated"] == 1
    assert migrated["skipped_duplicates"] == 0
    assert source.read_bytes() == source_before
    assert target.is_file()

    code, out, _ = _cli(["stats", "--format", "json"])
    assert code == 0 and json.loads(out)["memory_count"] == 1
    code, out, _ = _cli(["recall", "Migrated legacy fact", "--format", "json"])
    assert code == 0
    results = json.loads(out)["results"]
    assert [row["content"] for row in results] == ["Migrated legacy fact."]

    code, out, _ = _cli(["migrate-from-beam", "--source", str(source), "--format", "json"])
    assert code == 0
    again = json.loads(out)
    assert again["migrated"] == 0 and again["skipped_duplicates"] == 1


def test_cli_doctor_registers_through_plugin_ctx(tmp_path: Path):
    module = _load_spec_module("_hermes_user_memory.mnemosyne_cli_ctx")
    ctx = _Collector()
    module.register(ctx)
    assert len(ctx.cli) == 1
    parser = argparse.ArgumentParser()
    entry = ctx.cli[0]
    entry["setup_fn"](parser)
    args = parser.parse_args(["doctor", "--no-fix", "--format", "json"])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = entry["handler_fn"](args)
    assert code == 0
    assert json.loads(out.getvalue())["state"] == "missing"
