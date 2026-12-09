"""scripts/maintenance/install-crons.sh against a fake `hermes` cron.

The fake Hermes keeps its own job list, so install / list / re-run /
uninstall are all exercised without a real scheduler. The maintenance
script itself is a stub that prints a report line; the update-check job
is exercised against a fake update.sh.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="install-crons.sh and its fake hermes are POSIX shell scripts",
)
SCRIPT = ROOT / "scripts" / "maintenance" / "install-crons.sh"

FAKE_HERMES = """#!/usr/bin/env bash
# Minimal Hermes cron: cron list/create/remove/run over a state file.
state="$FAKE_CRON_STATE"
log="$FAKE_CRON_LOG"
printf '%s\\n' "hermes $*" >> "$log"
cmd="${1:-}"; sub="${2:-}"
if [[ "$cmd" == "cron" && "$sub" == "list" ]]; then
  if [[ -f "$state" ]]; then
    while IFS='|' read -r id name schedule; do
      printf '  %s [%s]\\n    Name:      %s\\n' "$id" "$schedule" "$name"
    done < "$state"
  fi
  exit 0
fi
if [[ "$cmd" == "cron" && "$sub" == "create" ]]; then
  schedule="$3"
  script=""; name=""
  shift 3
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --script) script="$2"; shift 2 ;;
      --name) name="$2"; shift 2 ;;
      --deliver) shift 2 ;;
      --no-agent) shift ;;
      *) shift ;;
    esac
  done
  id="$(printf '%012x' "$(wc -l < "$state" 2>/dev/null || echo 0)")"
  printf '%s|%s|%s\\n' "$id" "$name" "$schedule" >> "$state"
  printf 'created %s\\n' "$name"
  exit 0
fi
if [[ "$cmd" == "cron" && "$sub" == "remove" ]]; then
  grep -v "^$3|" "$state" > "$state.tmp" || true
  mv "$state.tmp" "$state"
  exit 0
fi
if [[ "$cmd" == "cron" && "$sub" == "run" ]]; then
  printf 'queued %s\\n' "$3"
  exit 0
fi
if [[ "$cmd" == "mnemosyne" && "$sub" == "doctor" ]]; then
  if [[ "${FAKE_DOCTOR_FAIL:-0}" == "1" ]]; then
    printf '[FAIL] engine patches applied\\n' >&2
    exit 1
  fi
  printf 'doctor: all checks passed\\n'
  exit 0
fi
exit 0
"""

FAKE_MAINTAIN = """#!/usr/bin/env python3
import sys
if sys.argv[1] == "report":
    print("size 1.0 MiB, freelist 0%, WAL 0.0 MiB, integrity=ok, rows 10")
else:
    print("ok")
"""


@pytest.fixture
def crons(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "scripts", repo / "scripts")
    # The fixture repo needs the maintenance script the installer wraps.
    maintain = repo / "scripts/maintenance/mnemosyne-maintain.py"
    maintain.write_text(FAKE_MAINTAIN, encoding="utf-8")
    maintain.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    hermes = bin_dir / "hermes"
    hermes.write_text(FAKE_HERMES, encoding="utf-8")
    hermes.chmod(0o755)
    state = tmp_path / "cron-state"
    log = tmp_path / "cron-log"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HERMES_HOME": str(home),
        "HERMES_BIN": str(hermes),
        "PYTHON_BIN": sys.executable,
        "FAKE_CRON_STATE": str(state),
        "FAKE_CRON_LOG": str(log),
    }
    return repo, home, state, log, env


def _run(repo, env, *args):
    return subprocess.run(
        ["bash", str(repo / "scripts/maintenance/install-crons.sh"), *args],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def test_dry_run_creates_nothing(crons):
    repo, home, state, log, env = crons
    result = _run(repo, env, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mnemosyne-update-check" in result.stdout
    assert "mnemosyne-doctor-check" in result.stdout
    assert not state.exists()
    assert not list((home / "scripts").glob("*")) if (home / "scripts").exists() else True
    assert "cron create" not in log.read_text() if log.exists() else True


def test_install_registers_seven_jobs_including_update_and_doctor_checks(crons):
    repo, home, state, log, env = crons
    result = _run(repo, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "7 job(s) created; all 7 present" in result.stdout
    jobs = [line.split("|")[1] for line in state.read_text().splitlines()]
    assert jobs == [
        "mnemosyne-backup",
        "mnemosyne-consolidate",
        "mnemosyne-verify",
        "mnemosyne-hygiene",
        "mnemosyne-compact",
        "mnemosyne-update-check",
        "mnemosyne-doctor-check",
    ]
    schedules = {
        line.split("|")[1]: line.split("|")[2] for line in state.read_text().splitlines()
    }
    assert schedules["mnemosyne-update-check"] == "0 9 * * *"
    assert schedules["mnemosyne-doctor-check"] == "0 3 * * *"

    wrapper = home / "scripts/mnemosyne-update-check.sh"
    assert wrapper.is_file()
    body = wrapper.read_text()
    assert "scripts/update.sh" in body and "--check --quiet" in body
    assert '|| [ "$?" -eq 10 ]' in body
    assert wrapper.stat().st_mode & 0o111, "wrapper must be executable"

    doctor_wrapper = home / "scripts/mnemosyne-doctor-check.sh"
    assert doctor_wrapper.is_file()
    doctor_body = doctor_wrapper.read_text()
    assert "mnemosyne doctor --no-fix" in doctor_body
    assert env["HERMES_BIN"] in doctor_body, "doctor wrapper must bake the Hermes binary"
    assert '|| [ "$?"' not in doctor_body, "doctor wrapper must not swallow any exit code"
    assert doctor_wrapper.stat().st_mode & 0o111, "wrapper must be executable"

    verify_wrapper = home / "scripts/mnemosyne-verify.sh"
    assert "--fail-on-orphans" in verify_wrapper.read_text(), (
        "the weekly verify job must gate on orphan rows, not just print them"
    )


def test_list_and_rerun_are_idempotent(crons):
    repo, home, state, log, env = crons
    assert _run(repo, env).returncode == 0
    listed = _run(repo, env, "--list")
    assert listed.returncode == 0
    assert listed.stdout.count("present") == 7
    assert "MISSING" not in listed.stdout

    again = _run(repo, env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "0 job(s) created; all 7 present" in again.stdout
    assert len(state.read_text().splitlines()) == 7, "re-running must not duplicate jobs"


def test_uninstall_removes_all_jobs_and_wrappers(crons):
    repo, home, state, log, env = crons
    assert _run(repo, env).returncode == 0
    assert len(list((home / "scripts").glob("mnemosyne-*.sh"))) == 7
    result = _run(repo, env, "--uninstall")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("removed") == 7
    assert not state.read_text().strip()
    assert list((home / "scripts").glob("mnemosyne-*.sh")) == []


def test_update_check_wrapper_normalizes_exit_10(crons, tmp_path):
    """Exit 10 means "update available": the wrapper must deliver the
    notice and exit 0. Any other failure must still fail loudly."""
    repo, home, state, log, env = crons
    assert _run(repo, env).returncode == 0
    update = repo / "scripts/update.sh"
    update.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "--check" ]]; then echo "Update available: 1 new commit(s)"; exit 10; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    update.chmod(0o755)
    wrapper = home / "scripts/mnemosyne-update-check.sh"
    result = subprocess.run(
        ["bash", str(wrapper)], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Update available" in result.stdout

    update.write_text("#!/usr/bin/env bash\necho 'boom' >&2\nexit 1\n", encoding="utf-8")
    failed = subprocess.run(
        ["bash", str(wrapper)], capture_output=True, text=True, timeout=30
    )
    assert failed.returncode != 0
    assert "boom" in failed.stderr


def test_doctor_check_wrapper_fails_loudly_on_doctor_failure(crons):
    """Unlike the update check (which normalises exit 10), the doctor
    wrapper must pass doctor's exit code straight through: a failing
    doctor fails the job loudly so drift is reported within a day."""
    repo, home, state, log, env = crons
    assert _run(repo, env).returncode == 0
    wrapper = home / "scripts/mnemosyne-doctor-check.sh"

    passing = subprocess.run(
        ["bash", str(wrapper)], capture_output=True, text=True, timeout=30, env=env
    )
    assert passing.returncode == 0, passing.stdout + passing.stderr
    assert "all checks passed" in passing.stdout

    failing_env = {**env, "FAKE_DOCTOR_FAIL": "1"}
    failed = subprocess.run(
        ["bash", str(wrapper)],
        capture_output=True,
        text=True,
        timeout=30,
        env=failing_env,
    )
    assert failed.returncode != 0
    assert "engine patches applied" in failed.stderr
