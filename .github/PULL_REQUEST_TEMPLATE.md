# Pull Request

## Description

**What does this PR do?**

A clear and concise description of the change, and why it is needed.

## Type of Change

- [ ] Bug fix (non-breaking change that fixes an issue)
- [ ] New feature (non-breaking change that adds functionality)
- [ ] Breaking change (existing behaviour changes)
- [ ] Documentation update
- [ ] Refactor or cleanup
- [ ] Test or CI improvement
- [ ] Dependency or version bump

## Related Issues

**Closes:** #[issue number]
**Related:** #[issue number]

## Changes Made

**Summary:**

- Change 1: ...
- Change 2: ...

**Files changed:**

- `src/mnemosyne_lite/<file>.py`: [what changed]
- `tests/<file>.py`: [tests added]
- `<doc>.md`: [docs updated]

## Testing

**How has this been verified?**

- [ ] `./test-all.sh --skip-llm` passes (unit + native provider pytest suite)
- [ ] `bash scripts/checks.sh` passes (version drift, secrets, exec bits, unified eval gates)
- [ ] `pre-commit run --all-files` is clean (ruff check/format, mypy, shellcheck, yamllint)
- [ ] Manual verification performed

**Manual verification steps:**

1. Command run: ...
2. Expected result: ...
3. Actual result: ...

**Platforms tested:**

- [ ] Linux
- [ ] macOS
- [ ] Windows

## Provider changes

Only fill this in when `integrations/hermes-provider/` changed.

- [ ] `hermes mnemosyne doctor --no-fix` exits 0 after the change
- [ ] `./install.sh --dry-run` shows the expected venv, plugin target and DB path
- [ ] The gateway was restarted before verifying in a live session

## Documentation

- [ ] Code comments added where a constraint is not obvious
- [ ] User-facing docs updated (README, TROUBLESHOOTING, provider
      README, docs/)
- [ ] `CHANGELOG.md` entry added for a user-facing change

## Checklist

- [ ] I have read [CONTRIBUTING.md](../CONTRIBUTING.md)
- [ ] The change is scoped to one problem
- [ ] Tests cover the new behaviour, or the PR body says why they cannot
- [ ] No secrets, keys, tokens or private memory data are included
- [ ] No generated or scratch file is included without a documented reason
- [ ] Commit messages describe the work, not the tool that produced it

## Additional Context

Design decisions, alternatives considered, known limitations, or follow-ups.
