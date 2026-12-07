---
name: release-merge
title: Release Merge (Integration → Production)
description: Open a pull request from an integration branch (the default one, or an alternate such as release/2.4) to the production branch as the formal release gate. Reads release notes from .dmx/releases/{version}.md if already drafted, otherwise generates them automatically. A human reviews and merges the PR before create-release is run.
arguments:
  - name: version
    description: Version number for this release, e.g. v0.14.0.
    required: true
  - name: source
    description: "Integration branch the release comes from: branch_base or a branch matching branch_base_alternates, such as release/2.4. Defaults to the current branch when it is one."
    required: false
---

GitHub calls in this skill go to `user-github`. When `.dmx/config.md` has `github_access: gh`, or that server isn't connected, run the `gh` equivalent from the dmx rule's **GitHub access** table instead.

You are creating the `{source}` → `{config.production_branch}` release merge PR. Follow every step in order. This PR is a gate for human review — you are not merging it yourself.

## Step 1 — Load project configuration

Read `.dmx/config.md`, or reuse it if you already have it this session. Extract:
- `owner`, `repo` → GitHub coordinates
- `branch_base` → integration branch (feature PRs merge here)
- `branch_base_alternates` → other integration branches, as names or glob patterns (often absent)
- `production_branch` → production branch (releases, hotfixes, tags)

If it doesn't exist, stop: "Project configuration not found. Run /dmx/init to set up this project."

Store `source`, the integration branch this release comes from. An integration branch is `branch_base` or a branch matching a `branch_base_alternates` entry (`*` matches any characters).
- If `{{source}}` was provided, use it. If it isn't an integration branch, stop: "`{{source}}` isn't an integration branch. Use `{config.branch_base}` or a branch matching `branch_base_alternates`."
- Otherwise, if the current branch (`git branch --show-current`) is an integration branch, use it.
- Otherwise ask: "You're on `{current branch}`, which isn't an integration branch. Which branch should this release come from?" and wait.

If `production_branch` is set in config, use it.

If missing from config:
```
git branch -a
```
Treat a name as present if it appears as a local branch or as `origin/{name}` / `remotes/origin/{name}`.
- If only `master` exists → `production_branch` = `master`
- If only `main` exists → `production_branch` = `main`
- If **both** `master` and `main` exist → stop: "Both master and main exist. Set `production_branch` in `.dmx/config.md` or re-run `/dmx/init`."
- If neither exists → stop: "`production_branch` not set in config. Run /dmx/init to configure it."

If `source` equals `production_branch`, stop: "Integration and production branch are both `{source}` — trunk model. A release-merge PR is not needed; run /dmx/create-release version:{{version}} directly after drafting release notes."

## Step 2 — Load or generate release notes

Run `git fetch origin`, then check whether `.dmx/releases/{{version}}.md` exists on `origin/{source}` (`git show origin/{source}:.dmx/releases/{{version}}.md`). The notes have to be on `{source}` to be part of this PR.

If it does, store the content.

If it does not and the current branch isn't `{source}`, stop: "The release notes for {{version}} aren't on `{source}` yet. Check out `{source}` (`git checkout {source} && git pull`) and run this again, so they're drafted there."

Otherwise invoke the `dmx-draft-release-note` prompt with `version: {{version}}` and `source: {source}`. It will generate and save the file. Store its output.

From the release notes extract:
- **Executive summary** — the opening paragraph
- **Change entries** — from the `What's Changed` sections (Features, Bug Fixes, Improvements, Security, Chores)
- **Ticket references** — any `DM-NNN` or `#NNN` references from each entry
- **Type coverage** — whether Features, Bug Fixes, etc. are present (for Type of Change checkboxes)

## Step 3 — Build the merge PR body

Construct the PR body using the extracted content. This is the engineering team's review document — different audience from the release notes.

**Type of Change** — always mark `Release merge` with `[X]`. Mark others `[X]` only if represented in the release notes:

```markdown
## Merge `{source}` into `{config.production_branch}` — {{version}}

## Type of Change
- [X] Release merge
- {[X] or [ ]} New feature
- {[X] or [ ]} Bug fix
- {[X] or [ ]} Refactoring
- {[X] or [ ]} Security patch
- {[X] or [ ]} UI/UX improvement

## Description

{executive summary paragraph from the release notes}

This PR merges `{source}` into `{config.production_branch}` for the **{{version}}** release.

## What is fixed / implemented?

| **Ticket** | **Type** | **Summary** |
|---|---|---|
| {ticket ref or PR number} | {Feature / Bug fix / Improvement / Chore} | {one-line summary} |

One row per ticket or PR. Use ticket ref (DM-NNN or #NNN) when present, otherwise use PR number.

### Highlights

{bullet list with **bold** lead-ins, grouped by theme. 3–6 bullets. Derived from the What's Changed entries. Example: `* **Agent Manager:** Complete CRUD API with lifecycle management and avatar support.`}

## Additional Information

{Aggregate from release notes: new env vars, new packages, migrations, breaking changes, manual deploy steps. If none, write a brief sentence about the release impact instead of "None".}

## Screenshots (if applicable)

_N/A_

## Checklist

- [ ] I have added or updated relevant tests to cover the changes.
- [ ] I have performed a self-review of my code.
- [ ] My changes generate no new warnings or errors in development and production builds.
- [ ] I have verified the changes on multiple devices and platforms.
- [ ] Environment variables have been updated (if applicable).
- [ ] New packages have been installed and documented (if applicable).
```

Store this as `pr_body`.

## Step 4 — Verify integration is ahead of production

Run:
```
git fetch origin
git log origin/{config.production_branch}..origin/{source} --oneline
```

If this returns no commits, stop:
"No commits ahead of {config.production_branch} on {source} — nothing to release. Ensure all feature PRs for this release have been merged first."

## Step 5 — Check for an existing release-merge PR

Call `list_pull_requests` on `user-github`:
```
owner:  {config.owner}
repo:   {config.repo}
state:  open
base:   {config.production_branch}
head:   {config.owner}:{source}
```

If an open PR already exists, stop:
"A release-merge PR already exists: {existing PR URL}. Update the description there if needed rather than opening a duplicate."

## Step 6 — Create the pull request

Call `create_pull_request` on `user-github`:
```
owner:                 {config.owner}
repo:                  {config.repo}
title:                 Release | {{version}} — {source} → {config.production_branch}
body:                  {pr_body from Step 3}
head:                  {source}
base:                  {config.production_branch}
draft:                 false
maintainer_can_modify: true
```

## Step 7 — Return the result

```
Release merge PR created: {PR URL}

Notes: .dmx/releases/{{version}}.md

Next:
  - Share the PR with reviewers.
  - Once approved and merged, run /dmx/create-release version:{{version}}
```

## Guards

- Never merge the PR. Your job ends when the PR URL is returned.
- If `create_pull_request` fails because a PR already exists, extract the URL from the error and report it instead of failing.
