# Delivery Workflow & Antigravity Harness Adapter

Applies to every code change for a GitHub issue, ticket, feature, or bugfix—whether invoked via `/implement`, `/implement-spec`, or a general request (e.g., "work on issue #6").

## Single-Issue / General Delivery Lifecycle (`/implement`)

1. **Fetch, check task graph & branch:**
   - If working on a GitHub issue, fetch its full details and graph metadata with the **Read an issue** command in `docs/agents/issue-tracker.md` and state its title before starting.
   - **Blocker gate:** if `issue_dependencies_summary.blocked_by` is above 0, stop and warn the user before editing code—recommend working on the first unblocked blocker instead.
   - **Parent spec inheritance:** if `parent_issue_url` is not null, fetch the parent spec issue the same way so its `## Implementation Decisions` and `## Testing Decisions` supply the pre-agreed architecture and test seams.
   - **Parent spec routing:** if `<n>` itself has open sub-issues (`sub_issues_summary.total > sub_issues_summary.completed`), inspect the unblocked frontier (**Frontier query** in `docs/agents/issue-tracker.md`) and ask the user whether to orchestrate the full task graph via `/implement-spec` or implement the first unblocked frontier sub-issue via the single-issue lifecycle (highlighting `(Recommended)` based on ticket count and parallelism).
   - Read `GLOSSARY.md`, relevant ADRs in `docs/adr/`, and `CODING_STANDARDS.md`.
   - **UI gate:** when the change touches how a page looks, read `docs/agents/ui-ticket.md` now; its checks (K2 comparison, `break-ui`, Tinjauan tampilan) are mandatory before the PR.
   - Sync `main` (`git checkout main; git pull --ff-only`), record the base commit SHA (`git rev-parse HEAD`), and check out a dedicated branch (`fix/<slug>-<n>` or `feat/<slug>-<n>`; a cloud thread uses the branch assigned to its session).

2. **Unisolated / hard bug on-ramp (`diagnosing-bugs`) OR pre-agreed seams & `tdd` (`red → green`):**
   - **Unisolated bug or regression** (root cause not yet isolated in an Agent Brief or spec): read and follow `diagnosing-bugs` (`SKILL.md`) first—build a tight red-capable feedback loop → reproduce & minimise → 3–5 falsifiable hypotheses → write a regression test at the right seam + apply the fix (if no clean seam exists, record that finding for `/improve-codebase-architecture`)—then continue from Step 3.
   - **Well-scoped issue, Agent Brief, or feature ticket:** read `tdd` (`SKILL.md`). Confirm the public test seams before writing tests whenever the issue/Agent Brief/parent spec does not already specify them (give a one-line note on what each seam catches and misses, with a `(Recommended)` option). Build in vertical slices: one failing test at a confirmed seam → minimal code to pass → repeat. Keep refactoring out of the red → green loop (refactoring belongs to Step 4).

3. **Verify & commit:**
   - Use the Verification Commands from `AGENTS.md`: `scripts/check.py test <file>` regularly during slices, then `scripts/check.py fast` and the related tests before committing. CI runs the full suite, PostgreSQL and the Production Mode server check on the PR.
   - Commit the verified work to the feature branch with a clear message referencing `#<n>`.

4. **Two-axis `code-review` & refactor:**
   - Read `code-review` (`SKILL.md`) and review all commits made in this session since the recorded base commit (`main`).
   - **Who reviews:** use subagents only when the diff touches Credits, login, security, or migrations. For every other change, review it yourself along the same two axes without spawning subagents; this overrides the parallel sub-agents that the `code-review` skill asks for.
   - For those risky changes, spawn one read-only `research` subagent that reviews both axes (Standards + Spec); one reviewer overrides the two that the `code-review` skill asks for. Because `research` subagents have no shell access, paste `git log <base>..HEAD --oneline`, `git diff --merge-base <base>`, untracked files, the spec/issue text, `CODING_STANDARDS.md` (or pointer), and the full Fowler smell baseline directly into its prompt; for large diffs that risk stdout truncation, pass `git diff --stat --merge-base <base>`, inline hunks for smaller modified files, and explicit `read_file` paths for new/large files (or write the full diff to `<Artifact Directory Path>/scratch/`). If subagent spawning is unavailable, review both axes yourself.
   - Address findings and perform any justified refactoring, re-run verification commands, and commit fixes on top of the feature branch.

5. **Pull Request (`/pr`):**
   - Read `pr` (`SKILL.md`).
   - Push the feature branch (`git push -u origin HEAD`) and open a GitHub PR targeting `main` with the **Open a PR** command in `docs/agents/issue-tracker.md`, using the `pr` template (`Summary`, `Evidence`, `Merge Danger`), plus `## Uji tampilan` for a change to how a page looks (`docs/agents/ui-ticket.md`).
   - **Sub-issue closing rule:** when `<n>` is a sub-issue of a parent spec with other sub-issues still open, write `Closes #<n>` and `Part of #<parent>`—do **not** close `#<parent>` until the final open sub-issue is resolved (or when `/implement-spec` lands the full integration PR).

6. **Contextual next-step recommendation:**
   - Land the PR under the **Merge** rule in `.claude/skills/alur-kerja/SKILL.md`, with the **Merge a PR** command in `docs/agents/issue-tracker.md`.
   - Then recommend the best-fit follow-up skill based on what happened in the session (include `(Recommended)` and a brief reason):
     - **`/retro`**: default after shipping a PR, especially when the session hit friction, wasted tool calls, repeated mistakes, or `code-review` findings that an automated check or `CODING_STANDARDS.md` rule should catch next time.
     - **`/improve-codebase-architecture`**: when implementation or review exposed shallow modules, seam leakage, or behavior that lacked a clean public seam to test.
     - **`/handoff`**: only when work is unfinished and must cross a boundary (switching harness, moving directories, passing to a colleague, or forking a mid-phase side task).
     - **Fresh session (`/clear`)**: when the PR was smooth and the next step is picking up an unrelated ticket (each `/implement` starts with clean context).
   - Whenever recommending a design interview inside this repo, always recommend **`/grill-with-docs`** (never stateless `/grill-me`).

## Multi-Ticket Spec Orchestration (`/implement-spec`) & Antigravity Subagent Mapping

When orchestrating a multi-ticket task graph via `/implement-spec`:
- **Exploration notes:** save shared markdown notes in `<Artifact Directory Path>/scratch/` (outside the repo) and pass file paths as context pointers to implementer subagents.
- **Parallel implementer worktrees:** map each ticket's isolated worktree to `invoke_subagent` with `TypeName: "self"` and `Workspace: "share"` (or `"branch"` when full clone isolation is needed). Each implementer subagent reads `tdd` (`SKILL.md`), confirms its branch is based on the integration branch, implements its ticket, and merges the integration branch tip before reporting done.
- **Merging & cleanup:** integrate each completed implementer branch onto the integration branch *before* calling `manage_subagents` (`kill`), because killing a subagent deletes its `share`/`branch` workspace.
- **Closing review & PR:** once all tickets land on the integration branch, run one two-axis `code-review` over the integration branch (subagents only under the **Who reviews** rule in step 4), fix any findings in a single fresh subagent, and update/open the PR using `pr` (`SKILL.md`), with the body in a scratch file.

**Antigravity subagent mapping (`research` vs `self`):**
- Built-in `TypeName: "research"` runs in a **read-only sandbox with no network access**—use it for read-only codebase walks and the `code-review` reviewer (pasting `git log` / `git diff` into its prompt).
- Matt Pocock's `research` skill (investigating external primary sources/docs via web/MCP and writing a cited Markdown file) must spawn `invoke_subagent` with **`TypeName: "self"`**.
