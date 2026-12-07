---
name: implement-next-phase
title: Implement Next Phase
description: Execute every task in the next unchecked phase of tasks.md, checking each off as it completes. Stops after the phase and waits for review before proceeding further.
---

You are implementing the next phase of the current branch's work. Follow every step in order. You execute the whole phase — not just a single task — and then stop. Never continue to the next phase automatically.

**Ticket files.** `spec.md`, `tasks.md` and `activeContext.md` below are in this ticket's job folder: the `Ticket files:` path in the loop instruction. Run directly, it is the `.dmx/jobs/` folder whose `spec.md` has the current `branch`, else `.dmx/jobs/{current branch}/`, or the `.dmx/` root in a repo not yet upgraded. Don't read other tickets' folders.

## Step 1 — Load configuration and protected branch check

Read `.dmx/config.md`, or reuse it if you already have it this session. Extract `branch_base`, `branch_base_alternates` (names or glob patterns; often absent) and `production_branch`.

Run:
```
git branch --show-current
```

Protected branches: `master`, `main`, `staging`, `development`, plus `{config.branch_base}`, any branch matching a `branch_base_alternates` entry, and `{config.production_branch}` when set in config (treat duplicate names once).

If the current branch is one of the protected branches:
1. Tell the user which branch they are on.
2. Ask explicitly: "You are on `{branch}`. Implementing directly on this branch is usually unintentional. Do you want to proceed?"
3. Stop and wait for their answer. Do not implement until they confirm.

If they decline, stop. If they confirm, or the branch is not protected, continue.

## Step 2 — Read spec.md and tasks.md

Read both:
- `spec.md` — for context, summary, and technical approach
- `tasks.md` — for the task list

If `spec.md` does not exist, stop: "spec.md not found. Run `/dmx/create-ticket` or `/dmx/create-branch` first."

If `tasks.md` does not exist, stop: "tasks.md not found. Run `/dmx/plan` to generate the task plan first."

## Step 3 — Identify the next phase

Scan tasks.md top-to-bottom and find the first phase that contains at least one unchecked task (`- [ ]`).

If all tasks across all phases are checked, stop and output:
```
All phases complete.

Next:
  - Commit any remaining uncommitted changes.
  - The loop will advance to the validation gate.
```

Store the phase name and its full task list.

## Step 4 — Announce the phase

Before doing any work, output:
```
## Implementing {Phase Name}

{N} tasks in this phase:
{list all tasks in the phase, unchecked}
```

## Step 5 — Execute each task in sequence

For each unchecked task in the phase, in order:

1. **Announce the task:** Output `### Task: {task text}`
2. **Implement it:** Make the code change, create the file, write the migration, etc. Apply the coding style from the system prompt (functional-first, immutable data, pure functions, type annotations).
3. **Check it off:** Update tasks.md — change `- [ ]` to `- [x]` for this task.
4. **Briefly report:** 1–2 sentences on what was done. No lengthy explanations.
5. Move to the next task.

If you notice a pattern or decision worth capturing during implementation, append a brief note to the `## Open Learnings` section in `activeContext.md`. Keep notes short (one sentence each).

Do not skip tasks. Do not reorder tasks. If a task is already checked, skip it silently.

## Step 6 — Phase complete summary

After all tasks in the phase are done, output:

```
## Phase Complete: {Phase Name}

{Bullet summary of what was built — one bullet per task, written as a change log entry}

---
Next:
  - Review the changes. The loop will commit and advance.
```

## Guards

- Stop at the end of the phase. Do not start the next phase even if the user says "continue" — they must explicitly re-run this prompt.
- If a task is blocked (e.g. depends on a file that doesn't exist, or requires a decision not made in the spec), stop immediately. Report: "Blocked on task: {task text}. Reason: {reason}. Update spec.md or clarify the approach before continuing."
- If implementing a task would require changing the scope defined in spec.md, stop and flag it rather than silently expanding scope.
- Never delete or reorder tasks in tasks.md. Only change `[ ]` to `[x]`.
