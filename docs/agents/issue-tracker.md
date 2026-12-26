# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues. Use `gh api` (REST) for all operations: it works in cloud threads and on the Windows laptop. `gh issue`, `gh pr`, `gh repo view` and `gh label` use GraphQL, which cloud threads refuse.

`gh` fills in `{owner}/{repo}` from the clone's remote. `<path>` is a scratch file outside the repository that holds the Markdown body.

## Conventions

- **Create an issue**: `gh api 'repos/{owner}/{repo}/issues' -f 'title=...' -F 'body=@<path>' -f 'labels[]=<label>' --jq .html_url`
- **Read an issue (including parent, sub-issues & blockers)**: `gh api 'repos/{owner}/{repo}/issues/<n>' --jq '{number,title,state,body,labels:[.labels[].name],comments,parent_issue_url,sub_issues_summary,issue_dependencies_summary}'`. When `comments` is above 0, read them with `gh api 'repos/{owner}/{repo}/issues/<n>/comments?per_page=100' --jq '.[] | {user:.user.login,body}'`.
- **List issues**: `gh api 'repos/{owner}/{repo}/issues?state=open&per_page=100' --jq '.[] | select(.pull_request == null) | {number,title,labels:[.labels[].name]}'`, with `&labels=<label>` to filter. The endpoint also returns PRs, hence the `select`.
- **Edit an issue**: `gh api -X PATCH 'repos/{owner}/{repo}/issues/<n>' -F 'body=@<path>'` (or `-f 'title=...'`).
- **Database id**: `gh api 'repos/{owner}/{repo}/issues/<n>' --jq .id`, _not_ the `#number` or `node_id`. The next two commands need it.
- **Make an issue a sub-issue of a parent**: `gh api 'repos/{owner}/{repo}/issues/<parent>/sub_issues' -F sub_issue_id=<child-db-id>`. Without sub-issues, put `Part of #<parent>` at the top of the child body.
- **Blocking**: GitHub's **native issue dependencies**, the canonical, UI-visible representation. Add an edge with `gh api 'repos/{owner}/{repo}/issues/<child>/dependencies/blocked_by' -F issue_id=<blocker-db-id>`, and list blockers with the same path and no field. Where dependencies aren't available, fall back to a `Blocked by: #<n>, #<n>` line at the top of the child body. A ticket is unblocked when every blocker is closed.
- **Count open blockers**: `gh api 'repos/{owner}/{repo}/issues/<n>' --jq .issue_dependencies_summary.blocked_by` (open blockers only; 0 means startable).
- **Comment on an issue or PR**: `gh api 'repos/{owner}/{repo}/issues/<n>/comments' -F 'body=@<path>' --jq .html_url`
- **Apply / remove labels**: `gh api 'repos/{owner}/{repo}/issues/<n>/labels' -f 'labels[]=<label>'` / `gh api -X DELETE 'repos/{owner}/{repo}/issues/<n>/labels/<label>'`
- **Close**: post the explanation as a comment, then `gh api -X PATCH 'repos/{owner}/{repo}/issues/<n>' -f state=closed -f state_reason=completed --jq .state` (`not_planned` for `wontfix`).

## Pull request commands

- **Open a PR**: push the branch, then `gh api 'repos/{owner}/{repo}/pulls' -f 'title=...' -f 'head=<branch>' -f base=main -F 'body=@<path>' --jq .html_url`
- **Read a PR**: `gh api 'repos/{owner}/{repo}/pulls/<n>' --jq '{title,state,draft,mergeable_state,body,head:.head.sha}'`, and its diff with `gh api 'repos/{owner}/{repo}/pulls/<n>' -H 'Accept: application/vnd.github.diff'`.
- **CI result**: `gh api 'repos/{owner}/{repo}/commits/<head-sha>/check-runs' --jq '.check_runs[] | {name,status,conclusion}'`
- **Merge a PR**: `gh api -X PUT 'repos/{owner}/{repo}/pulls/<n>/merge' -f merge_method=squash -f sha=<head-sha>`, where the SHA is the one whose CI you read. Then delete the branch with `gh api -X DELETE 'repos/{owner}/{repo}/git/refs/heads/<branch>'` on the laptop only: cloud threads are refused, so leave the branch there.

### Quoting on Windows PowerShell 5.1

- Put every argument that holds `{`, `&`, `@` or `[` in single quotes, as above. The commands then run unchanged in PowerShell and Bash.
- Write multi-line Markdown to a scratch file and pass it as `-F 'body=@<path>'`. PowerShell 5.1 has no Bash heredocs (`<<'EOF'`) and treats backticks (`` ` ``) as escape characters inside `"..."`.
- Keep double quotes out of `--jq` filters: PowerShell 5.1 strips them, which breaks the filter. Pipe the JSON into `ConvertFrom-Json` when a filter needs a string.

File issues only into the user's own repo. Never file into `mattpocock/skills` (the repo these skills come from) unless the user owns it. In a fork, `gh` can default to the upstream parent, so before the first issue of a session, check the target with `gh api 'repos/{owner}/{repo}' --jq .full_name` and confirm it with the user if it is not their repo.

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues. Read them with the PR commands above; comments, labels and closing use the issue commands with the PR's number.

- **List external PRs for triage**: `gh api 'repos/{owner}/{repo}/pulls?state=open&per_page=100' --jq '.[] | {number,title,author:.user.login,author_association,labels:[.labels[].name]}'`, then drop those whose `author_association` is `OWNER`, `MEMBER` or `COLLABORATOR`.

GitHub shares one number space across issues and PRs. **Read an issue** answers for both; add `pull_request` to its filter to tell them apart.

## When a skill says "publish to the issue tracker"

Create a GitHub issue.

## When a skill says "fetch the relevant ticket"

Read it as in **Read an issue** above.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body.
- **Child ticket**: an issue linked to the map as a GitHub sub-issue (see **Make an issue a sub-issue of a parent**). Where sub-issues aren't enabled, add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: see **Blocking** under Conventions.
- **Frontier query**: list the map's open sub-issues with no assignee and no open blocker, in map order; the first wins. `gh api 'repos/{owner}/{repo}/issues/<map>/sub_issues?per_page=100' --jq '.[] | select(.closed_at == null and (.assignees | length) == 0 and .issue_dependencies_summary.blocked_by == 0) | {number,title}'`. Without sub-issues, read the children from the map's task list instead, and drop any with an assignee or an open issue in its `Blocked by` line.
- **Claim**: `gh api 'repos/{owner}/{repo}/issues/<n>/assignees' -f 'assignees[]=<login>'` (`gh api user --jq .login` gives the login), the session's first write.
- **Resolve**: post the answer as a comment, close the issue, then add a context pointer (gist + link) under the map's `## Decisions so far` heading.
