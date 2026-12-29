# Project Agent Instructions — AIdoforyou Stock Metadata

## Antigravity Harness Adapter
- Whenever a loaded skill instructs `Call the Skill tool with "<name>"` (or references sibling skills such as `grilling`, `domain-modeling`, `codebase-design`, `tdd`, `code-review`, or `pr`), immediately read its `SKILL.md` (from `.claude/skills/<name>/SKILL.md` in the repo if present, otherwise from `~/.agents/skills/<name>/SKILL.md` or the path listed in your available skills) and follow its instructions in full.
- Antigravity's built-in `research` subagent is read-only with no network access (use it for codebase walks and `code-review` with inline `git log`/`git diff`); for Matt Pocock's `research` skill (external web/MCP docs + writing Markdown), spawn `invoke_subagent` with `TypeName: "self"`.

## Alur Kerja Eko
- **Before planning or executing any work**, and whenever Eko complains or corrects you, read `.claude/skills/alur-kerja/SKILL.md` and follow it (model and thread choice, tests, review, server access).
- **Before designing, changing or judging how any page looks or works**, read `.claude/skills/ahli-ui-ux/SKILL.md` and take the role it describes. It holds Eko's taste. Follow `DESIGN.md` for the approved look (tokens, icons, components, placement) and compare with the images in `docs/design/k2/screens/`.
- **Before editing a template, stylesheet or image**, read `docs/agents/ui-ticket.md`: `break-ui` and a look review with `impeccable` are mandatory before the PR, and CI checks that the PR reports both. For a new look, a kind of page without a K2 image, or a UI/UX audit, use `.claude/skills/rancang-tampilan/SKILL.md`.
- Cloud threads are the main workplace. The laptop is only for trying the app and for work that needs the accounts or files there.

## Delivery Workflow (Issues, Features & Bugfixes)
- **Before editing code** for any GitHub issue, ticket, feature, or bugfix—whether invoked via `/implement`, `/implement-spec`, or a general request—read `docs/agents/delivery-workflow.md` and complete the full lifecycle: feature branch → pre-agreed seams & `tdd` (`red → green`) → verification → commit → two-axis `code-review` (self-review unless the diff touches Credits, login, security, or migrations; with fixes/refactoring) → `pr` → contextual next-step recommendation (`/retro`, `/improve-codebase-architecture`, `/handoff`, or fresh session).
- For in-repo feature shaping/design interviews, always use `/grill-with-docs` (`grilling` + `domain-modeling` together, never stateless `/grill-me`); for unisolated bug reports, run `diagnosing-bugs` before completing `docs/agents/delivery-workflow.md`.

## Verification Commands
- **Cloud thread** (`CLAUDE_CODE_REMOTE=true`): run `scripts/cloud-setup.sh` before anything else, and again when Docker has stopped. It prepares `.venv`, Node and Docker; use `.venv/bin/python` in the commands below.
- Laptop: bootstrap `.venv` (only if `.venv\Scripts\python.exe` is missing): `py -3.14 -m pip install --user -r requirements-uv.txt` then `py -3.14 -m uv sync --locked --extra dev`. Run the same `uv sync` after a pull that changes `uv.lock`.
- Add or upgrade a package: edit `pyproject.toml` if a bound changes, run `uv lock` (`uv lock --upgrade-package <name>` to move one version) with the uv version in `requirements-uv.txt`, and commit `pyproject.toml` and `uv.lock` together.
- Run checks only through `scripts/check.py`, which prints one line per passing step and the end of the output for a failing one. Do not pipe it through `grep`, `sed` or `tail`; put `--full` before the command when you need everything.
  - Before committing and before a PR (ruff, mypy, JS tests): `.venv\Scripts\python.exe scripts/check.py fast`, plus the related tests below. CI runs the full suite on every PR.
  - Everything at once, when a change reaches most of the suite: `.venv\Scripts\python.exe scripts/check.py`
  - Screenshots with demo data (desktop and phone, dark and light; needs Playwright for Node, so a cloud thread): `.venv/bin/python scripts/check.py shots / /history --worst`. It fails on an element sticking out on the right or a page error. `--measure` also lists low contrast, cut text and tiny text, for you to judge.
  - Related tests: `.venv\Scripts\python.exe scripts/check.py test tests/test_x.py -k name`
  - Flaky test: `.venv\Scripts\python.exe scripts/check.py repeat 20 tests/test_x.py -k name`
  - Migrations or race conditions on PostgreSQL 18 (needs Docker running): `.venv\Scripts\python.exe scripts/check.py postgres tests`
  - The Redis twins (needs Docker running): `.venv\Scripts\python.exe scripts/check.py redis tests/test_rpm_pacer.py`
  - Production Mode stack, one Batch and the scheduler (needs Docker running, about 5 minutes): `.venv\Scripts\python.exe scripts/check.py server`. In a cloud thread the image build fails because containers do not trust the network proxy, so leave this one to CI.
  - In a worktree without its own `.venv`, use the main checkout's Python by full path.
- Do not write throwaway test scripts, debug test files or temporary database containers. Exception: when these commands cannot cover the situation, write one outside the repository, delete it afterwards and say why it was needed. If the need will recur, add it to `scripts/check.py` instead.

## Coding Standards
- **Coding standards** (`CODING_STANDARDS.md`): hard invariants for tenant/BYOK security, CAS credit ledger, dual-runtime twins, layer seams, and tests — read before editing `app/`, `alembic/`, or `tests/`, or when reviewing a diff.

## Agent skills

Matt Pocock's skills are vendored in `.claude/skills/` (source and license: `.claude/skills/THIRD_PARTY_NOTICES.md`). When the user names one (`/implement`, `/to-tickets`, …) and your Skill tool does not offer it, read `.claude/skills/<name>/SKILL.md` and follow it.

### Issue tracker

Issues and specs are tracked as GitHub Issues in `ekoyuliawan/stock-metadata` via `gh api` (REST), because `gh issue` and `gh pr` are refused in cloud threads. See `docs/agents/issue-tracker.md` for the commands.

### Triage labels

Default five-role triage vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.
