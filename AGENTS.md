# Project Agent Instructions — AIdoforyou Stock Metadata

## Antigravity Harness Adapter
- Whenever a loaded skill instructs `Call the Skill tool with "<name>"` (or references sibling skills such as `grilling`, `domain-modeling`, `codebase-design`, `tdd`, `code-review`, or `pr`), immediately read its `SKILL.md` (from `.agents/skills/<name>/SKILL.md` in the repo if present, otherwise from `~/.agents/skills/<name>/SKILL.md` or the path listed in your available skills) and follow its instructions in full.

## Delivery Workflow (Issues, Features & Bugfixes)
- **Before editing code** for any GitHub issue, ticket, feature, or bugfix—whether invoked via `/implement`, `/implement-spec`, or a general request—read `docs/agents/delivery-workflow.md` and complete the full lifecycle: feature branch → pre-agreed seams & `tdd` (`red → green`) → verification → commit → two-axis `code-review` (with fixes/refactoring) → `pr` → contextual next-step recommendation (`/retro`, `/improve-codebase-architecture`, `/handoff`, or fresh session).

## Verification Commands
- Bootstrap `.venv` (only if `.venv\Scripts\python.exe` is missing): `py -3.14 -m venv .venv` then `.venv\Scripts\python.exe -m pip install -e ".[dev]"`
- Lint: `.venv\Scripts\ruff.exe check app tests alembic`
- Typecheck (strict): `.venv\Scripts\mypy.exe app tests`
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
