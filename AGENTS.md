# Project Agent Instructions — AIdoforyou Stock Metadata

## Antigravity Harness Adapter
- Whenever a loaded skill instructs `Call the Skill tool with "<name>"` (or references sibling skills such as `grilling`, `domain-modeling`, `codebase-design`, `tdd`, or `code-review`), immediately read its `SKILL.md` (from `.agents/skills/<name>/SKILL.md` in the repo if present, otherwise from global `~/.agents/skills/<name>/SKILL.md` or the path listed in your available skills) and follow its instructions in full.
- If a skill requests parallel sub-agents (e.g., `/code-review` Standards and Spec reviewers) and sub-agent spawning is unavailable, execute each reviewer role sequentially and output all reports clearly.

## GitHub Issue Delivery Workflow
- Every GitHub issue implementation (including `/implement #<n>`) must complete the full delivery lifecycle through `/pr`:
  1. **Feature branch:** Work on a dedicated branch created from `main` (e.g., `fix/<slug>-<n>` or `feat/<slug>-<n>`); do not leave issue commits directly on `main`.
  2. **Implement & verify:** Follow `tdd` at pre-agreed seams, run verification commands (`ruff`, `mypy`, `pytest`), and commit to the feature branch.
  3. **Code review:** Run two-axis `/code-review` (Standards + Spec) against the pre-work base commit and commit any fixes on top.
  4. **Pull Request (`/pr`):** Push the feature branch and open a GitHub PR targeting `main` using the `pr` skill template (`Summary`, `Evidence`, `Merge Danger`) with `Closes #<n>`.
  5. **Next-step recommendation:** At the end of the response after creating the PR, explicitly recommend the next step (by default: squash-and-merge + delete branch via `gh pr merge <pr> --squash --delete-branch`, followed by `/retro`).

## Verification Commands
- Lint: `ruff check app tests alembic`
- Typecheck (strict): `mypy app`
- Frontend JS tests: `node --test tests/js/metadata_controllers.test.mjs`
- Single Python test: `pytest <path-to-test-file> -v`
- Full Python test suite: `pytest -v`
- Note: `tests/` does not exist in the repo yet; run `ruff check app alembic` until created, and include `tests/` (plus `tests/js/metadata_controllers.test.mjs`) in `ruff`, `pytest`, and `node --test` once those test files exist.

## Runtime & Architecture Constraints
- Python >= 3.14, FastAPI, SQLAlchemy async + Alembic, Pydantic v2, Jinja2/JS frontend, and Taskiq + Redis 8 async worker/scheduler.
- Must remain compatible with both local dev mode (SQLite `aiosqlite` + in-process worker) and production mode (PostgreSQL 18 `asyncpg` + Redis 8 + Taskiq worker/scheduler).
- Zero-raw client proxy rule: browser converts media locally into JPEG inspection proxies; server only handles ephemeral local `tmpfs` transit (`/var/tmp/stock-metadata-transit`) with no external S3/R2 bucket.

## Coding Standards
- **Coding standards** (`CODING_STANDARDS.md`): hard invariants for tenant/BYOK security, CAS credit ledger, dual-runtime twins, layer seams, and tests — read before editing `app/`, `alembic/`, or `tests/`, or when reviewing a diff.

## Agent skills

### Issue tracker

Issues and specs are tracked as GitHub Issues in `ekoyuliawan/stock-metadata` via `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role triage vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root, created lazily). See `docs/agents/domain.md`.
