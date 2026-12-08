---
name: draft-release-note
title: Draft Release Note
description: Generate structured release notes by diffing merged PRs and commits between the last published release and the current HEAD of the integration branch being released (the `source` given, or the current branch). Enriches entries with ticket data from Jira, GitHub Issues, or PR titles alone.
arguments:
  - name: version
    description: Version number for this release, e.g. v0.14.0.
    required: true
  - name: since
    description: "Override the baseline tag to diff from. If omitted, the most recent git tag is used."
    required: false
  - name: source
    description: "Integration branch the release comes from: branch_base or a branch matching branch_base_alternates, such as release/2.4. Defaults to the current branch when it is one."
    required: false
---

GitHub calls in this skill go to `user-github`. When `.dmx/config.md` has `github_access: gh`, or that server isn't connected, run the `gh` equivalent from the dmx rule's **GitHub access** table instead.

You are drafting release notes for version `{{version}}`. Output only the final markdown — no preamble.

## Step 1 — Load project configuration

Read `.dmx/config.md`, or reuse it if you already have it this session. Extract:
- `ticketing` → `none` | `jira` | `github-issues`
- `branch_base` → integration branch
- `branch_base_alternates` → other integration branches, as names or glob patterns (often absent)
- `production_branch` → production branch (when set in config)
- `cloud_id`, `project_key` → Jira coordinates (only needed when ticketing is `jira`)
- `owner`, `repo` → GitHub coordinates

If it doesn't exist, stop: "Project configuration not found. Run /dmx/init to set up this project."

Store `source`, the integration branch this release comes from. An integration branch is `branch_base` or a branch matching a `branch_base_alternates` entry (`*` matches any characters).
- If `{{source}}` was provided, use it. If it isn't an integration branch, stop: "`{{source}}` isn't an integration branch. Use `{config.branch_base}` or a branch matching `branch_base_alternates`."
- Otherwise, if the current branch (`git branch --show-current`) is an integration branch, use it.
- Otherwise ask: "You're on `{current branch}`, which isn't an integration branch. Which branch should this release come from?" and wait.

The notes are committed to the current branch, so they only reach the release PR when that branch is `source`. If the current branch isn't `source`, stop: "Release notes for `{source}` go on `{source}`. Check out `{source}` (`git checkout {source} && git pull`) and run this again."

## Step 2 — Resolve the baseline tag

If `{{since}}` was provided, use it.

If not:
```
git fetch --tags origin
git describe --tags --abbrev=0 origin/{source}
```

If no tags exist, use the initial commit SHA. Note `(initial release)` in output.

Store as `since_ref`.

## Step 3 — Fetch merged PRs since baseline

Call `list_pull_requests` on `user-github`:
```
owner:     {config.owner}
repo:      {config.repo}
state:     closed
base:      {source}
per_page:  100
```

Filter to `merged_at` not null.

Cross-reference with:
```
git log {since_ref}..origin/{source} --oneline --merges
```
to identify which PRs fall within the release range.

## Step 4 — Collect ticket references

For each PR, extract ticket references from the title and `head.ref`:
- Jira: pattern `{project_key}-[0-9]+` (e.g. `DM-1667`), and the same for every project in `jira_projects` in `.dmx/config.md` when it is set (e.g. `LEDG-12`, `BILL-3`)
- GitHub Issues: pattern `#([0-9]+)` or `gh-([0-9]+)` in branch name; when `github_issue_repos` is set, also `owner/repo#([0-9]+)` and each other repo's branch prefix (`ticket_destination`'s `branch_prefixes` on `user-dmx`, such as `ledger-issues-([0-9]+)`), each fetched from its own repo
- none: no ticket extraction

Deduplicate the list.

## Step 5 — Enrich with ticket data

**If `ticketing` is `jira`:**
For each unique ticket ID, call `getJiraIssue` on `user-atlassian`:
```
cloudId:      {config.cloud_id}
issueIdOrKey: {ticket_id}
```
Extract `summary` and `issuetype.name`. Build map: `ticket_id → { summary, type }`.
If a ticket cannot be retrieved, use the PR title and mark `(Jira unavailable)`.

**If `ticketing` is `github-issues`:**
For each unique issue number, call `get_issue` on `user-github`:
```
owner:        {config.owner}
repo:         {config.repo}
issue_number: {number}
```
Extract `title` as summary, infer type from labels.

**If `ticketing` is `none`:**
Use PR titles directly as the entry text. Skip ticket enrichment.

## Step 6 — Supplement with git log

```
git log {since_ref}..origin/{source} --oneline --no-merges
```

Collect commits not corresponding to a PR. Include as `Chores`.

## Step 7 — Categorise changes

| Category | Maps from |
|---|---|
| Features | Jira `Story`, GH issue label `feature`, commit prefix `feat` |
| Bug Fixes | Jira `Bug`, GH issue label `bug`, commit prefix `fix` |
| Improvements | Jira `Task`, commit prefix `refactor` or `perf` |
| Security | label `security`, commit prefix `fix(security)` |
| Chores | commit prefixes `chore`, `ci`, `build`, `docs`, `test` |

## Step 8 — Draft the executive summary

Write a single paragraph (2–4 sentences) summarising the release for someone who was not watching the tickets. Cover:
- The primary themes or headline features in this release
- Any notable improvements, fixes, or refactors worth calling out
- The overall impact — what does this release enable or improve?

Write in plain prose. Name feature areas using the categories from Step 7. Do not use bullet points. This paragraph goes at the top of the release notes.

Example shape (adapt to actual content):
> This release introduces {primary feature}, {secondary theme}, and {notable fix or improvement}. It also includes {chore or infrastructure theme} and several quality improvements across {area}.

## Step 9 — Assemble release notes

Omit sections with zero entries.

**Jira format:**
```markdown
# Release Notes — {{version}}

**Release date:** {today}
**Baseline:** {since_ref}

{executive summary paragraph from Step 8}

Highlights since {since_ref}:

## What's Changed

### Features
- {Jira summary} ([{ticket_id}](https://{config.atlassian_domain}.atlassian.net/browse/{ticket_id})) — #{PR number}

### Bug Fixes
...

### Improvements
...

### Security
...

### Chores
- {commit message} ({short SHA})

## Full Diff
[{since_ref}...{{version}}](https://github.com/{config.owner}/{config.repo}/compare/{since_ref}...{{version}})
```

**GitHub Issues format:**
```markdown
# Release Notes — {{version}}

**Release date:** {today}
**Baseline:** {since_ref}

{executive summary paragraph from Step 8}

Highlights since {since_ref}:

## What's Changed

### Features
- {issue title} ([#{number}]({issue_url})) — #{PR number}

...

## Full Diff
[{since_ref}...{{version}}](https://github.com/{config.owner}/{config.repo}/compare/{since_ref}...{{version}})
```

**None format:**
```markdown
# Release Notes — {{version}}

**Release date:** {today}
**Baseline:** {since_ref}

{executive summary paragraph from Step 8}

Highlights since {since_ref}:

## What's Changed

### Features
- {PR title} — #{PR number}

...

## Full Diff
[{since_ref}...{{version}}](https://github.com/{config.owner}/{config.repo}/compare/{since_ref}...{{version}})
```

## Step 10 — Save release notes to file

Create `.dmx/releases/` if it does not exist.

Write the assembled release notes to `.dmx/releases/{{version}}.md`.

## Step 11 — Commit and push the release notes

`/dmx/release-merge` opens a real GitHub pull request from `{source}` — which only
reflects what's actually pushed to origin. Leaving this file uncommitted means it silently
never makes it into that PR's diff.

Run:
```
git status --short .dmx/releases/{{version}}.md
```

If this reports a change:
```
git add .dmx/releases/{{version}}.md
git commit -m "docs: draft release notes for {{version}}"
git push
```

If it reports nothing (e.g. re-running against identical content — a bare `git commit` here
would fail with "nothing to commit"), skip straight to Step 12; the file is already committed
and pushed from a previous run.

This skill must never leave `.dmx/releases/{{version}}.md` uncommitted when it was actually
changed — do not skip the commit above just because you expect a later command to commit it.

## Step 12 — Return the result

Output:
```
Release notes drafted: .dmx/releases/{{version}}.md
{N} changes across {categories list}.
{if committed in Step 11} Committed and pushed to {source}.
{else} Already committed from a previous run — nothing new to push.

Review and edit the file, then:
  - Run /dmx/release-merge version:{{version}} source:{source} to open the {source} → {config.production_branch} PR.
```

## Guards

- Never leave `.dmx/releases/{{version}}.md` uncommitted — Step 11 is mandatory whenever the file was created or changed.
