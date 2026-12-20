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

# The exact registered identity of every job: name -> cron schedule.
# install-crons.sh is the source of truth; this is the independent contract.
EXPECTED_JOBS = {
    "mnemosyne-backup": "30 2 * * *",
    "mnemosyne-consolidate": "20 21 * * *",
    "mnemosyne-sweep-orphans": "5 3 * * 6",
    "mnemosyne-verify": "10 3 * * 0",
    "mnemosyne-hygiene": "40 3 * * 0",
    "mnemosyne-compact": "30 3 1 * *",
    "mnemosyne-update-check": "0 9 * * *",
    "mnemosyne-doctor-check": "0 3 * * *",
}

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
    assert not (home / "scripts").exists() or not list((home / "scripts").glob("*"))
    assert not log.exists() or "cron create" not in log.read_text()


def test_install_registers_every_job_including_update_and_doctor_checks(crons):
    repo, home, state, log, env = crons
    result = _run(repo, env)
    assert result.returncode == 0, result.stdout + result.stderr
    count = len(EXPECTED_JOBS)
    assert f"{count} job(s) created; all {count} present" in result.stdout
    entries = [line.split("|") for line in state.read_text().splitlines()]
    assert [name for _, name, _ in entries] == list(EXPECTED_JOBS)
    assert {name: schedule for _, name, schedule in entries} == EXPECTED_JOBS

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

    sweep_wrapper = home / "scripts/mnemosyne-sweep-orphans.sh"
    assert "sweep-orphans" in sweep_wrapper.read_text(), "the weekly sweep must run before verify"


def test_list_and_rerun_are_idempotent(crons):
    repo, home, state, log, env = crons
    count = len(EXPECTED_JOBS)
    assert _run(repo, env).returncode == 0
    listed = _run(repo, env, "--list")
    assert listed.returncode == 0
    assert listed.stdout.count("present") == count
    assert "MISSING" not in listed.stdout

    again = _run(repo, env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert f"0 job(s) created; all {count} present" in again.stdout
    assert len(state.read_text().splitlines()) == count, "re-running must not duplicate jobs"


def test_uninstall_removes_all_jobs_and_wrappers(crons):
    repo, home, state, log, env = crons
    count = len(EXPECTED_JOBS)
    assert _run(repo, env).returncode == 0
    assert len(list((home / "scripts").glob("mnemosyne-*.sh"))) == count
    result = _run(repo, env, "--uninstall")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("removed") == count
    assert not state.read_text().strip()
    assert list((home / "scripts").glob("mnemosyne-*.sh")) == []


def test_weekly_sweep_does_not_share_a_minute_with_the_daily_doctor_check():
    """Both jobs are short and heavy on the same database; 03:05 vs 03:00."""
    sweep_minute, sweep_hour, *_ = EXPECTED_JOBS["mnemosyne-sweep-orphans"].split()
    doctor_minute, doctor_hour, *_ = EXPECTED_JOBS["mnemosyne-doctor-check"].split()
    assert (sweep_minute, sweep_hour) != (doctor_minute, doctor_hour)


def test_an_existing_job_keeps_its_schedule(crons):
    """An installed job is never rescheduled: an old 03:00 sweep stays 03:00.

    The installer updates schedules only for jobs it creates. Moving a live
    job is a by-hand operation documented in docs/MAINTENANCE.md, so this
    test pins the non-destructive half of that contract.
    """
    repo, home, state, log, env = crons
    old = "0000000000aa|mnemosyne-sweep-orphans|0 3 * * 6\n"
    state.write_text(old)
    result = _run(repo, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert old.strip() in state.read_text().splitlines()
    assert "0 3 * * 6" in state.read_text()
    assert "5 3 * * 6" not in state.read_text()
    assert "cron remove" not in log.read_text()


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
    result = subprocess.run(["bash", str(wrapper)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Update available" in result.stdout

    update.write_text("#!/usr/bin/env bash\necho 'boom' >&2\nexit 1\n", encoding="utf-8")
    failed = subprocess.run(["bash", str(wrapper)], capture_output=True, text=True, timeout=30)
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
