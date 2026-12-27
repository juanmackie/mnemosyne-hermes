"""Exercise the lean installer in an isolated repo with no package or DB writes.

Only the package installation, Hermes CLI and interpreter are fixtures; the real
install.sh runs through planning, plugin deployment, config selection, doctor
verification, cron registration and uninstall.
"""

import os
import pathlib
import shutil
import sys
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _bash():
    candidates = [shutil.which("bash")]
    if os.name == "nt":
        candidates.insert(0, "C:/Program Files/Git/bin/bash.exe")
    for candidate in candidates:
        if candidate and pathlib.Path(candidate).is_file():
            probe = subprocess_probe(candidate)
            if probe:
                return candidate
    pytest.skip("installer regression needs Bash with coreutils")


def subprocess_probe(bash):
    import subprocess

    return (
        subprocess.run(
            [bash, "-c", "command -v dirname && command -v cp"], capture_output=True, timeout=10
        ).returncode
        == 0
    )


def _write_exec(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


@pytest.fixture
def installer(tmp_path):
    import subprocess

    bash = _bash()
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copyfile(ROOT / "install.sh", repo / "install.sh")
    shutil.copytree(
        ROOT / "integrations" / "hermes-provider" / "hermes_memory_provider",
        repo / "integrations" / "hermes-provider" / "hermes_memory_provider",
    )
    crons_log = tmp_path / "crons.log"
    _write_exec(
        repo / "scripts/maintenance/install-crons.sh",
        f'printf "%s\\n" "$*" >> "{crons_log.as_posix()}"\n',
    )
    dist_dir = tmp_path / "dist-info"
    for dist in ("mnemosyne_hermes_provider-0.1.0.dist-info", "mnemosyne_lite-3.1.0.dist-info"):
        (dist_dir / dist).mkdir(parents=True)
        name = "mnemosyne-hermes-provider" if "hermes" in dist else "mnemosyne-lite"
        (dist_dir / dist / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 3.1.0\n", encoding="utf-8", newline="\n"
        )
    commands = tmp_path / "commands"
    install_log = tmp_path / "uv.log"
    _write_exec(
        commands / "uv",
        'printf "%s\\n" "$*" >> "$TEST_UV_LOG"\n'
        'if [[ "${1:-} ${2:-}" == "pip uninstall" ]]; then\n'
        '  for arg in "$@"; do pkg="$arg"; done\n'
        '  for dir in "$TEST_DIST_DIR"/*.dist-info; do\n'
        '    [[ -d "$dir" ]] || continue\n'
        '    if grep -q "^Name: $pkg$" "$dir/METADATA"; then rm -rf "$dir"; fi\n'
        "  done\n"
        "fi\n"
        "exit 0\n",
    )
    venv = tmp_path / "venv"
    shutil.copytree(ROOT / "src" / "mnemosyne_lite", tmp_path / "src" / "mnemosyne_lite")
    # Model installed packages only. Source discovery must survive a stripped PYTHONPATH.
    _write_exec(
        venv / "bin/python",
        'export PYTHONPATH="$TEST_PREFIX"\nexec "$TEST_PYTHON" -S "$@"\n',
    )
    (venv / "pyvenv.cfg").write_text("home = fixture\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text("memory:\n  provider: local\n", encoding="utf-8")
    hermes_log = tmp_path / "hermes.log"
    doctor_fail = tmp_path / "doctor.fail"
    hermes_body = (
        'printf "%s\\n" "$*" >> "$TEST_HERMES_LOG"\n'
        'if [[ "${1:-} ${2:-} ${3:-}" == "config set memory.provider" ]]; then\n'
        '  mkdir -p "$HERMES_HOME"; printf "memory:\\n  provider: %s\\n" "$4" > "$HERMES_HOME/config.yaml"\n'
        "fi\n"
        'if [[ "${1:-} ${2:-}" == "mnemosyne doctor" && -f "$TEST_DOCTOR_FAIL" ]]; then exit 9; fi\n'
        "exit 0\n"
    )
    _write_exec(venv / "bin/hermes", hermes_body)
    env = os.environ.copy()
    for name in (
        "MNEMOSYNE_DB_PATH",
        "MNEMOSYNE_DATA_DIR",
        "HERMES_VENV",
        "HERMES_HOME",
        "PYTHONPATH",
    ):
        env.pop(name, None)
    env.update(
        TEST_PREFIX=f"{dist_dir}{os.pathsep}{tmp_path / 'src'}",
        TEST_PYTHON=sys.executable.replace("\\", "/"),
        TEST_DIST_DIR=dist_dir.as_posix(),
        TEST_UV_LOG=install_log.as_posix(),
        TEST_HERMES_LOG=hermes_log.as_posix(),
        TEST_DOCTOR_FAIL=doctor_fail.as_posix(),
        PATH=f"{commands.as_posix()}{os.pathsep}{env['PATH']}",
    )
    can_link = True
    if os.name == "nt":
        env["MSYS"] = "winsymlinks:nativestrict"
        probe = tmp_path / "link-probe"
        subprocess.run([bash, "-c", "ln -s repo link-probe"], cwd=tmp_path, env=env, timeout=10)
        can_link = probe.is_symlink()
    db_path = home / "memory.db"

    def run(*args, extra_env=None):
        return subprocess.run(
            [
                bash,
                (repo / "install.sh").as_posix(),
                "--venv",
                venv.as_posix(),
                "--hermes-home",
                home.as_posix(),
                "--db-path",
                db_path.as_posix(),
                *args,
            ],
            env={**env, **(extra_env or {})},
            capture_output=True,
            text=True,
            timeout=60,
        )

    return SimpleNamespace(
        run=run,
        can_link=can_link,
        shell_repo=subprocess.check_output([bash, "-c", "pwd"], cwd=repo, text=True).strip(),
        venv=venv,
        home=home,
        config=config,
        db_path=db_path,
        install_log=install_log,
        hermes_log=hermes_log,
        crons_log=crons_log,
        doctor_fail=doctor_fail,
        provider_src=repo / "integrations/hermes-provider/hermes_memory_provider",
        plugin=home / "plugins" / "mnemosyne",
    )


def test_help_lists_contract_flags(installer):
    result = installer.run("--help")
    assert result.returncode == 0, result.stderr
    for flag in (
        "--dry-run",
        "--yes",
        "--copy",
        "--venv",
        "--python",
        "--hermes-home",
        "--db-path",
        "--uninstall",
        "--purge",
        "--no-crons",
    ):
        assert flag in result.stdout


def test_dry_run_plans_without_writing(installer):
    before = installer.config.read_bytes()
    result = installer.run("--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Hermes provider install plan" in result.stdout
    assert installer.db_path.as_posix() in result.stdout
    assert "daily backup job" in result.stdout
    assert installer.config.read_bytes() == before
    assert not installer.plugin.exists()
    assert not installer.install_log.exists()
    assert not installer.crons_log.exists()
    assert not installer.db_path.exists()


def test_symlink_install_installs_packages_and_selects_provider(installer):
    result = installer.run("--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert installer.plugin.is_symlink() == installer.can_link
    if installer.can_link:
        assert installer.plugin.resolve() == installer.provider_src.resolve()
    else:
        assert (installer.plugin / "__init__.py").is_file()
        assert "copied " in result.stdout
    uv_args = installer.install_log.read_text(encoding="utf-8")
    assert "pip install" in uv_args and "-e" in uv_args
    assert installer.shell_repo in uv_args
    assert f"{installer.shell_repo}/integrations/hermes-provider" in uv_args
    assert "mnemosyne-memory" not in uv_args and "3.15.1" not in uv_args
    hermes_calls = installer.hermes_log.read_text(encoding="utf-8")
    assert "config set memory.provider mnemosyne" in hermes_calls
    assert "mnemosyne doctor --no-fix" in hermes_calls
    assert "provider: mnemosyne" in installer.config.read_text(encoding="utf-8")
    assert installer.crons_log.read_text(encoding="utf-8").count("\n") == 1
    assert "provider registered: mnemosyne (available)" in result.stdout
    assert not installer.db_path.exists()


def test_copy_install_is_a_directory_and_no_crons_skips_jobs(installer):
    result = installer.run("--yes", "--copy", "--no-crons")
    assert result.returncode == 0, result.stdout + result.stderr
    assert installer.plugin.is_dir() and not installer.plugin.is_symlink()
    assert (installer.plugin / "__init__.py").is_file()
    assert not (installer.plugin / "PROVENANCE.json").exists()
    assert not installer.crons_log.exists()
    assert "skipped (--no-crons)" in result.stdout


def test_existing_config_without_hermes_cli_refuses_before_mutation(installer):
    before = installer.config.read_bytes()
    installer.venv.joinpath("bin/hermes").unlink()
    result = installer.run("--yes")
    assert result.returncode != 0
    assert "no Hermes CLI found" in result.stderr
    assert installer.config.read_bytes() == before
    assert not installer.plugin.exists()
    assert not installer.install_log.exists()
    assert not installer.db_path.exists()


def test_missing_venv_python_fails_loudly(installer):
    result = installer.run("--dry-run", "--venv", (installer.home / "absent").as_posix())
    assert result.returncode != 0
    assert "has no python" in result.stderr or "could not find the Hermes venv" in result.stderr


def test_failed_doctor_restores_previous_provider(installer):
    first = installer.run("--yes", "--copy", "--no-crons")
    assert first.returncode == 0, first.stdout + first.stderr
    marker = installer.plugin / "marker.txt"
    marker.write_text("previous copy", encoding="utf-8")
    installer.doctor_fail.write_text("fail", encoding="utf-8")
    second = installer.run("--yes", "--copy", "--no-crons")
    assert second.returncode != 0
    assert "doctor --no-fix failed" in second.stderr
    assert marker.read_text(encoding="utf-8") == "previous copy"


def test_uninstall_keeps_db_and_purge_removes_it(installer):
    installed = installer.run("--yes", "--copy", "--no-crons")
    assert installed.returncode == 0, installed.stdout + installed.stderr
    db = installer.home / "mnemosyne" / "data" / "mnemosyne.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"sentinel memory")
    custom = installer.db_path
    custom.write_bytes(b"sentinel custom memory")

    kept = installer.run("--uninstall", "--yes")
    assert kept.returncode == 0, kept.stdout + kept.stderr
    assert not installer.plugin.exists()
    assert db.read_bytes() == b"sentinel memory"
    assert custom.read_bytes() == b"sentinel custom memory"
    assert "pip uninstall" in installer.install_log.read_text(encoding="utf-8")

    purged = installer.run("--uninstall", "--purge", "--yes")
    assert purged.returncode == 0, purged.stdout + purged.stderr
    assert not db.exists()
    assert not db.parent.parent.exists()
    assert not custom.exists()


def test_purge_resolves_configured_db_without_path_override(installer):
    installer.config.write_text(
        f"memory:\n  mnemosyne:\n    db_path: {installer.db_path.as_posix()}\n", encoding="utf-8"
    )
    installer.db_path.write_bytes(b"configured memory")
    result = installer.run("--uninstall", "--purge", "--yes", "--db-path", "")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not installer.db_path.exists()


def test_uninstall_dry_run_changes_nothing(installer):
    installed = installer.run("--yes", "--no-crons")
    assert installed.returncode == 0, installed.stdout + installed.stderr
    db = installer.home / "mnemosyne" / "data" / "mnemosyne.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"keep me")
    result = installer.run("--uninstall", "--purge", "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--dry-run: no changes made." in result.stdout
    assert installer.plugin.is_symlink() == installer.can_link
    assert (installer.plugin / "__init__.py").is_file()
    assert db.read_bytes() == b"keep me"
