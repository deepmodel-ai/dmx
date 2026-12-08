---
name: status
title: Development Status
description: Show a snapshot of your in-progress tickets and open pull requests. Works with Jira, GitHub Issues, or no ticketing system.
arguments:
  - name: repo_only
    description: "If true, show only GitHub PR status and skip tickets. Defaults to false."
    required: false
---

GitHub calls in this skill go to `user-github`. When `.dmx/config.md` has `github_access: gh`, or that server isn't connected, run the `gh` equivalent from the dmx rule's **GitHub access** table instead.

You are generating a development status report. Follow every step in order.

## Step 1 — Load project configuration

Read `.dmx/config.md`, or reuse it if you already have it this session. Extract:
- `ticketing` → `none` | `jira` | `github-issues`
- `branch_base` → integration branch (default diff base for feature work)
- `branch_base_alternates` → other branches tickets may start from, as names or glob patterns (often absent)
- `production_branch` → production branch (hotfixes, releases, tags)
- `owner`, `repo` → GitHub coordinates (fall back to parsing `git remote get-url origin`)
- `cloud_id`, `project_key` → Jira coordinates (only needed when ticketing is `jira`)
- `github_username` → GitHub username (only needed when ticketing is `github-issues`)

If it doesn't exist, stop: "Project configuration not found. Run /dmx/init to set up this project."

If `branch_base` is missing from config, stop: "`branch_base` not set in config. Run /dmx/init to configure it."

## Step 2 — Resolve defaults

- If `{{repo_only}}` was not provided, use `false`.

## Step 3 — Fetch current user info

**If `ticketing` is `jira`** and `{{repo_only}}` is false:
Call `atlassianUserInfo` on `user-atlassian`. Extract `account_id` and `displayName`.

**All others:** Skip.

## Step 4 — Fetch in-progress tickets

Skip if `{{repo_only}}` is `true` or `ticketing` is `none`.

**If `ticketing` is `jira`:**
Call `searchJiraIssuesUsingJql` on `user-atlassian`:
```
cloudId:    {config.cloud_id}
jql:        project in ({config.project_key} and every project in jira_projects, when set) AND assignee = currentUser() AND status in ("In Progress", "In Review") ORDER BY updated DESC
fields:     ["summary", "status", "issuetype", "priority", "updated"]
maxResults: 25
```

**If `ticketing` is `github-issues`:**
Call `list_issues` on `user-github`:
```
owner:    {config.owner}
repo:     {config.repo}
state:    open
assignee: {config.github_username}
```
Filter to issues with label `in-progress` or `in-review`. When `github_issue_repos` is set in `.dmx/config.md`, do the same for each listed repo and show each issue as `owner/repo#number`.

## Step 5 — Fetch open pull requests

Run `git remote get-url origin` to confirm owner/repo if not in config.

Call `list_pull_requests` on `user-github`:
```
owner:     {config.owner}
repo:      {config.repo}
state:     open
per_page:  50
```

## Step 6 — Detect the current branch

Run `git branch --show-current`.

Find the current ticket's job folder: the folder in `.dmx/jobs/` whose `spec.md` frontmatter `branch` is the current branch. If there is none, use `.dmx/jobs/{branch}/` when that folder exists, else leave it out of the report.

In a repo with components (`.dmx/components/` exists), also call `get_context` on `user-dmx` and keep its `waiting_counts`: how many learnings wait in merged tickets for each owner.

## Step 7 — Assemble the report

```
# Development Status — {repo}
Current branch: {branch}
{if a job folder was found:} Ticket files: .dmx/jobs/{job_id}/ (spec.md, tasks.md, activeContext.md)

---

## My Tickets
{if ticketing is none or repo_only: (ticketing disabled — showing PRs only)}

{for each Jira ticket:}
  [{IN PROGRESS|IN REVIEW}] {KEY} — {summary}
  https://{config.atlassian_domain}.atlassian.net/browse/{KEY}

{for each GitHub issue:}
  [{IN PROGRESS|IN REVIEW}] #{number} — {title}
  {html_url}

{if none found: (no tickets currently In Progress or In Review)}

---

## Open Pull Requests in {repo}
{for each PR:}
  #{number} {title}
  Branch: {head.ref} → {base.ref}
  Author: {user.login}
  Opened: {created_at as Month D, YYYY}
  URL: {html_url}
  {[DRAFT] if draft} {[APPROVED] if approved}

{if none: (no open pull requests)}

---

{in a repo with components, if waiting_counts is not empty:}
## Learnings waiting for their owner
{for each owner, count:}
  {owner}: {count} (run /dmx/update-memory {owner})

---

## Local Branch Summary
{if current branch is not a protected branch (`master`, `main`, `staging`, `development`, `{config.branch_base}`, a branch matching a `branch_base_alternates` entry, or `{config.production_branch}`):}
Commits ahead of {base}: {count from `git log origin/{base}..HEAD --oneline | wc -l`, where `base` is the `base` in the ticket's `spec.md` frontmatter, else `branch_base`}
Integration branch: {config.branch_base}
Production branch:  {config.production_branch or "(not set — re-run /dmx/init)"}
```

Output only the block above. No commentary.
