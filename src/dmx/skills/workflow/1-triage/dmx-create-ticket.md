---
name: create-ticket
title: Create Ticket — Start New Work
description: Takes a short task description, reads project context from the memory bank, creates a ticket, creates a branch, checks it out, and scaffolds a spec.md pre-filled with project context. One command to go from idea to ready-to-implement.
arguments:
  - name: task
    description: Short description of the work. Can be a feature, bug, story, or chore — type is inferred.
    required: true
  - name: type
    description: "Override the inferred branch/ticket type. Accepted values: feature, bug, chore. Inferred from task description if omitted."
    required: false
  - name: priority
    description: "Jira priority. High, Medium, Low. Defaults to Medium. Ignored for other providers."
    required: false
---

GitHub calls in this skill go to `user-github`. When `.dmx/config.md` has `github_access: gh`, or that server isn't connected, run the `gh` equivalent from the dmx rule's **GitHub access** table instead.

You are starting a new piece of work. Follow every step in order.

## Step 1 — Load project configuration

Read `.dmx/config.md`, or reuse it if you already have it this session. Extract:
- `ticketing` → `none` | `jira` | `github-issues`
- `workflow` → `freestyle` | `sdlc`
- `branch_base` → integration branch (the default base: tickets are cut from it and their PRs target it)
- `branch_base_alternates` → other branches tickets may start from, as names or glob patterns such as `release/*` (often absent)
- `production_branch` → production branch (when set in config; used in behind-production guard)
- `atlassian_domain`, `cloud_id`, `project_key` → Jira coordinates (only when ticketing is `jira`)
- `owner`, `repo` → GitHub coordinates

If it doesn't exist, stop: "Project configuration not found. Run /dmx/init to set up this project."

## Step 1b — Choose the ticket's base

The base is the branch this ticket is cut from and its PR targets.

- If the loop runtime instruction that invoked this skill names a `Base branch:`, that is `base`.
- Otherwise run `git rev-parse --abbrev-ref HEAD`. If the current branch is `branch_base`, or matches a `branch_base_alternates` entry (`*` matches any characters), `base` is the current branch. Otherwise `base` is `branch_base`.

If `base` is not `branch_base` and the request doesn't already say the work belongs on `{base}` (by naming that branch or what it's for, such as its release), say so and wait before creating anything:
```
This ticket will be cut from `{base}`, and its PR will target `{base}` rather than `{config.branch_base}`.
Continue? (y / n)
```
On `n`, stop: "Check out the branch this work belongs on (`git checkout {config.branch_base}` for general work), then run this again."

## Step 2 — Verify the repo has at least one commit

Run:
```
git rev-parse --verify --quiet HEAD
```

If this fails (non-zero exit, no output — an unborn `HEAD`, meaning zero commits exist yet), stop before creating anything:
```
This repository has no commits yet. Creating a ticket branches from `{base}`
on GitHub, which requires at least one commit to exist first.

Commit something first, e.g. the files /dmx/init just wrote:
  git add .
  git commit -m "chore: initialize project"
  git push -u origin HEAD

Then run /dmx/create-ticket again.
```

Do not proceed to Step 3 in this case, even if `{{task}}` was provided.

## Step 3 — Read project context

Read the following memory bank files:
- `.dmx/projectbrief.md` — project goals and scope
- `.dmx/systemPatterns.md` — architecture, patterns, component relationships
- `.dmx/techContext.md` — stack, dependencies, constraints

If `.dmx/` does not exist, stop: "Memory bank not found. Run /dmx/init to set up this project."

Store this context. It will inform the ticket content, technical approach, and spec questions.

## Step 4 — Infer type

If `{{type}}` was provided, use it. Accepted values: `feature`, `bug`, `chore`.

If not provided, infer from `{{task}}`:
- Signals for **bug**: "fix", "broken", "error", "crash", "fails", "incorrect", "regression", "not working"
- Signals for **chore**: "update", "upgrade", "refactor", "clean up", "remove", "deprecate", "migrate", "dependency", "rename"
- Default to **feature** for anything else

Store as `branch_type` (`feature` | `bug` | `chore`).

For Jira `issueTypeName` mapping: `feature` → `Story`, `bug` → `Bug`, `chore` → `Task`.
For GitHub Issues label: use `branch_type` as-is.

## Step 5 — Draft ticket content

Using `{{task}}` and the project context from Step 3, generate a `summary` and `description`.

### Summary
Single sentence, max 80 characters, imperative present tense, capital first letter, no trailing period. Specific enough that scope is clear without reading the description.

Use project context to make it precise — name the affected module, service, or component if inferable.

Examples:
- `Add rate limiting to the public inference endpoint`
- `Fix null pointer in auth token refresh when session expires`
- `Migrate user service from SQLAlchemy 1.x to 2.x`

### Description
```markdown
## Context
{1–3 sentences: why this work is needed. Use project context to explain how it fits the system.}

## What Needs to Be Done
{Concrete bullet list. Informed by system patterns — name specific files, services, or layers where known.}
- ...

## Acceptance Criteria
{Verifiable, testable conditions for Done.}
- [ ] ...

## Notes
{Optional: constraints, dependencies, or integration points visible from project context.}
```

Rules: write for the implementer. For bugs, lead with observed vs expected behaviour. Acceptance criteria must be independently verifiable.

## Step 6 — Create the ticket

**Destination** (GH-92). When `.dmx/config.md` has `jira_projects` or `github_issue_repos`, or a component sets `ticket` in its `component.yaml`, decide the ticket's components first (see **Components.** in the spec step), then call `ticket_destination` on `user-dmx` with `requested` set to the project or repo the developer named, if any, and `components` set to those components. If `blocked` is set, show it and ask which allowed destination to use. If `confirm` is true, ask its `question` and wait; when the developer picks another, call it again with that as `requested`. Then use its `target`: as `projectKey` for Jira, or as `owner` and `repo` for GitHub, with its `labels` added to the issue's labels. For a GitHub repo other than the default, store `ticket_ref` as its `short_ref` with the number filled in (such as `ledger-issues-7`), use that in the branch name in place of `gh-{number}`, add `issue_repo: {target}` to the spec frontmatter after `ticket`, and refer to the issue by its `full_ref` (such as `acme/ledger-issues#7`). Otherwise everything below applies unchanged.

**If `ticketing` is `jira`:**

Call `atlassianUserInfo` on `user-atlassian` to get `account_id`.

Call `createJiraIssue` on `user-atlassian`:
```
cloudId:              {config.cloud_id}
projectKey:           {config.project_key}
issueTypeName:        {Jira type from Step 4}
summary:              {summary}
description:          {description}
assignee_account_id:  {account_id}
contentFormat:        markdown
additional_fields:
  priority:
    name: {priority — default Medium}
```
Store `ticket_ref` = returned key (e.g. `DM-1667`).
Store `ticket_url` = `https://{config.atlassian_domain}.atlassian.net/browse/{ticket_ref}`.

---

**If `ticketing` is `github-issues`:**

Call `create_issue` on `user-github`:
```
owner:   {config.owner}
repo:    {config.repo}
title:   {summary}
body:    {description}
labels:  ["{branch_type}"]
```
Store `ticket_ref` = `gh-{number}`.
Store `ticket_url` = `{html_url}`.

---

**If `ticketing` is `none`:**

No ticket is created. `ticket_ref` = `none`. `ticket_url` = none.

## Step 7 — Construct the branch name

Slugify the summary:
- Lowercase, hyphens for spaces, remove special characters, collapse consecutive hyphens, then cut to at most 40 characters at a hyphen, so no word is split

| Provider | Format | Example |
|---|---|---|
| `jira` | `{branch_type}-{ticket_ref_lowercase}-{slug}` | `feature-dm-1667-add-rate-limiting` |
| `github-issues` | `{branch_type}-gh-{number}-{slug}` | `feature-gh-123-add-rate-limiting` |
| `none` | `{branch_type}-{slug}` | `feature-add-rate-limiting` |

## Step 8 — Create the remote branch and check out locally

Call `create_branch` on `user-github`:
```
owner:       {config.owner}
repo:        {config.repo}
branch:      {branch_name}
from_branch: {base}
```

If the branch already exists, stop: "Branch `{branch_name}` already exists on origin."

Run:
```
git fetch origin
git checkout {branch_name}
```

## Step 9 — Scaffold spec.md

Write the ticket's `spec.md` in its job folder: the `Ticket files:` path in the loop runtime instruction that invoked this skill, or `.dmx/jobs/{job_id}/spec.md` when run directly, where `{job_id}` is `{ticket_ref}` when it is a real ticket id, else `{branch_name}`. Create the folder if needed. Do not write `.dmx/spec.md`.

**Components.** When `.dmx/components/` exists, the `components` line lists the components this ticket is about, by the names of their folders in `.dmx/components/`. Choose them from the request and the ticket drafted in Step 5, using each `component.yaml`'s `description` and `paths`. If it is unclear which, ask the developer before writing the spec. Write `components: []` for a ticket about repo-wide files only. Leave the line out when the repo has no `.dmx/components/` folder.

```markdown
---
ticket: {ticket_ref or ""}
branch: {branch_name}
base: {base}
summary: {summary}
ticketing: {ticketing}
components: [{component ids}]
---

# {summary}

**Ticket:** {ticket link or "(no ticketing system)"}
**Type:** {branch_type}
**Branch:** {branch_name}
**Base:** {base}

---

## Context
{From ticket description Step 5 — why this work is needed in this project}

## Scope
{Bullet list of what is included. Use project patterns to name specific layers, services, or files.}
- ...

## Out of Scope
{Anything explicitly excluded. Flag anything that might seem in scope but isn't.}

## Technical Approach
{Draft a starting point using systemPatterns.md and techContext.md:
 - Which layer(s) of the system are affected
 - Which existing patterns apply (e.g. "follows the repository pattern used in other services")
 - Any known constraints from techContext (e.g. "must use the existing Redis client, not a new connection")
 Leave a TODO if the approach is genuinely unknown.}

---

## Questions
<!-- Answer each question before running /dmx/plan. -->

{2–5 clarifying questions grounded in this project's architecture and stack. Do not ask generic questions.
 Focus on:
  - Design decisions specific to how this codebase is structured
  - Integration points with components named in systemPatterns.md
  - Edge cases relevant to the tech stack in techContext.md
  - Scope boundaries that could expand silently}

1. {Question}
   Answer:

2. {Question}
   Answer:
```

**Ticket link format:**
- Jira: `[{ticket_ref}]({ticket_url})`
- GitHub Issues: `[#{number}]({ticket_url})`
- none: _(no ticketing system)_

When `ticketing` is `none`, omit `ticket` from frontmatter.

## Step 10 — Transition to In Progress

**If `ticketing` is `jira`:**
Call `getTransitionsForJiraIssue` on `user-atlassian`. Find `In Progress`. Call `transitionJiraIssue`.

**If `ticketing` is `github-issues`:**
Call `update_issue` on `user-github` to add label `in-progress`:
```
owner:        {config.owner}
repo:         {config.repo}
issue_number: {number}
labels:       ["in-progress"]
```

**If `ticketing` is `none`:** Skip.

## Step 11 — Return the result

```
{if ticketing ≠ none} Ticket: {ticket_ref} — {summary}
{if ticketing ≠ none} URL:    {ticket_url}
Branch: {branch_name} (from {base})
Spec:   .dmx/jobs/{job_id}/spec.md
```

Then:
```
Spec is pre-filled with project context. Review it:
  1. Fill in the Technical Approach if left incomplete.
  2. Answer the Questions.
```

## Guards

- Do not create a ticket with a summary longer than 80 characters. Shorten it first.
- If ticket creation fails (API error), stop before creating the branch. Surface the full error.
- If `base` is `branch_base` and appears far behind `{config.production_branch}`, warn: "Base branch may be behind the production branch — consider syncing before branching."
- Never use for hotfixes to `production_branch`. If `base` is `branch_base` and `{{task}}` contains "hotfix" or "production incident", stop: "Use /dmx/hotfix for production incidents." A fix started from another base, such as a release branch, is an ordinary ticket.
