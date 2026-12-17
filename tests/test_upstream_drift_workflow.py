"""Exercise the weekly latest-engine and issue steps with local command stubs."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "upstream-drift.yml"
LATEST_ENGINE = "3.15.9"
# The cap the issue step enforces, below GitHub's 65,536-character limit.
BODY_LIMIT = 60_000
RUN_ID = "45225090027"
RUN_URL = f"https://github.com/juanmackie/mnemosyne-hermes/actions/runs/{RUN_ID}"
DRIFT_REPORT = "mnemosyne-memory pinned 3.15.1; newest 3.15.9 (drift)\n"
CONTRACT_REPORT = "ENGINE_CONTRACT_SENTINEL\nExit status: 2\n"
FOOTER_MARKERS = (
    "Triage per `integrations/hermes-provider/PATCHES.md`",
    "must pass `./test-all.sh --require-engine`",
)
BASH = (
    Path(r"C:\Program Files\Git\bin\bash.exe")
    if os.name == "nt" and Path(r"C:\Program Files\Git\bin\bash.exe").exists()
    else Path(shutil.which("bash") or "bash")
)


def run_block(workflow_text: str, anchor: str) -> str:
    """The `run: |` script of the step whose stripped line equals `anchor`."""
    lines = workflow_text.splitlines()
    # `- name:` and `name:` are the same anchor; the step dash is not part of it.
    step = next(
        index
        for index, line in enumerate(lines)
        if line.strip().removeprefix("- ").strip() == anchor
    )
    run = next(index for index in range(step, len(lines)) if lines[index].strip() == "run: |")
    body = []
    for line in lines[run + 1 :]:
        if line.strip() and not line.startswith("          "):
            break
        body.append(line[10:] if line.startswith("          ") else "")
    return textwrap.dedent("\n".join(body))


def contract_step(workflow_text: str) -> str:
    script = run_block(workflow_text, "id: contract")
    return re.sub(r"\$\{\{\s*steps\.latest\.outputs\.version\s*\}\}", LATEST_ENGINE, script)


def issue_step(workflow_text: str) -> str:
    return run_block(workflow_text, "name: Open or update an issue")


def bash_path(path: Path) -> str:
    """A path bash can use; Git Bash on Windows does not share the native one."""
    if os.name != "nt":
        return str(path)
    cygpath = BASH.parent.parent / "usr" / "bin" / "cygpath.exe"
    return subprocess.check_output([str(cygpath), "-u", str(path)], text=True).strip()


def command_path(bin_dir: Path) -> str:
    """PATH with the stubs first, in the form bash uses on this host."""
    if os.name == "nt":
        return bash_path(bin_dir) + ":/usr/bin:/bin"
    return str(bin_dir) + os.pathsep + os.environ["PATH"]


def create_command_stubs(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands.log"

    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/bash\n"
        'printf "uv %s\\n" "$*" >> "$COMMAND_LOG"\n'
        "echo UV_SENTINEL\n"
        'uv_call=$(grep -c "^uv " "$COMMAND_LOG")\n'
        'if [[ "$uv_call" == "${UV_FAIL_AT:-0}" ]]; then exit "${UV_EXIT:-0}"; fi\n'
        'if [[ "$1" == venv ]]; then\n'
        "  mkdir -p .venv/bin\n"
        "  cat > .venv/bin/python <<'PY'\n"
        "#!/bin/bash\n"
        'printf "python %s\\n" "$*" >> "$COMMAND_LOG"\n'
        'case "$*" in\n'
        '  *scripts/apply_engine_patches.py) echo APPLIER_SENTINEL; exit "${PATCH_EXIT:-0}" ;;\n'
        "  *tests/test_provider_engine_contract.py)\n"
        '    [[ "${MNEMOSYNE_REQUIRE_ENGINE:-}" == 1 ]] || exit 91\n'
        '    echo CONTRACT_SENTINEL; exit "${CONTRACT_EXIT:-0}" ;;\n'
        "  *) exit 92 ;;\n"
        "esac\n"
        "PY\n"
        "  chmod +x .venv/bin/python\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    return bin_dir, log


def run_contract_step(
    script: str,
    tmp_path: Path,
    *,
    uv_fail_at: int = 0,
    patch_exit: int = 0,
    contract_exit: int = 0,
    uv_exit: int = 0,
) -> tuple[subprocess.CompletedProcess[str], str, str, str]:
    bin_dir, log = create_command_stubs(tmp_path)
    github_output = tmp_path / "github-output"
    github_env = tmp_path / "github-env"
    github_output.touch()
    github_env.touch()
    env = os.environ | {
        "PATH": command_path(bin_dir),
        "COMMAND_LOG": bash_path(log),
        "GITHUB_OUTPUT": bash_path(github_output),
        "GITHUB_ENV": bash_path(github_env),
        "UV_FAIL_AT": str(uv_fail_at),
        "UV_EXIT": str(uv_exit),
        "PATCH_EXIT": str(patch_exit),
        "CONTRACT_EXIT": str(contract_exit),
    }
    result = subprocess.run(
        [str(BASH), "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    report = (tmp_path / "contract-latest-engine.md").read_text(encoding="utf-8")
    return result, log.read_text(encoding="utf-8"), github_output.read_text(), report


@pytest.mark.skipif(not BASH.exists(), reason="weekly workflow runs on Ubuntu")
def test_weekly_latest_engine_setup_applies_patches_before_strict_contract(tmp_path):
    script = contract_step(WORKFLOW.read_text(encoding="utf-8"))

    result, calls, output, report = run_contract_step(script, tmp_path)

    assert result.returncode == 0, result.stderr
    assert f"mnemosyne-memory[embeddings]=={LATEST_ENGINE}" in calls
    assert "uv pip install" in calls
    assert "python scripts/apply_engine_patches.py" in calls
    assert "python tests/test_provider_engine_contract.py" in calls
    assert calls.index("python scripts/apply_engine_patches.py") < calls.index(
        "python tests/test_provider_engine_contract.py"
    )
    assert "status=0" in output
    assert "Exit status: 0" in report
    assert "UV_SENTINEL" in report
    assert "APPLIER_SENTINEL" in report
    assert "CONTRACT_SENTINEL" in report


@pytest.mark.parametrize(
    ("patch_exit", "contract_exit", "expected_status", "expect_contract"),
    [(8, 0, 8, False), (0, 7, 7, True)],
)
@pytest.mark.skipif(not BASH.exists(), reason="weekly workflow runs on Ubuntu")
def test_weekly_latest_engine_step_reports_failure_and_preserves_status(
    tmp_path, patch_exit, contract_exit, expected_status, expect_contract
):
    script = contract_step(WORKFLOW.read_text(encoding="utf-8"))

    result, calls, output, report = run_contract_step(
        script, tmp_path, patch_exit=patch_exit, contract_exit=contract_exit
    )

    assert result.returncode == expected_status
    assert f"status={expected_status}" in output
    assert f"Exit status: {expected_status}" in report
    assert "APPLIER_SENTINEL" in report
    assert ("python tests/test_provider_engine_contract.py" in calls) is expect_contract
    assert ("CONTRACT_SENTINEL" in report) is expect_contract


@pytest.mark.parametrize("failed_uv_call", [1, 2, 3])
@pytest.mark.skipif(not BASH.exists(), reason="weekly workflow runs on Ubuntu")
def test_weekly_latest_engine_step_stops_after_setup_or_install_failure(tmp_path, failed_uv_call):
    script = contract_step(WORKFLOW.read_text(encoding="utf-8"))

    result, calls, output, report = run_contract_step(
        script, tmp_path, uv_fail_at=failed_uv_call, uv_exit=6
    )

    assert result.returncode == 6
    assert "status=6" in output
    assert "Exit status: 6" in report
    assert "UV_SENTINEL" in report
    assert calls.count("uv ") == failed_uv_call
    assert "scripts/apply_engine_patches.py" not in calls
    assert "tests/test_provider_engine_contract.py" not in calls


def test_weekly_scorecard_job_reinstalls_vendored_provider_and_uses_live_flags():
    import yaml

    for workflow_path in (WORKFLOW, ROOT / ".github" / "workflows" / "python-ci.yml"):
        parsed = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict) and "jobs" in parsed, workflow_path.name
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "--reinstall-package mnemosyne-hermes-provider" in workflow
    assert "MNEMOSYNE_CAPTURE_SUPERSEDE" not in workflow
    assert "MNEMOSYNE_RECALL_CORRECTION_PRIORITY" in workflow
    assert "provider_import" not in workflow


GUARDS = (
    "MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS",
    "MNEMOSYNE_CAPTURE_TEMPORAL",
    "MNEMOSYNE_RECALL_CORRECTION_PRIORITY",
)
ARM_GUARDS = {
    "baseline": "000",
    "aa": "000",
    "abstain": "100",
    "temporal": "010",
    "correction": "001",
    "recommended": "111",
}


@pytest.mark.skipif(not BASH.exists(), reason="weekly workflow runs on Ubuntu")
@pytest.mark.parametrize(
    ("differs", "complete", "message"),
    [
        (False, True, "A/A non-zero differences: none"),
        (True, True, "A/A non-zero differences: ['answerable_recall']"),
        (False, False, "Invalid or incomplete scorecard arm: recommended"),
    ],
)
def test_weekly_scorecard_flags_and_verdict(tmp_path, differs, complete, message):
    """Execute the step with recorded CLI arguments and the real A/A verdict."""
    reports = tmp_path / ".scorecard"
    reports.mkdir()
    for arm in ARM_GUARDS:
        report = {
            "headline": {"valid": True},
            "probes_in_split": 10,
            "probes_measured": 10 if complete or arm != "recommended" else 9,
        }
        (reports / f"arm-{arm}.json").write_text(json.dumps(report), encoding="utf-8")
    metrics = {
        "surface": "tool",
        "answerable_recall": {"n": 10, "difference": {"excludes_zero": differs}},
        # Without --lessons, the real report has no interval for lesson probes.
        "lesson_recall": {"n": 0, "difference": {"mean": None}},
    }
    (reports / "compare-aa.json").write_text(
        json.dumps({"paired": {"tool": metrics}}), encoding="utf-8"
    )
    stub = tmp_path / "record-python"
    stub.write_text(
        "#!/bin/bash\n"
        'if [[ "$1" == "-" ]]; then exec "$REAL_PYTHON" -; fi\n'
        'if [[ "$3" == "run" ]]; then echo "$*" >> calls; fi\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    script = run_block(WORKFLOW.read_text(encoding="utf-8"), "id: scorecard")
    result = subprocess.run(
        [str(BASH), "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env=os.environ
        | {
            "PYTHON_BIN": bash_path(stub),
            "REAL_PYTHON": bash_path(Path(sys.executable)),
            "GITHUB_OUTPUT": bash_path(tmp_path / "github-output"),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    expected_status = int(differs or not complete)
    assert result.returncode == expected_status, result.stdout + result.stderr
    output = (tmp_path / "scorecard.md").read_text(encoding="utf-8")
    assert message in output
    assert f"Exit status: {expected_status}" in output
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert len(calls) == len(ARM_GUARDS)
    observed = {}
    for line in calls:
        args = line.split()
        arm = args[args.index("--arm") + 1]
        observed[arm] = sorted(args[i + 1] for i, arg in enumerate(args) if arg == "--env")
    assert observed == {
        arm: sorted(f"{key}={bit}" for key, bit in zip(GUARDS, bits, strict=True))
        for arm, bits in ARM_GUARDS.items()
    }


def create_issue_stubs(tmp_path: Path) -> tuple[Path, Path, Path]:
    """`gh` and `python3` stubs; the issue step finds both on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands.log"
    body_capture = tmp_path / "captured-body.md"
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/bash\n"
        'printf "gh %s\\n" "$*" >> "$COMMAND_LOG"\n'
        'case "$1 $2" in\n'
        "  'issue list') printf '%s\\n' \"${GH_ISSUE_NUMBER:-}\" ;;\n"
        "  'issue comment')\n"
        '    previous=""\n'
        '    for argument in "$@"; do\n'
        '      if [[ "$previous" == "--body-file" ]]; then cp "$argument" "$BODY_CAPTURE"; fi\n'
        '      previous="$argument"\n'
        "    done\n"
        "    echo COMMENT_SENTINEL ;;\n"
        "  'issue create') echo CREATE_SENTINEL ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    # The step calls python3; use this interpreter so the test never depends on
    # what the host calls it.
    python3 = bin_dir / "python3"
    python3.write_text(
        f'#!/bin/bash\nexec "{bash_path(Path(sys.executable))}" "$@"\n', encoding="utf-8"
    )
    python3.chmod(0o755)
    return bin_dir, log, body_capture


def run_issue_step(
    script: str,
    tmp_path: Path,
    *,
    scorecard: str,
    contract: str = CONTRACT_REPORT,
    issue: str = "58",
    include_run_env: bool = True,
) -> tuple[subprocess.CompletedProcess[str], str, str]:
    """Run the issue step over report fixtures; return the body `gh` received."""
    (tmp_path / "drift-report.md").write_text(DRIFT_REPORT, encoding="utf-8")
    (tmp_path / "drift-artifacts").mkdir()
    (tmp_path / "drift-artifacts" / "contract-latest-engine.md").write_text(
        contract, encoding="utf-8"
    )
    (tmp_path / "scorecard-artifacts").mkdir()
    (tmp_path / "scorecard-artifacts" / "scorecard.md").write_text(scorecard, encoding="utf-8")

    bin_dir, log, body_capture = create_issue_stubs(tmp_path)
    env = os.environ | {
        "PATH": command_path(bin_dir),
        "COMMAND_LOG": bash_path(log),
        "BODY_CAPTURE": bash_path(body_capture),
        "GH_ISSUE_NUMBER": issue,
        "GH_TOKEN": "stub-token",
        "TITLE": "Upstream drift: an upstream release needs triage",
        "GITHUB_REPOSITORY": "juanmackie/mnemosyne-hermes",
    }
    if include_run_env:
        env["GITHUB_SERVER_URL"] = "https://github.com"
        env["GITHUB_RUN_ID"] = RUN_ID
    else:
        env.pop("GITHUB_SERVER_URL", None)
        env.pop("GITHUB_RUN_ID", None)
    result = subprocess.run(
        [str(BASH), "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    captured = body_capture.read_text(encoding="utf-8") if body_capture.exists() else ""
    return result, captured, log.read_text(encoding="utf-8")


def progress_heavy_scorecard() -> str:
    """A scorecard over 70,000 characters, mostly `[scorecard]` progress lines."""
    lines = ["{", '  "arm": "baseline",', '  "answerable_recall": {"tool": 1.0},', "}"]
    for index in range(1, 1801):
        lives = min(index * 2, 2512)
        lines.append(f"  [scorecard] {lives}/2512 lives, {lives * 5} probes, 0 errors")
    lines += ["A/A non-zero differences: none", "Exit status: 0"]
    return "\n".join(lines) + "\n"


def detail_heavy_scorecard() -> str:
    """A scorecard over 70,000 characters with no progress lines to strip."""
    lines = [f"[detail] {'x' * 90}" for _ in range(800)]
    lines.append("Exit status: 1")
    return "\n".join(lines) + "\n"


@pytest.mark.skipif(not BASH.exists(), reason="weekly workflow runs on Ubuntu")
def test_weekly_issue_step_strips_scorecard_progress_lines(tmp_path):
    scorecard = progress_heavy_scorecard()
    assert len(scorecard) > 70_000, len(scorecard)

    result, body, calls = run_issue_step(
        issue_step(WORKFLOW.read_text(encoding="utf-8")), tmp_path, scorecard=scorecard
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "issue comment 58" in calls
    assert "issue create" not in calls
    assert len(body) <= BODY_LIMIT
    assert "truncated" not in body, "the stripped report should fit without a cut"
    assert "[scorecard]" not in body
    assert '  "arm": "baseline",' in body, "the JSON summary must survive"
    assert "newest 3.15.9 (drift)" in body
    assert "ENGINE_CONTRACT_SENTINEL" in body
    assert "A/A non-zero differences: none" in body
    assert "Exit status: 0" in body
    for marker in FOOTER_MARKERS:
        assert marker in body


@pytest.mark.skipif(not BASH.exists(), reason="weekly workflow runs on Ubuntu")
def test_weekly_issue_step_caps_an_oversized_body_and_keeps_the_verdicts(tmp_path):
    scorecard = detail_heavy_scorecard()
    assert len(scorecard) > 70_000, len(scorecard)

    result, body, calls = run_issue_step(
        issue_step(WORKFLOW.read_text(encoding="utf-8")), tmp_path, scorecard=scorecard
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "issue comment 58" in calls
    assert len(body) <= BODY_LIMIT
    assert "truncated" in body and RUN_URL in body, "the cut must be visible and traceable"
    assert body.count("[detail]") < 800, "the long section was cut"
    assert "newest 3.15.9 (drift)" in body
    assert "ENGINE_CONTRACT_SENTINEL" in body
    assert "Exit status: 1" in body, "the scorecard verdict line must survive"
    assert body.index("Exit status: 1") < body.index(FOOTER_MARKERS[0])
    for marker in FOOTER_MARKERS:
        assert marker in body


@pytest.mark.skipif(not BASH.exists(), reason="weekly workflow runs on Ubuntu")
def test_weekly_issue_step_clips_oversized_contract_without_run_url(tmp_path):
    contract = "\n".join(f"[contract] {'y' * 90}" for _ in range(800)) + "\nExit status: 2\n"
    scorecard = '{"arm": "baseline", "answerable_recall": 1.0}\nA/A non-zero differences: none\nExit status: 0\n'
    assert len(contract) > 70_000, len(contract)

    result, body, calls = run_issue_step(
        issue_step(WORKFLOW.read_text(encoding="utf-8")),
        tmp_path,
        scorecard=scorecard,
        contract=contract,
        include_run_env=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "issue comment 58" in calls
    assert len(body) <= BODY_LIMIT
    assert "see the workflow run artifacts" in body
    assert RUN_URL not in body
    assert body.count("[contract]") < 800
    assert "newest 3.15.9 (drift)" in body
    assert "Exit status: 2" in body
    assert '"answerable_recall": 1.0' in body, (
        "a short scorecard must not be starved by a huge contract"
    )
    assert "A/A non-zero differences: none" in body
    for marker in FOOTER_MARKERS:
        assert marker in body
