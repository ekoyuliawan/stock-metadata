# Project Agent Instructions — AIdoforyou Stock Metadata

## Antigravity Harness Adapter
- Whenever a loaded skill instructs `Call the Skill tool with "<name>"` (or references sibling skills such as `grilling`, `domain-modeling`, `codebase-design`, `tdd`, or `code-review`), immediately read its `SKILL.md` (from `.agents/skills/<name>/SKILL.md` in the repo if present, otherwise from global `~/.agents/skills/<name>/SKILL.md` or the path listed in your available skills) and follow its instructions in full.
- If a skill requests parallel sub-agents (e.g., `/code-review` Standards and Spec reviewers) and sub-agent spawning is unavailable, execute each reviewer role sequentially and output all reports clearly.

## GitHub Issue Delivery Workflow
- Every GitHub issue implementation (including `/implement #<n>`) must complete the full delivery lifecycle through `/pr`:
  1. **Feature branch:** Check out a dedicated branch from `main` (e.g., `fix/<slug>-<n>` or `feat/<slug>-<n>`) before making edits or commits.
  2. **Implement & verify:** Follow `tdd` at pre-agreed seams, run verification commands (`ruff`, `mypy`, `pytest`), and commit to the feature branch.
  3. **Code review:** Run two-axis `/code-review` (Standards + Spec) against the pre-work base commit and commit any fixes on top.
  4. **Pull Request (`/pr`):** Push the feature branch and open a GitHub PR targeting `main` using the `pr` skill template (`Summary`, `Evidence`, `Merge Danger`) with `Closes #<n>`.
  5. **Next-step recommendation:** At the end of the response after creating the PR, explicitly recommend the next step (by default: squash-and-merge + delete branch via `gh pr merge <pr> --squash --delete-branch`, followed by `/retro`).

## Verification Commands
- Bootstrap `.venv` (only if `.venv\Scripts\python.exe` is missing): `py -3.14 -m venv .venv` then `.venv\Scripts\python.exe -m pip install -e ".[dev]"`
- Lint: `.venv\Scripts\ruff.exe check app tests alembic`
- Typecheck (strict): `.venv\Scripts\mypy.exe app`
- Single Python test: `.venv\Scripts\pytest.exe <path-to-test-file> -v`
- Full Python test suite: `.venv\Scripts\pytest.exe -v`
- Frontend JS tests (once `tests/js/` exists): `node --test tests/js/metadata_controllers.test.mjs`

## Coding Standards
- **Coding standards** (`CODING_STANDARDS.md`): hard invariants for tenant/BYOK security, CAS credit ledger, dual-runtime twins, layer seams, and tests — read before editing `app/`, `alembic/`, or `tests/`, or when reviewing a diff.

## Agent skills

### Issue tracker

Issues and specs are tracked as GitHub Issues in `ekoyuliawan/stock-metadata` via `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role triage vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.
