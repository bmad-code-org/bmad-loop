# Recovering paused runs

A run pauses when it needs a human: an escalation, an environment fault, a merge-back that failed, or a gate. This guide shows how to find out why a run paused and which command clears each pause. Deferred-work pauses (hard gates, ledger faults, migration) are covered in the [sweep guide](sweep-guide.md).

## Where a pause shows up

- **Notification.** A desktop notice (`[notify] desktop`, default on) and a line appended to `.bmad-loop/runs/<run-id>/ATTENTION` (`[notify] file`, default on). If neither channel works, the run warns that no alert channel is configured. Displayed text is capped at 2000 characters; the full reason is in `journal.jsonl`.
- **`bmad-loop status <run-id>`** shows the pause stage, the paused story and the reason. A parked attempt's recovery ref appears as `[ref]` (`preserve_ref` in `status --json`). A run with no pause stage and a story still escalated prints `escalated: story '<key>' awaiting resolve — bmad-loop resolve <id>`.
- **The TUI** shows the same, and its keys launch the commands below: `R` resolve, `V` re-verify, `e` resume, `p` review the paused run.

| Pause stage                           | Cause                                                                                                                                                                                                                                                                                                                                                                                                | Clear it with                                                                                                                 |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `escalation`                          | a CRITICAL escalation, or a story still escalated at run end; with no pause stage, a story a resume left escalated                                                                                                                                                                                                                                                                                   | [`bmad-loop resolve`](#resolving-an-escalation)                                                                               |
| `environment`                         | an environment probe failed before a session launched                                                                                                                                                                                                                                                                                                                                                | fix the environment, then `bmad-loop resume` ([details](#environment-faults))                                                 |
| `story-gate`                          | a ledger `gate:`, or a ledger that cannot be read; in tickets mode also a `tickets.toml` that cannot be read for its `v6_key` claims while an unlanded entry carries a v6 story-key gate                                                                                                                                                                                                             | see the [sweep guide](sweep-guide.md#hard-gates)                                                                              |
| `spec-approval`, `epic-boundary`      | a configured gate or a retrospective                                                                                                                                                                                                                                                                                                                                                                 | `bmad-loop resume`                                                                                                            |
| `plan-checkpoint`, `story-checkpoint` | a stories- or tickets-mode checkpoint                                                                                                                                                                                                                                                                                                                                                                | `bmad-loop resume`                                                                                                            |
| `ticket-hitl`, `ticket-refine`        | tickets mode: the next ticket is a hitl ticket, or needs refining                                                                                                                                                                                                                                                                                                                                    | build or refine it, then `bmad-loop resume`                                                                                   |
| `ticket-tree`                         | tickets mode: the active initiative changed, `tickets.py` failed (including a park, a post-rollback re-arm, or a `done` or park mark owed after the code landed), only tickets the run did not start are in the way, the initiative folder has uncommitted changes, worktree isolation would drop a gitignored plan from the unit's commit, or a resumed unit's binding went stale (`binding-moved`) | fix the tree, or commit or stash the changes, then `bmad-loop resume`                                                         |
| `epic-boundary` (tickets)             | tickets mode: an epic this run finished reaches its one closure pause, its retrospective verdict is `rejected`, or a later ticket waits on an epic that is not closed                                                                                                                                                                                                                                | `bmad-loop resolve`, or close the epic with bmad-agent-po, then `bmad-loop resume` ([details](#epic-closure-in-tickets-mode)) |
| `worker-drain`                        | a parallel tickets run: a worker run paused, died, was stopped or could not be adopted, or the policy changed mid-run (the run drained first); or its unlanded parallel units need an `[scm]` config that can land them                                                                                                                                                                              | [Parallel integration failures](#parallel-integration-failures)                                                               |

### Epic closure in tickets mode

Before each pick and at run end, a tickets run checks the epic table. An open epic counts as finished once every ticket is `built`, `done` or `dropped`. If this run committed one of its tickets, the epic gets its retrospective: under `gates.retrospective = "auto"` the run dispatches `/bmad-retrospective -H <epic-slug>` and commits only its `<epic-slug>-retrospective.md`. A valid document already on disk counts as done. `notify` and `never` run no session. The run records the document's `verdict` (or `unknown`) and pauses at `epic-boundary`. bmad-loop never writes the epic's file. To close the epic:

1. `bmad-loop resolve <run-id>` (TUI: `R`, or **Close with bmad-agent-po** in the epic-closure viewer). bmad-agent-po opens in your terminal on its closure check, with a prompt that names the epic file, the retrospective and its verdict, and where to commit.
2. Set the epic to `done` or `dropped`, commit it, and exit the agent.
3. bmad-loop checks the result itself and ignores the session's exit code. The epic must read `done` or `dropped`, and its epic folder must hold no uncommitted change (in the store repository for T3 and T4; an unversioned store is not checked). Changes outside the epic folder are not checked. On a pass it journals `epic-close-verified` and asks `resume run <id>?`. If the resumed run finishes a child of a parent initiative, the chain goes on to the next child.

`--no-interactive` runs no session: it only checks an epic you closed and committed yourself. Use it when the dev CLI has no interactive mode (opencode). `--resume` skips the confirm, `--no-resume` stops after the check and prints `resume when ready: bmad-loop resume <id>`, and `--story` must name the paused epic. A declined confirm exits 0, still paused. The mode flags (`--restore-patch`, `--adopt-branch`, `--reverify`, `--abandon`, `--at-reset`) keep their refusal on this pause. Resolve exits 1 and leaves the run paused when:

- the closure does not check out: it prints what is missing and journals `epic-close-unverified`;
- the pause names no epic, or the epic's retrospective has not run or is not committed: the refusal names the step to take, then `bmad-loop resume`;
- the dev CLI's skill tree has no bmad-agent-po, or the dev CLI has no interactive mode: close the epic by hand, then use `--no-interactive`;
- the run's store cannot be checked (no recorded store layout, or a tree that cannot be read);
- the code root (`repo_root`) changed during the session.

The session is journaled as `epic-close-session-start` and `epic-close-session-end` (with its exit code). Instead of resolving, you can also close the epic with bmad-agent-po yourself, commit it, and run `bmad-loop resume <run-id>`.

A `rejected` verdict pauses the run again at every pick while the epic stays open. Fix-up tickets added to the epic are built first. Any other verdict pauses once: a resume past an epic still open journals `epic-closure-not-recorded` and goes on.

## Escalations

Escalations come in two severities:

- **CRITICAL**: the story moves to `escalated`, `story-escalated` is journaled, you get a `CRITICAL escalation: <story>` notice, and the run pauses at `escalation`.
- **PREFERENCE**: journaled as `preference-escalation`; the run continues.

Some escalation pauses are not a contradiction in the spec, and their notices say so by reason:

| Reason starts with                      | Notice title                            | Cause                                                                                                               |
| --------------------------------------- | --------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `parked:`                               | `Paused (parked prompt): <story>`       | the session waited on a prompt only a human should answer                                                           |
| `no work produced:`                     | `Paused (no work): <story>`             | a dev, review, fix, triage, migration or blocking-workflow session ended without producing work                     |
| `usage limit:`                          | `Paused (usage limit): <story>`         | the coding CLI hit a [usage limit](#usage-limit-pauses)                                                             |
| `hook channel silent:`                  | `Paused (hook channel silent): <story>` | no hook event reached a timed-out or stalled session: see [Silent hook channel pauses](#silent-hook-channel-pauses) |
| `session failed:`                       | `Paused (session failed): <story>`      | a sweep triage or migration session that never completed used up its attempts                                       |
| `adopt rejected:`                       | `Paused (adopt rejected): <story>`      | a sweep refused a [confirmed triage adoption](#adopt-a-silent-triage-attempts-result) when it resumed               |
| `environment fault:`, or a verify fault | `Paused (environment fault): <story>`   | an [environment fault](#environment-faults) during the story                                                        |

Every other reason keeps the `CRITICAL escalation: <story>` title. Fix the cause (answer or dismiss the prompt, check the CLI's login, credits or permission mode), then resolve as below.

A story stays escalated until you resolve it. A plain `bmad-loop resume` warns `story '<key>' is still escalated — resume skips it`, skips it and runs the rest of the queue, then pauses again with `story '<key>' is still escalated — run bmad-loop resolve <id>`. A run is never marked finished while a story is escalated. A resume clears the pause before its engine starts, so an engine that exits before run end (killed, stopped, crashed) leaves the run with no pause stage and the story still escalated; resolve it the same way.

### A review revoked the sign-off

A review session that disagrees with the dev pass escalates as a contradiction instead of burning review cycles:

- **sprint-status mode:** the orchestrator advanced the board to `done` after dev verified, and the review wrote it back to an earlier stage while the spec stayed `done`;
- **tickets mode:** the review entered on a plan a human had already accepted (`done`) and finalized it at `built`. A review that leaves its plan before `built` (`in-review`, `in-progress`) has not finished, so it is not a contradiction: the review loop runs another cycle.

The reason names both sides. The work is kept: uncommitted in the checkout, or on the unit's worktree branch under isolation. Editing the board or plan back to `done` and running `bmad-loop resume` does not clear it: the story stays escalated and the run pauses again. Either:

- **Finish the work and re-arm.** Commit what you want kept, then `bmad-loop resolve <run-id>` ([re-arm](#re-arm-with-the-resolve-agent)). In place, commit in the checkout: the re-drive resets uncommitted changes onto a preserve ref. Under isolation, commit on the run's target branch in the main checkout: the re-drive discards the kept worktree and its branch and cuts a fresh one from the target branch, so commits left only on the kept branch do not reach it. The story re-drives from `ready-for-dev` with its attempt and review budgets reset.
- **Accept the kept branch** (worktree isolation only): `bmad-loop resolve <run-id> --adopt-branch` ([details](#adopt-the-kept-branch)) commits and merges the work as is and advances the board or plan itself. Review and the story's own `[verify]` pass are not re-run; `[verify]` still runs on the integration candidate per `[scm] verify_candidate`.

## Resolving an escalation

`bmad-loop resolve <run-id>` works on a run paused at `escalation`, or on an unfinished run with no pause stage and a story still escalated, whose engine is not running. A tickets run paused at `epic-boundary` gets the [epic-close resolve](#epic-closure-in-tickets-mode) instead. Any other pause stage, a finished run, and a sweep with no pause stage are refused. `--story <key>` picks a story other than the default: the paused story, or with no pause stage the first escalated one (`--story` must then name an escalated story). By default it asks before it re-arms and then resumes the run itself:

- `--resume` re-arms and resumes without asking.
- `--no-resume` only re-arms and prints `resume when ready: bmad-loop resume <id>`.
- `--force` proceeds when the engine's liveness cannot be verified. A running engine always blocks: run `bmad-loop stop <run-id>` first.

`--restore-patch`, `--adopt-branch`, `--adopt-result`, `--reverify` and `--abandon` are mutually exclusive.

### Re-arm with the resolve agent

1. `bmad-loop resolve <run-id>` (TUI: `R`). An interactive resolve agent starts with the escalation and the frozen spec.
2. Work through the problem with the agent until the spec is correct, then exit the agent.
3. Answer `re-arm <story> and resume run <id>?`. `y` resets the story to `pending` and its spec to `ready-for-dev`, and resumes. `N` leaves the run paused.

If the agent exits without writing a resolution, resolve says `no resolution recorded for <story>` and still asks. Answer `N` to stay paused.

### Re-arm after fixing the spec yourself

1. Edit the frozen spec. Under worktree isolation, commit the edit.
2. `bmad-loop resolve <run-id> --no-interactive`. No agent runs. Answer the re-arm prompt, or pass `--resume`/`--no-resume`.

Use this path too when the dev CLI has no interactive mode.

### Restore an intent-gap patch

When an escalation names a saved patch (in the spec's `## Auto Run Result`), you can re-apply it instead of re-implementing:

1. `bmad-loop resolve <run-id> --no-interactive --restore-patch <path>`. (The resolve agent can record the same choice as `restore_patch` in `resolution.json`.)
2. The spec is re-armed to `in-review` and the patch re-applied, so the re-drive resumes at review. A patch that does not apply escalates again.

In-place runs only: it is refused under worktree isolation, for a task with a worktree, and for a story with no recorded spec.

### Resolve in tickets mode

A tickets run's frozen spec is the ticket's plan, and its intent is the plan's `<intent-contract>` block. The resolve agent's context adds a `tickets` block: the ticket's ref, the plan's status and blocked reason, and an excerpt of its `## Auto Run Result`.

The re-arm moves the plan through `tickets.py mark` (reason `rearm`): to `ready-for-dev`, or `in-review` for a restore. This clears the plan's `blocked_*` fields. A move the plan transition table refuses aborts the re-arm, and the ticket stays escalated. An aborted re-arm puts the plan back byte for byte.

build-auto saves an intent-gap patch beside the plan as `<plan>.patch`. The re-arm moves it to the run's `restore/` directory either way, because a patch left in the tree fails the re-drive's clean-tree check. A restore that names the patch latches the moved copy. A later `--restore-patch` naming the original path finds the copy.

### Adopt the kept branch

Under worktree isolation, when the escalation was a false alarm and the kept branch is good:

1. `bmad-loop resolve <run-id> --adopt-branch [--story <key>]`. A warning says that review, `pre_commit_gate` and the story's own `[verify]` pass are **not** re-run, and that `[verify]` still runs on the integration candidate per `[scm] verify_candidate`.
2. Confirm `adopt kept branch …?`, or pass `--resume`/`--no-resume`.
3. On resume the branch is committed and landed on the target, and the story becomes `done` (or `awaiting-operator` if it declared operator actions). No session runs.

Refused for sweep runs, when there is no kept worktree or branch, when the worktree directory is gone, and when there is no spec. Not offered in the TUI.

<a id="resolve-reverify"></a>

### Re-verify kept work

When a story was deferred, or escalated by an environment fault, and its work is sound, replay its verification instead of re-implementing it:

1. Fix the environment first (container, database, credentials).
2. `bmad-loop resolve <run-id> --reverify` (TUI: `V`, which also lists other deferred worktree units). For a worktree unit, add `--story <key>`; that works under any pause stage.
3. Read the summary: the target, HEAD and baseline, and a warning that commits and changes made since the pause go into the story's squashed commit. Confirm, or pass `--resume`/`--no-resume`.
4. On resume, the `[verify]` commands re-run on the kept work. On a pass the story is reviewed per policy and committed (a unit is merged). A failure is never retried: a deferred story is deferred again with `reverify failed: …`, and an escalated story (or an environment fault or contradiction) pauses with that reason.

No dev session and no resolve agent run. `--reverify` is refused, with the run unchanged and the remedy named, when:

- it is a sweep run;
- the escalation is not an environment fault a replay can clear (use plain `resolve`);
- there is no completed dev result, or the latest dev session failed or was partial;
- an in-place story is not the one the run stopped on, or a later story was already picked;
- the baseline is not an ancestor of HEAD, or nothing sits above the baseline (the attempt was rolled back);
- a worktree unit's worktree is gone, on the wrong branch, or has nothing above its baseline.

Plain `resolve` on a deferred story points you here: `to re-verify its kept work: bmad-loop resolve <id> --reverify`.

<a id="resolve-reverify-finished"></a>

### Replay a finished run's kept unit

A finished worktree run can keep deferred units. To replay one:

1. Check out the run's target branch in the main checkout and make sure it is clean.
2. `bmad-loop resolve <finished-run> --reverify --story <key>`. `--story` is required. Not available for stories-mode runs.
3. Confirm. A new replay run is created and borrows the unit's worktree where it stands, in the finished run. Verification replays, review follows policy, and the unit merges into the target branch. The original run stays finished, and is held against `clean`, `delete` and `archive` until the replay run finishes.
4. If the replay run pauses at `escalation` (journaled `replay-merge-refused`) because the story is already `done`, close it with `--abandon` (below). If the board could not be read, fix it, then `bmad-loop resolve <replay-run> --adopt-branch`.

Replay before the next `run` or `sweep` starts: `[cleanup] auto_clean_on_finish` (default on) reclaims kept worktrees of finished runs.

### Abandon a replay run

When an escalated replay run is no longer needed:

1. `bmad-loop resolve <replay-run> --abandon`. `--no-interactive` skips the confirm. Do not combine it with `--resume` or `--no-resume` (usage error).
2. The unmerged changes are parked on `refs/attempt-preserve-dirty/<run>-<head8>-abandon` and the printed ref names it. The worktree is removed from the finished run that holds it, an integration candidate kept from a failed compose is discarded, the branch is kept, and the run is recorded finished. The board, the ledger and the original run are untouched.
3. Copy the ref to a branch if you need it longer than `scm.preserve_keep` keeps it.

Refused on a run that is not a replay run, a story that is not escalated, or a story with no kept unit.

### When resolve does not resume

- `NOT resuming in this gesture — …`: the story is re-armed, but the correction must reach the re-drive first. Do what the line says (commit the corrected spec on the named branch, correct it in the main checkout, or restore the recorded spec path), then `bmad-loop resume <run-id>`.
- `the escalation for <story> changed while resolve was in progress — not re-arming`: the run moved on. Check `bmad-loop status` and start over.
- `run <id> is still live — stop it first`: run `bmad-loop stop <run-id>`; `--force` does not help.
- `run <id>: engine may still be live (unverifiable pid) — refusing to re-arm …`: confirm the engine process is gone, then re-run with `--force` (`stop` cannot clear an unverifiable pid).

## Preserved attempts

Before work is reset, bmad-loop parks it on git refs:

| Ref                                        | Holds                                                                                                              |
| ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------ |
| `attempt-preserve/<run>-<tip8>` (a branch) | an attempt's commits above the baseline                                                                            |
| `refs/attempt-preserve-dirty/<run>-…`      | a snapshot commit of uncommitted work, of an abandoned replay unit, or (`-recut`) a re-cut parallel unit's attempt |
| `refs/merge-preflight-preserve/<sha>`      | your edits in the main checkout restored before a merge-back                                                       |

`scm.preserve_keep` (default 20) is the number of refs kept per family. Older ones are pruned when a run starts; `0` keeps them all. Copy a ref to a branch to keep it for good.

To recover work:

1. Inspect: `git log --oneline <baseline>..attempt-preserve/<run>-<tip8>`, or `git diff <snap>~1 <snap>` for a dirty snapshot.
2. Restore after the run has stopped. For an in-place defer, the notice gives the exact line: `git -C <root> merge --no-edit <preserve_ref>`. It merges rather than fast-forwards because the branch has moved past the reset point (the defer's ledger commit and any later stories); if the ledger conflicts, keep the entries you want. Otherwise `git cherry-pick <sha>` or `git restore --source=<snap> -- <path>`.
3. If a preserve step failed, the ATTENTION line gives a `git branch <name> <head>` to run before `git gc` prunes the commits, or points you to the reflog. A failed snapshot of uncommitted work means that work was not saved.

### Manual rollback pause

In place, `[scm] rollback_on_failure` defaults to `false`: instead of resetting, a failed attempt pauses with an `ACTION REQUIRED` notice and the tree as it was. To recover:

1. Save the work: `git -C <root> branch my-rescue HEAD`, or `git -C <root> diff > rescue.patch` plus any new untracked files.
2. Check whether any of it was merged, pushed or opened as a PR.
3. `git -C <root> reset --hard <baseline>` and remove leftover untracked files.
4. `bmad-loop resume <run-id>`.

To keep the commits instead, check `git log --oneline <baseline>..HEAD` (a `chore(deferred-work): engine bookkeeping before …` commit is the run's own ledger record, not the session's work), then run `bmad-loop resume <run-id> --accept-baseline`. It adopts everything at HEAD as the new baseline of each in-place story the resume restarts, and treats every current untracked file as pre-existing. Uncommitted tracked changes still go through the normal rollback. You do not need it right after `resolve` (the re-arm already advances the baseline), but commits you made after `resolve --no-resume` do.

## Plateau-defer

When a story runs out of budget without a CRITICAL reason (`[limits] max_dev_attempts`, default 2; `[limits] max_review_cycles`, default 3; or a review timeout with `[review] on_timeout = "defer"`), it is deferred and you get a `story deferred: <story>` notice. What happens next depends on where the attempt ran:

- **In place, `[scm] rollback_on_failure = false` (the default), with attempt work in the tree:** the tree is not rolled back and the run pauses for a [manual rollback](#manual-rollback-pause). The notice points to `bmad-loop resolve <run-id> --reverify` for the kept work.
- **In place with `rollback_on_failure = true`, or a clean tree:** the attempt is parked and reset, its spec is stashed under the run's `deferred/<story>/`, the deferred-work ledger is restored, and the run continues. When that restore leaves a git-visible ledger changed, the engine tries to commit it as `chore(deferred-work): restore ledger after deferring <story>` (a gitignored or unchanged ledger gets no commit; a failed commit is journaled as `engine-ledger-commit-failed`). The notice gives the recovery ref and the `git merge --no-edit` line that restores it (marked commits-only when the uncommitted part could not be saved).
- **Under worktree isolation:** the unit's branch is kept, the run continues, and the notice names the branch plus any earlier attempt's ref.

To finish a deferred story, use [`resolve --reverify`](#resolve-reverify) while the run is paused on that defer, or for a kept worktree unit. After an auto-rollback, restore the ref and re-run the story instead. A story being re-driven after you resolved it re-escalates instead of deferring.

## Human-only actions

A story that needs an action no agent can take (buy a domain, publish a DNS record, issue an API key) commits everything an agent can do, lists what is owed in its spec's `operator_actions:`, and parks at `awaiting-operator`. The run continues. To finish it:

1. `bmad-loop confirm --list` shows the parked stories and what each owes (`--json` for scripts).
2. Do the actions.
3. `bmad-loop confirm <story-key>`. You acknowledge each action in turn (`--yes` skips the prompts). The spec gets an `## Operator Confirmation` section, spec and board move to `done`, and the change is committed.
4. Add `--reverify` to re-run the environment probes and `[verify]` commands first; a failure blocks the confirmation.

If `confirm` is interrupted, run the same command again; it finishes without prompting twice. If the park is not found, pull the branch that carries the park commit. If the park record has drifted, `confirm` refuses and changes nothing: fix what `bmad-loop validate` reports (`operator.*` checks). `[operator] enabled = false` turns parking off.

In tickets mode the park lives on the ticket's plan, not a board. The unit's commit marks the plan `blocked` with a reason starting `awaiting operator: ` that lists the actions, and the park record names the ticket ref. Tickets that wait on it end the run with a parked summary. `confirm <ref>` appends the same section, then marks the plan through `tickets.py mark`: `done` under `[tickets] mark_done = "auto"`, `built` under `"never"`. A review that demotes a built ticket parks the same way under `[operator] on_review_demotion = "park"`.

### When a parked story's build recommended a follow-up review

A park skips the review loop: a review would either re-park the story or finalize the park away before the human acts. The exception is a tickets-mode ticket `[tickets] thorough_review` selects: it gets one review loop before it parks, with its actions latched so the review cannot finalize the park away (see the [tickets guide](tickets-guide.md)). When the build session recommended a follow-up review, that pass is still owed, and the park keeps the recommendation. It shows in the park notification, in `confirm --list` (a `follow-up review recommended at park time` line under the actions), as `followup_review_recommended` in `confirm --json` and `status --json`, and on the `story-awaiting-operator` journal row. A park recorded before the field existed reads `null` and shows no line.

To run the owed pass:

1. Confirm the story first (`bmad-loop confirm <story-key>`). Its success output repeats the recommendation and names the spec.
2. Invoke the build skill that `confirm` names (bmad-build-auto, or bmad-dev-auto on a pre-rename install) on the now-`done` spec. The skill routes a `done` spec to a fresh follow-up review pass.
3. Commit what the pass patches.

Reviewing before you confirm does not work, because the build skill does not route a parked spec. If the owed action is a manual test, review the parked work first with a review that leaves the spec's status alone (for example bmad-code-review over the park commit), so the test covers reviewed code. Otherwise re-test after the post-confirm pass if it patches code.

## Environment faults

An environment fault is a failure caused by the environment rather than the code. It never charges a dev attempt.

How faults are detected:

- `[environment] probes`: health-check commands run before verify, before each session launch, and before a failed attempt is charged. A failing probe is a fault.
- `[verify] env_fault_rc`: a verify command exiting with that status (0 disables it). Exit 126 or 127 always counts.
- A provider error in the session's log tail that matches the CLI profile's `env_fault_patterns` (claude ships patterns for an "API Error … Unable to connect to API"-style failure; extend them in a profile overlay). A session that consumed tokens is not treated as an environment fault.

What to do depends on where it hit:

**Before a session launched** (pause stage `environment`):

1. Fix the environment.
2. `bmad-loop resume <run-id>` (TUI: `e`). The probes run again. If they pass, the same session launches with no rollback (`env-fault-cleared`); if not, the run pauses again unchanged.

`resolve` refuses this pause: `an environment pause needs no resolve: fix the environment, then bmad-loop resume <id>`.

**During verify or after a session** (a CRITICAL escalation with an `env_fault_site`):

1. Fix the environment.
2. If the work is sound: `bmad-loop resolve <run-id> --reverify` ([details](#resolve-reverify)). The notice offers this only when a replay can clear that site.
3. Otherwise: `bmad-loop resolve <run-id> --no-interactive` to re-arm (restoring the attempt budget) and resume. The spec needs no fix, so the resolve agent is not needed.

| `env_fault_site`                                                                                 | `--reverify` can clear it?                     |
| ------------------------------------------------------------------------------------------------ | ---------------------------------------------- |
| `verify:dev`, `verify:fix`, `verify:review`                                                      | yes                                            |
| `probe:decision:review`, `probe:decision:workflow`, `probe:claim:review`, `probe:claim:workflow` | yes                                            |
| `probe:decision:dev`, `probe:decision:fix`, `probe:claim:dev`, `probe:claim:fix`                 | yes, if the latest dev session completed       |
| `probe:dispatch:dev`, `probe:dispatch:review`                                                    | no: it is an `environment` pause; use `resume` |

### Usage-limit pauses

A session the adapter saw blocked by a coding-CLI usage limit (out of credits, or a session-window limit) pauses with a reason of the form:

```text
usage limit: dev session stalled (<pane line>; resets <time>; the coding CLI is blocked by a usage limit — add credits, switch model or wait for the reset, then bmad-loop resolve <run>)
```

The attempt is not charged, whatever tokens the session used before the limit hit: the adapter saw the limit live, on screen when the session ended, in a Claude Code `StopFailure` event, or, for opencode 2.x, as a provider-error event during the session. The same holds when the CLI's window died after such an event or during a quota wait, including at its admission or cap (for example when your own `StopFailure` hook kills it): the session ends `crashed` but pauses uncharged, not as a charged crash. A dead window after a Claude Code account error (billing, authentication) pauses the same way, with a `parked:` reason naming the error. `<pane line>` is the matched line from the CLI's screen, or opencode's `provider-error …` line. `; resets <time>` appears only when that line names a reset: an ISO-8601 time when it resolves, otherwise the text as printed (for example when the host has no time-zone data for the zone the CLI named).

To recover:

1. Clear the limit: add credits, switch the session's model (`[adapter] model`, or the stage's `[adapter.<stage>]`), or wait until the reset time.
2. `bmad-loop resolve <run-id> --no-interactive` re-arms the story with a fresh attempt budget and resumes. The spec needs no fix.

To wait out a session-window reset instead of watching the clock, run `bmad-loop resolve <run-id> --at-reset`. It prints the wake time, waits in that terminal until the recorded reset plus `--margin-min` minutes (default 2), then re-arms and resumes as `--no-interactive --resume` does. Ctrl-C during the wait leaves the run paused. It refuses (exit 1, the run unchanged) a pause it cannot time: credit exhaustion never resets on its own, a reset that did not resolve to a time names no wake time, and a reset more than `[limits] quota_wait_max_min` minutes away is past the cap. For those, clear the limit or wait, then use a plain `resolve`. See the [resolve reference](reference/cli.md#resolve).

A session-window limit the CLI waits out by itself does not pause at all at first. While the pane shows that wait and the transcript is idle, the session timeout stands still and no stall nudge is sent, so the session finishes after the CLI continues. `[limits] quota_wait_max_min` (default 300, one five-hour window; 0 = off) caps the minutes one session may spend waiting. Past the cap, or when the parsed reset already lies beyond what is left of it, the session pauses with the reason above. A heartbeat shows the wait as `quota_waiting` / `quota_wait_s` / `quota_resets_at`, and the TUI header as `quota wait`.

**Relaunch instead of pausing.** With `[limits] usage_limit_action = "relaunch"` (default `"pause"`), a dev, fix or review session that ends usage-limited, or on a Claude Code account `StopFailure` (billing, authentication, an account hold), does not pause: the story is relaunched at once and the attempt or review cycle is not charged. Use it when something outside bmad-loop clears the limit between sessions, typically a wrapper that switches accounts (see [Account rotation](plugin-authoring-guide.md#account-rotation)). In this mode:

- the session ends at the limit instead of waiting out a session-window reset, and a Claude Code `rate_limit` `StopFailure` whose message names no known usage limit counts as one;
- a dev relaunch keeps the cut-off attempt's working tree when bmad-loop can name the spec (or, in tickets mode, the plan) it was working on: the relaunched session is pointed at that spec and told to continue the partial work, and a cut-off repair re-runs with the same feedback. Otherwise (a bare-key attempt with no spec yet, or an attempt-owned spec that no longer validates) it rolls back like any retry, the preserve ref keeping the cut-off work. The journal row `dev-relaunch-tree` records `kept` and its `reason`. A fix relaunch keeps the tree, and a review relaunch re-runs the review;
- the relaunched session's environment carries `BMAD_LOOP_USAGE_RELAUNCH=<n>`, the story's relaunch count so far;
- the decision row reads `usage relaunch (<n>/<cap>): <evidence>` with `uncharged: true`, and the notification `dev relaunch: <story> (usage limit, relaunch <n>/<cap>)` (`review relaunch:` / `fix relaunch:` likewise);
- `[limits] max_usage_relaunches` (default 3) caps the relaunches per story. At the cap the session waits out a session-window reset as above, and a limit that remains pauses uncharged as in pause mode, recovered the same way. A `resolve` re-arm resets the count.

A Claude Code `model_not_found` or `cloud_credential_error` is never relaunched, since no relaunch or account switch fixes a wrong model name or a broken cloud credential: it pauses with a `parked:` reason exactly as in pause mode.

With `[environment] probes` configured, a dev relaunch runs them first, before the kept tree is used or after the rollback. A failing probe rolls a kept tree back as any retry does (with `[scm] rollback_on_failure` off in the main checkout, that is the manual-recovery pause instead), then pauses the run at the `environment` stage with a reason starting `environment fault before dev session dispatch`; the relaunch stays refunded and nothing else is charged. Fix the environment and run `bmad-loop resume <run-id>`: the probes re-run, then the relaunch dispatches from the attempt baseline. A review relaunch is probed by the review dispatch gate the same way. A fix relaunch skips the probes.

### Silent hook channel pauses

A session completes only on its CLI's hook events. When no hook event of any kind reached a session before it timed out or stalled, on a CLI whose profile maps `SessionStart`, the fault is the hook channel, not the agent's work. A dev, review, fix, blocking-workflow, sweep triage or migration session in that state pauses uncharged with a reason of the form:

```text
hook channel silent: triage session timeout (no hook event of any kind arrived for this attempt — the CLI's hook relay may be unregistered, untrusted, or running without the window's BMAD_LOOP_* environment; run `bmad-loop validate`, commit any hook-config fix before `bmad-loop resume`, and see the CLI's first-run note; the attempt is not charged)
```

By default such a session runs to `[limits] session_timeout_min` before it pauses. With `[limits] session_start_exit = true`, one whose CLI maps `SessionStart` ends non-completed at `[limits] session_start_grace_s` (default 120 s) instead, as `stalled`, and takes the same uncharged pauses: `hook channel silent:`, or `parked:` when the visible pane shows a parked prompt at that moment (Claude Code's workspace-trust dialog matches one), or `no work produced:` when the pane never changed (a static startup dialog no parked pattern matches, such as Codex's "Update available" prompt).

A sweep pause also carries the `[result.json: …; hook events: none]` diagnostic. A `result.json` the session wrote is never read as a completion. The journal's decision row and `session-end` row carry `hook_channel_silent: true`.

Likely causes: the relay is not registered in the CLI's hook config, Codex hooks are untrusted or Codex attached to its [shared app-server daemon](setup-guide.md#codex-shared-app-server-daemon), or the window lost its `BMAD_LOOP_*` environment.

To recover:

1. `bmad-loop validate` and fix what it reports. Check the CLI's [first-run note](setup-guide.md#first-run-notes) too: a Codex hook trust prompt left unanswered silences every hook.
2. Commit any hook-config fix. A resume or re-arm can reset uncommitted changes in the checkout, the fix included.
3. A story run: `bmad-loop resolve <run-id> --no-interactive`, which re-arms with a fresh budget and resumes. A sweep: `bmad-loop resume <run-id>`, which restarts triage or the migration with a fresh budget, unless a triage adoption is recorded (see below): then the resume adopts that `result.json` instead of restarting triage.

#### Adopt a silent triage attempt's result

A sweep triage session that timed out on a silent channel may still have written a valid `result.json`. When relaunching triage would hit the same silent channel, `bmad-loop resolve <run-id> --adopt-result` can use that file as the triage plan instead:

1. It shows the file's path, mtime, size and sha256, a summary of the plan, and the full document, then asks `adopt this result.json as the triage plan of run <id>?`. The confirm is always asked: `--resume`, `--no-interactive` and `--force` do not skip it. Any answer other than `y` or `yes`, or end of input, exits 0 and leaves the run paused with nothing written.
2. After a `y` it re-checks the pause, the engine's liveness, the task and the file's sha256, writes the adoption marker `adopt-<triage-key>.json` in the run directory, journals `sweep-triage-adopt-confirmed`, and resumes (`--no-resume`: prints the resume hint instead). A file that changed after it was shown is refused with exit 1.
3. The resumed sweep reads the marker when it reaches that triage cycle; a sweep that exits earlier (for example, with nothing open) leaves it on disk, and every later resume adopts it. It reads the file again. When it still has the confirmed sha256, carries no CRITICAL escalation, and validates against the current ledger, the sweep uses it as the plan without launching a triage session and journals `sweep-triage-adopted`. Otherwise it journals `sweep-triage-adopt-rejected` and pauses at the escalation with an `adopt rejected:` reason (titled `Paused (adopt rejected): <key>`); no ledger entry is closed, and `bmad-loop resume <run-id>` relaunches triage.

`--adopt-result` applies only to a sweep paused with a `hook channel silent:` reason on a triage task. It refuses, with exit 1 and nothing written, any other run, task or pause reason, and a `result.json` that is missing, unreadable, not a valid triage plan, or carries a CRITICAL escalation (the session asked for a human; adopting its plan would bypass that). The silent session still counts as not completed: its `session-end` and `triage-decision` rows are unchanged. A migration's result is never adopted. When an adoption is already recorded, `--adopt-result` says so before the confirm, and declining withdraws it: the marker is removed, `sweep-triage-adopt-withdrawn` is journaled, and a plain resume then restarts triage.

`run`, `sweep` and `resume` also warn at launch when a role's relay looks unregistered (see [`run`](reference/cli.md#run)).

## Worktree merge-back failures

Under `[scm] isolation = "worktree"`, each story is first composed onto the latest target in a detached candidate worktree (`.bmad-loop/runs/<run-id>/candidates/<unit>/`), and the main checkout then fast-forwards to that candidate. A failure while composing the candidate therefore leaves the main checkout untouched, and the candidate is kept for inspection. Sweep bundles merge directly in the main checkout; when the target moved since a bundle's dispatch, its merge is first composed and verified in a candidate the same way. When the merge fails, the unit escalates: its branch `bmad-loop/<run-id>[/<story>]` and worktree are kept, the diff is saved to `.bmad-loop/runs/<run-id>/failed/<unit>/changes.patch`, and the run pauses at `escalation`.

To recover:

1. Read the escalation reason. It names the failure (table below).
2. Fix the cause. If the reason says the merge failed while composing the integration candidate, the main checkout was not touched: fix what it names (a conflict or `[verify]` failure on the kept branch; a filter, hook or signing setup). Otherwise fix the main checkout as the table says; those rows apply to sweep bundles and to the final fast-forward.
3. Finish the story:
   - `bmad-loop resolve <run-id> --adopt-branch` merges the kept branch as it is (not for sweep runs; review and the unit's own `[verify]` are not re-run, while the integration candidate is re-composed and re-verified per `[scm] verify_candidate`);
   - or `bmad-loop resolve <run-id>` (or `--no-interactive`) to re-arm and re-drive the story.

   A plain `resume` does not retry the merge: the story is still escalated.

| Failure                                   | What happened                                                                                                                                                                            | Fix                                                                                                                                                                                        |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| merge refused at pre-flight               | git refused before starting: an untracked file would be overwritten, a staged change on an incoming path, a file/directory clash, or a fast-forward that cannot happen. Nothing changed. | fix the clash git names                                                                                                                                                                    |
| merge half-applied                        | git stopped partway through the checkout, usually a required clean/smudge filter that cannot run                                                                                         | if the reason says the paths were not restored, `git checkout HEAD -- <paths>` (never a repo-wide reset); remove the untracked residue it names; fix the filter                            |
| post-merge state unverified               | a check after the merge failed, so bmad-loop repaired nothing                                                                                                                            | `git status` in the main checkout, clear residue that is not yours, fix the cause                                                                                                          |
| merge commit refused, rolled back         | a `pre-merge-commit` or `commit-msg` hook, or `commit.gpgsign`, refused the commit                                                                                                       | fix the hook or signing                                                                                                                                                                    |
| merge commit refused, result left staged  | squash strategy; the rollback was withheld or failed                                                                                                                                     | stash or commit your own work, `git reset --hard HEAD`, then fix the hook or signing                                                                                                       |
| merge commit refused mid-merge            | merge strategy; the abort also failed                                                                                                                                                    | `git merge --abort` (or reset to the pre-merge commit), then fix the hook or signing                                                                                                       |
| merge conflict                            | a real content conflict                                                                                                                                                                  | resolve it by hand                                                                                                                                                                         |
| stray changes in the main checkout        | staged changes to tracked files outside the branch, or changes to a board or ledger this run commits                                                                                     | commit, stash or revert them; the run never cleans these                                                                                                                                   |
| merge in progress not started by this run | `MERGE_HEAD` appeared during the merge; nothing changed                                                                                                                                  | finish (`git commit`) or `git merge --abort`                                                                                                                                               |
| other git error                           | not classified                                                                                                                                                                           | `git status`; git's text names the cause                                                                                                                                                   |
| integration candidate failed [verify]     | the candidate composed on the latest target failed `[verify]` (`[scm] verify_candidate`). Nothing was merged; the branch and the candidate are kept.                                     | fix the incompatibility on the kept branch (for an environment-fault reason, fix the environment instead), then `bmad-loop resolve <run-id> --adopt-branch` re-composes and re-verifies it |
| target moved during integration           | the target moved again after a recompose, or moved before the fast-forward. Nothing was merged; the branch and the candidate are kept.                                                   | stop committing to the target while a run integrates, then `bmad-loop resolve <run-id> --adopt-branch` re-composes it on the new head                                                      |
| ff cannot land a stale base               | `merge_strategy = "ff"` and the target moved past the unit's base, so the candidate cannot fast-forward. Nothing was merged; the branch is kept.                                         | switch `merge_strategy` to `merge` or `squash`, then `bmad-loop resolve <run-id> --adopt-branch`                                                                                           |

Four pauses resume directly instead of escalating. The first two are also asked before a deferred unit's harvest carry and before a resume replays a unit's writes into the main checkout:

- `merge-target-not-checked-out`: the main checkout is not on the target branch. An isolated run also asks this under the integration lock before its epic retrospective commit and its sweep ledger and pre-answer-store commits, and leaves their files uncommitted. `git checkout <target>`, then `bmad-loop resume <run-id>`.
- `merge-target-mid-merge`: the main checkout has a merge in progress that this run did not start (`MERGE_HEAD` exists). It is left untouched. Finish it (`git commit`) or abandon it (`git merge --abort`), then `bmad-loop resume <run-id>`.
- `integration-lock-timeout`: another run held the repository's integration lock longer than `[scm] integration_lock_timeout_min`. Nothing was merged. Besides merge-back, an isolated run takes the lock for its epic retrospective commit and its sweep ledger and pre-answer-store commits, so the pause can come from those too; their files stay uncommitted. The other run also holds the lock through each landing's candidate `[verify]` pass and can retake it for several landings in a row, so a slow `[verify]` under its `[scm] verify_candidate` can cause it. Once the other run's merge-back finishes, `bmad-loop resume <run-id>` retries the merge, the retrospective commit and the ledger commit; a pre-answer-store commit is not retried, and its file stays uncommitted until a later prune commits it or you do. Raise the setting to wait longer: well above the other run's `[verify]` duration while that run verifies candidates (each `[verify]` command can run up to `[verify] command_timeout_min`). A hard `bmad-loop stop` during the wait stops the run at once (`integration-lock-interrupted`).
- A failed snapshot before the pre-flight cleanup of a sweep bundle: leave the named paths exactly as they are, fix the fault, then `bmad-loop resume <run-id>`.

Untracked strays, and tracked files changed only in the working tree, do not block a merge (`merge-target-tolerated`). If the pre-flight restored one of your edits, the journal entry `merge-target-preserved` names its `ref` and `paths`: get it back with `git show <ref>:<path>` before `scm.preserve_keep` prunes the ref.

## Parallel integration failures

With `[scm] max_parallel` above 1 ([Running tickets in parallel](tickets-guide.md#running-tickets-in-parallel)), worker runs build tickets and only the parent run lands them, one at a time in dispatch order.

- **Candidate conflict or failing candidate `[verify]`.** The parent escalates the ticket as in the table above: the branch and candidate are kept and the target is untouched. While other workers are still building, the parent first drains: it admits nothing new and lands nothing more, lets them finish, then pauses at `escalation` with the same reason. Fix the kept branch, then `bmad-loop resolve <run-id> --adopt-branch` on the parent run, as the table above directs; a plain `bmad-loop resolve <run-id>` instead rebuilds the ticket from the target and drops the kept branch's work.
- **Re-cut instead of escalation.** Under `[parallel] recut_attempts` above 0 a candidate conflict (with `recut_on` naming `conflict`, the default) and a candidate `[verify]` failure on a target that moved since dispatch (with `recut_on` naming `verify`) re-cut the ticket instead: its attempt is kept, and a new worker run rebuilds it from the current target with no pause ([Overlapping tickets](tickets-guide.md#running-tickets-in-parallel)). A failure `recut_on` does not name, a `[verify]` environment fault, and a `[verify]` failure on a target that did not move still escalate.
  - A shared-store plan that cannot be walked back re-cuts nothing: the run drains and pauses at `ticket-tree` with the ticket still `built`, and the resume integrates it again, re-cutting it only if it fails again.
  - Only the parent's integration lane re-cuts. A resume integrates a ticket left `built` and not yet landed through that lane, so a failure there is re-cut the same way; a ticket whose merge had already landed when the run was interrupted finishes that landing instead.
  - Once a ticket has been re-cut that many times, its next failure escalates and drains as above, and the reason ends `re-cut N time(s) before, kept attempts at <refs>`: each ref holds one earlier attempt's commit, for comparing with the kept branch before you fix it.
- **Integration lock timeout.** The parent waits on the repository's integration lock like any run and pauses the same way (`integration-lock-timeout` above).
- **`worker-drain`.** A worker run paused (an escalation, gate or usage limit), died, was stopped or faulted, or the policy changed on disk. The parent admitted nothing new, let the other workers finish and landed what it could. The reason names each blocking worker run and its remedy:
  - paused on an escalation (a usage limit included): `bmad-loop resolve <worker-run-id>`. When a usage limit drained the run, `bmad-loop resolve <run-id>` on the parent re-arms every usage-limited worker run and resumes the parent in one gesture (see below);
  - paused at `plan-checkpoint` or `spec-approval`: review the plan it names, then `bmad-loop resume <worker-run-id>` to approve it (the parent's resume keeps it paused);
  - any other pause (a failed `environment` probe, a story gate), `died` or `was stopped`: clear the cause first (`bmad-loop status <worker-run-id>` shows it), or the worker pauses again; the parent's resume resumes or re-dispatches it;
  - `faulted` (an outcome the parent could not read or adopt): fix what the reason names, then the parent's resume retries it. An unreadable `worker-outcome.json` faults again on every resume: delete that file, and the resume rebuilds it from the worker's finished run state or resumes the worker;
  - a policy change: restore it.

  Then `bmad-loop resume <run-id>` on the parent, which re-adopts live workers and re-dispatches dead ones, even with `max_parallel` lowered to 1 (it then admits no new worker and builds the rest one at a time once they land). A pause the parent's integration lane raises while workers run (a merge-back escalation, an `integration-lock-timeout` or `merge-target-*` pause, a `story-checkpoint`) freezes the lane; once the drain settles the run pauses at that stage instead, its reason naming any blocking workers after it.

  **Usage-limit drain.** When a worker's usage limit drained the run and no lane pause stands, the pause reason also names `bmad-loop resolve <run-id>` on the parent. No resolve agent runs. It confirms (`--resume` skips the prompt), re-arms each usage-limited worker run in dispatch order as `bmad-loop resolve <worker-run-id> --no-interactive --no-resume` would, with all of that command's refusals, then resumes the parent, which resumes the re-armed workers. `--no-resume` re-arms only and prints `resume when ready: bmad-loop resume <run-id>`. A worker no longer escalated is skipped. If the drain changes between the list it prints and the re-arm (other usage-limited worker runs, or the same ones re-adopted and limited again), it exits 1 with nothing re-armed: run it again to review the new list. It checks the drain once more before the parent resumes. Unless `--no-resume`, a project config it cannot read refuses before any worker is re-armed, since the resume would refuse it.

  When a worker's re-arm holds the resume, the rest are still re-armed but the parent is not resumed. A worker re-drives from the commit its parent pinned when it dispatched the ticket, not from the target branch, so a correction committed on the target does not reach it, and the re-arm reads the spec at that pinned base. No commit moves that base, so the held worker has two exits: `bmad-loop resume <run-id>` re-drives it from its pinned base as it stands, or leave the parent paused to abandon the worker. The worker's warning, the hold line of `bmad-loop resolve <worker-run-id>` run alone, and that resolve session's context (`worker_of`, with `redrive_base_ref` set to the pinned base) name the same two exits.

  If one worker's re-arm is refused (for example its engine is still live), the command exits with that worker's code and the parent stays paused: clear the refusal, then run `bmad-loop resolve <run-id>` again, or `bmad-loop resolve <worker-run-id>`. The re-run skips the workers already re-armed, and still leaves the parent paused when one of their re-arms held the resume. A worker paused for any other reason keeps its own remedy, so the resumed parent drains again on it. That includes a worker the parent recorded as usage-limited whose own pause is now another escalation: it is skipped and named with `bmad-loop resolve <worker-run-id>`. Any other `worker-drain` cause, and `--story` or a mode flag on the parent, keep the refusal `not paused at an escalation (stage: worker-drain)`.
