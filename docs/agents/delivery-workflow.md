# Delivery Workflow & Antigravity Harness Adapter

Applies to every code change for a GitHub issue, ticket, feature, or bugfix—whether invoked via `/implement`, `/implement-spec`, or a general request (e.g., "work on issue #6").

## Single-Issue / General Delivery Lifecycle (`/implement`)

1. **Fetch & branch:**
   - If working on a GitHub issue, fetch its full body, labels, and comments (including any Agent Brief) via `gh issue view <n> --json number,title,body,labels,comments` and state its title before starting.
   - Read `GLOSSARY.md`, relevant ADRs in `docs/adr/`, and `CODING_STANDARDS.md`.
   - Sync `main` (`git checkout main; git pull --ff-only`), record the base commit SHA (`git rev-parse HEAD`), and check out a dedicated branch (`fix/<slug>-<n>` or `feat/<slug>-<n>`).

2. **Pre-agreed seams & `tdd` (`red → green`):**
   - Read `tdd` (`SKILL.md`).
   - Confirm the public test seams before writing tests whenever the issue/Agent Brief/spec does not already specify them (give a one-line note on what each seam catches and misses, with a `(Recommended)` option).
   - Build in vertical slices: one failing test at a confirmed seam → minimal code to pass → repeat. Keep refactoring out of the red → green loop (refactoring belongs to step 4).

3. **Verify & commit:**
   - Run the Verification Commands from `AGENTS.md` (single test file regularly during slices; full `ruff`, `mypy`, `pytest`, and `node --test` when touching `app/static/js/` at the end).
   - Commit the verified work to the feature branch with a clear message referencing `#<n>`.

4. **Two-axis `code-review` & refactor:**
   - Read `code-review` (`SKILL.md`) and review all commits made in this session since the recorded base commit (`main`).
   - Spawn two parallel read-only `research` subagents (Standards + Spec). Because `research` subagents have no shell access, paste `git log <base>..HEAD --oneline`, `git diff --merge-base <base>`, untracked files, the spec/issue text, `CODING_STANDARDS.md` (or pointer), and the full Fowler smell baseline directly into their prompts. If subagent spawning is unavailable, run each axis sequentially.
   - Address findings and perform any justified refactoring, re-run verification commands, and commit fixes on top of the feature branch.

5. **Pull Request (`/pr`):**
   - Read `pr` (`SKILL.md`).
   - Push the feature branch (`git push -u origin HEAD`) and open a GitHub PR targeting `main` using the `pr` template (`Summary`, `Evidence`, `Merge Danger`) with `Closes #<n>` (or closing refs for every resolved issue).

6. **Contextual next-step recommendation:**
   - Always present the default merge command (`gh pr merge <pr> --squash --delete-branch`) as the immediate action to land the PR.
   - Pair it with the best-fit follow-up skill based on what happened in the session (include `(Recommended)` and a brief reason):
     - **`/retro`**: default after shipping a PR, especially when the session hit friction, wasted tool calls, repeated mistakes, or `code-review` findings that an automated check or `CODING_STANDARDS.md` rule should catch next time.
     - **`/improve-codebase-architecture`**: when implementation or review exposed shallow modules, seam leakage, or behavior that lacked a clean public seam to test.
     - **`/handoff`**: only when work is unfinished and must cross a boundary (switching harness, moving directories, passing to a colleague, or forking a mid-phase side task).
     - **Fresh session (`/clear`)**: when the PR was smooth and the next step is picking up an unrelated ticket (each `/implement` starts with clean context).

## Multi-Ticket Spec Orchestration (`/implement-spec`) on Antigravity

When orchestrating a multi-ticket task graph via `/implement-spec`:
- **Exploration notes:** save shared markdown notes in `<Artifact Directory Path>/scratch/` (outside the repo) and pass file paths as context pointers to implementer subagents.
- **Parallel implementer worktrees:** map each ticket's isolated worktree to `invoke_subagent` with `TypeName: "self"` and `Workspace: "share"` (or `"branch"` when full clone isolation is needed). Each implementer subagent reads `tdd` (`SKILL.md`), confirms its branch is based on the integration branch, implements its ticket, and merges the integration branch tip before reporting done.
- **Merging & cleanup:** integrate each completed implementer branch onto the integration branch *before* calling `manage_subagents` (`kill`), because killing a subagent deletes its `share`/`branch` workspace.
- **Closing review & PR:** once all tickets land on the integration branch, run one two-axis `code-review` over the integration branch, fix any findings in a single fresh subagent, and update/open the PR using `pr` (`SKILL.md`).
