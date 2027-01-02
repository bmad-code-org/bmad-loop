# Deferred-work sweeps

A sweep works through the deferred-work ledger (`deferred-work.md`), the list of follow-ups that dev and review sessions defer. A fresh triage session checks every selected open entry against the code and sorts it: already resolved, buildable bundles, blocked, skip, or a decision that needs a human. You answer the decisions. Each bundle then runs through the normal story pipeline (dev → verify → review → commit), and its review gate also requires every bundled entry to be `status: done` in the ledger.

On a BMAD v7 project the ledger is `deferred-work.md` in the active initiative folder, or in `output_folder` when no initiative is active. Entries harvested from a ticket plan name it in `source_spec:` by its path inside the initiative folder, because plan file names repeat across epics. See [Sweeps on BMAD v7](#sweeps-on-bmad-v7) for what else changes.

```text
bmad-loop sweep [--only DW-1,DW-3 | --min-severity LEVEL] [--no-prompt] [--decisions-only]
                [--max-bundles N] [--repeat | --no-repeat] [--max-cycles N] [--dry-run]
  │
  ├─ TRIAGE   fresh session: /bmad-loop-sweep verifies each selected open entry against
  │           the code and returns a validated partition: already-resolved (closed by the
  │           orchestrator, with evidence) · bundles · blocked · skip · decisions
  ├─ DECIDE   attended runs ask you each decision (build / close / keep-open, with a
  │           recommendation); answers land in the ledger as `decision:` lines.
  │           Unattended runs leave decisions open.
  └─ BUNDLES  each bundle runs the normal pipeline: dev on the bundle spec → verify
              commands → review (per [review] trigger) → commit
```

Triage may mark a bundle as building on earlier ones by naming them in its `after` list; such a bundle runs only after every bundle it names has landed, and is otherwise skipped (journaled `sweep-bundle-prerequisite-unmet`) with its entries left open.

## Running a sweep

1. Commit or stash everything in the code repo. A sweep refuses a dirty worktree: `git worktree is not clean — commit or stash first`.
2. Preview: `bmad-loop sweep --dry-run`. It lists the open entries and spawns nothing. It fails, naming the file and the fault, when the ledger cannot be read.
3. Run one of:
   - `bmad-loop sweep`: triage every open entry.
   - `bmad-loop sweep --only DW-1,DW-3`: triage only these open entries. Every id must exist and be open.
   - `bmad-loop sweep --min-severity high`: triage entries at `low` < `medium` < `high` < `critical` or above. Entries with no or an unknown severity are left out.
   - Add `--max-bundles N` to cap the bundles built (overrides `[sweep] max_bundles`).
4. Answer each decision when asked (see [Answering decisions](#answering-decisions)).
5. Watch it with `bmad-loop status <run-id>`. For a sweep, status prints a `sweep options:` line with `max_bundles`, `repeat` and `max_cycles`, each marked `override` or `policy`.

Variants:

- `bmad-loop sweep --no-prompt` runs unattended. It skips every decision prompt, builds only the bundles that need no decision, and sends a `N deferred-work decisions pending` notice.
- `bmad-loop sweep --decisions-only` triages and records your answers, and builds nothing.

`--only` and `--min-severity` are mutually exclusive. A paused sweep continues with `bmad-loop resume <run-id>`. An escalated bundle is resolved with `bmad-loop resolve <run-id>` (see the [escalations guide](escalations-guide.md)). `--adopt-branch` and `--reverify` do not apply to sweep runs.

### Repeat mode

`bmad-loop sweep --repeat [--max-cycles N]` (or `[sweep] repeat = true` and `max_cycles`, default 5) re-triages after each cycle and keeps going on newly deferred work. `--no-repeat` overrides the policy for one run. The run ends with a `sweep-repeat-done` journal entry whose `stop_cause` says why:

| `stop_cause`          | Meaning                                                   | What to do                                                   |
| --------------------- | --------------------------------------------------------- | ------------------------------------------------------------ |
| `no-open`             | no open entries left                                      | nothing                                                      |
| `no-selected`         | the selector matches nothing in a later cycle             | nothing, or widen the selector                               |
| `no-progress`         | the cycle completed nothing addressable                   | check the skipped and blocked entries                        |
| `max-cycles`          | `max_cycles` reached                                      | run again, or raise `--max-cycles`                           |
| `legacy-appeared`     | legacy-format entries appeared after cycle 1              | start a fresh `bmad-loop sweep` to migrate them              |
| `ledger-unreadable`   | the ledger bytes do not decode, or it is unfit to publish | see [When the ledger won't read](#when-the-ledger-wont-read) |
| `ledger-inaccessible` | the OS refused the read                                   | see [When the ledger won't read](#when-the-ledger-wont-read) |

### Archiving closed entries

1. Stop every live run. The archive refuses while any run may be live: `run <id> may still be live — stop it before archiving ledger entries`.
2. Preview: `bmad-loop sweep --archive [--before YYYY-MM-DD] --dry-run`.
3. Run: `bmad-loop sweep --archive [--before YYYY-MM-DD]`. Entries closed (`status: done <date>`) before that date move to `deferred-work-archive.md`. A stub with `status: done` and `archived:` stays in the live ledger so ids still resolve.
4. If the ledger is tracked in git, commit both files.

`--archive` takes no other sweep flag, and `--before` needs `--archive`.

### Auto-sweep

Set `[sweep] auto = "per-epic"` or `"run-end"` (default `"never"`) to start a sweep from inside `bmad-loop run`. An auto-sweep runs at most once per trigger. A failed or refused child sweep never fails the parent run. When one did not run, `bmad-loop status` prints `auto-sweep not run: <trigger> (<why>) — deferred work is untouched`. Run `bmad-loop sweep` yourself with a clean worktree. A dirty worktree is the usual cause.

### Legacy-ledger migration

A ledger with entries that are not in `DW-<n>` format is migrated automatically at the start of `bmad-loop sweep`, in one session. `--dry-run` labels such entries as pre-migration. If the migration pauses:

| Pause                                                                                   | What to do                                                                                                                                                                                          |
| --------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `migration refused` — duplicate ids                                                     | renumber or merge the duplicates, commit, `bmad-loop resume <run-id>`                                                                                                                               |
| `migration refused` — the tracked ledger differs from its committed version             | commit the ledger, `bmad-loop resume <run-id>`                                                                                                                                                      |
| `migration failed deterministic validation:` after `max_migration_attempts` (default 2) | restore the pre-migration ledger, delete the `migrate-*` records in the run dir, resume; or `bmad-loop resolve <run-id>` to grade the live ledger as it stands                                      |
| `session failed:` — the session never completed on its last allowed attempt             | fix the cause the `[result.json: …; hook events: …]` diagnostic points at (a crash, a login), then recover as for the validation cap                                                                |
| `hook channel silent:` — no hook event reached the session                              | fix the hook channel ([details](escalations-guide.md#silent-hook-channel-pauses)), commit the fix, resume; the attempt was not charged. A ledger the session rewrote is put back as described below |
| `sweep-migration-recovery-invalid` — HEAD moved past the baseline                       | leave HEAD where it is, clean the working tree, resume                                                                                                                                              |
| asked to delete `migrate-*` records by hand (native Windows)                            | delete every `migrate-*` file in the run dir, resume                                                                                                                                                |

A migration fails validation if it drops an existing `gate:` token, changes an existing status, or breaks the numbering.

A migration that pauses uncharged (`environment fault:`, `parked:`, `no work produced:`, `hook channel silent:`) pauses before restoring the ledger, so a session that rewrote or deleted it leaves that text in place. `bmad-loop resume` puts the pre-migration ledger back, journals `sweep-migration-paused-rewrite-restored`, and restarts the migration with a fresh budget, as long as the ledger is still exactly what the session left and no commit since the pause changed it (committing a hook-config fix is fine). Otherwise the resume pauses again with `migration recovery evidence is invalid:`, leaves the ledger alone, and names the manual restore. On native Windows, where the run's `migrate-*` records cannot be read back, the resume always pauses this way and the ledger is restored by hand.

Triage caps the same way at `max_triage_attempts`: the reason reads `triage output failed validation:` when the last session completed and its `result.json` was rejected, and `session failed:` when it never completed, since a non-completed session's output is never validated. Only a completed attempt that failed validation hands the next attempt a `--feedback` file of validation errors; after a non-completed attempt the next one gets the previous feedback, if any. A triage or migration session with a silent hook channel pauses on its first attempt instead (`hook channel silent:`), and `bmad-loop resume` restarts it with a fresh budget.

## Sweeps on BMAD v7

A sweep runs on a v7 project the same way, with these differences:

- **No sprint board.** A v7 sweep never reads `sprint-status.yaml`, never seeds one into a unit worktree, and its review prompts say nothing about one. A stray board at the old path is ignored.
- **Bundle plans.** Each bundle hands `bmad-build-auto` its free-form intent. The skill writes `plan-<slug>.md` in the initiative folder (or `output_folder`) and is asked to lead the slug with the bundle key, such as `dw-fix-things`. The orchestrator still finds the plan by scanning that folder; the ledger there never counts as a result.
- **Ledger appends.** Attended `bmad-build` on v7 appends flat `- source_plan: <plan>` blocks; the ledger reads them like `- source_spec:` blocks. A tickets run also harvests a plan's `deferred:` findings when the plan reaches `built`.
- **`built` closes a bundle.** build-auto finishes a plan at `built`. The dev gate, the ledger close, the review gate and the review reclose all accept `built` or `done`. A bundle is not a ticket, so nothing marks its plan `done`: it stays `built`.
- **No retro ingest.** v7 retrospective action items are prose in the epic retrospective, not records. A fresh sweep files none and journals `sweep-retro-ingest-unavailable` with `ingest_cause="no-board"`.
- **Store layout.** The store-topology check judges a v7 sweep as a tickets run, because its ledger lives in the ticket store. The sweep records the store's topology at its start, and a resume refuses a store that changed since, or whose initiative folder is gone.
- **Pinned initiative.** A sweep records the active initiative it started on. A resume, `resolve` or the dashboard's re-arm refuses while `[core] active_initiative` names another: set it back, or start a new sweep.
- **Decisions per initiative.** Each initiative has its own ledger and DW numbering, so pre-answers are kept per initiative in `.bmad-loop/decisions-<initiative>.json`. `bmad-loop decisions` and the TUI answer the active initiative's decisions and offer only those its own sweeps raised. An answer given after another initiative was made active than the one its decision was listed from is refused; list the decisions again. With no initiative active, the project store stays `.bmad-loop/decisions.json` and only sweeps that ran with no initiative are offered.
- **Worktree isolation over a shared store.** When the ticket store is shared rather than carried by each checkout (unversioned and ignored, or its own repository), the session in the unit worktree writes its plan straight into the main checkout's store, so nothing is copied back at the merge. The bundle's ledger close lands in that shared ledger the same way, so a bundle that ends without landing its code reopens its close before that end is recorded: when it defers, when it escalates (a failed merge-back included), and when a plugin vetoes it. Resume skips an escalated bundle, so after you merge a failed merge-back's kept branch by hand, its entries stay open until a later sweep triages them as already resolved.
- **A reopen that faults.** A ledger fault during that reopen is journaled as `sweep-bundle-reopen-failed`. An escalation or a `pause` veto still pauses, leaving the close for a human to reopen. A `defer` or `skip` veto, which would let the run finish with the close standing, crashes the run instead, so it stays unfinished and resumable.
- **A run that still holds closes.** A run that pauses for any other reason, is stopped or crashes after a bundle's accepted dev keeps that bundle's close: the entries read `done` in the shared ledger, and no later sweep re-bundles a `done` entry. Only that run can land or reopen them, so resume it (`bmad-loop resume <run>`). Until then, each new sweep prints a warning naming the run and its entries, and journals `sweep-prior-run-holds-closes`; it still runs and leaves those entries alone. A run it cannot check (unreadable state, config or ledger) is journaled as `sweep-prior-run-closes-unknown`. `bmad-loop delete` and `bmad-loop archive`, the dashboard's delete and archive, and every arm of `bmad-loop clean` leave such a run whole (no archive, delete, trim or worktree removal), and `--force` does not override that.
- **Plans in a store repository.** When the ticket store is its own git repository (nested or outside the checkout), the bundle's code commit cannot carry its plan. Once the code has landed, the accepted plan gets its own commit there, `chore(sweep): <bundle> plan [bmad-loop <run>]`, with `Bmad-Code-*` trailers naming the code. This is best effort, like a tickets run's store commit: a failure is journaled (`store-commit-failed` or `store-commit-foreign-dirt`) and the plan stays uncommitted for a human. The bundle's ledger close is committed there the same best-effort way, as `chore(sweep): close resolved deferred-work entries` with the same trailers and the same journaled failures (a ledger gone or unreadable there is journaled `store-commit-failed` too), and is withheld (`sweep-ledger-commit-withheld`) while the run holds its ledger in doubt.
- **Deferred bundles in a store repository.** A bundle that defers never lands code, but its ledger writes (the reopen of its close, any harvested deferrals) are committed in the store repository as `chore(sweep): record a deferred bundle's ledger writes`, the same best-effort and withheld way, with only the `Bmad-Code-Repo` trailer. A landed bundle's harvested deferrals ride its close commit; one that landed with no close commits them as `chore(deferred-work): carry harvested findings from <bundle>`, as does a resume that replays a deferred bundle's harvest. These are best effort too.

## Parallel bundles

On a BMAD v7 project, a sweep builds up to `[scm] max_parallel` bundles at once under the same settings a parallel tickets run needs ([Running tickets in parallel](tickets-guide.md#running-tickets-in-parallel)):

```toml
[scm]
isolation = "worktree"
max_parallel = 3

[stories]
source = "tickets"
```

Triage, decisions and grading stay in the sweep run. Each cycle's bundles are then handed out:

- **Worker runs.** Each admitted bundle is built by a worker run of its own, as a parallel ticket is: its own state, journal, worktree and agent session under `.bmad-loop/runs/<worker-run-id>/`, with its process output in the sweep run's `workers/<bundle-key>.log` (`dw-<name>`). The worker builds the bundle's intent through dev, verify and review, then stops; the sweep run adopts the unit and lands it.
- **Plan names.** Every worker writes its plan into the same initiative folder when it lives in the ticket store, so a worker's prompt names the exact plan slug, `<bundle-key>-bundle` (`plan-dw-<name>-bundle.md`), and its session's result is read back only from that slug's plan, its `-<n>` collision suffixes, or its no-plan fallback result. A plan under any other name is never taken for the bundle's: the session reads as having written no result.
- **Landing order.** Bundles are admitted in the triage plan's bundle order while a slot is free, and land one at a time in dispatch order, never completion order: a bundle that finishes first waits behind an earlier one still building.
- **`after`.** A bundle whose `after` names a bundle still building or waiting to land is held (`admission-held`, `prerequisite-pending`) and admitted once every bundle it names has landed. When one of them defers, escalates or is skipped, the dependent is skipped with its entries open (`sweep-bundle-prerequisite-unmet`), and so are bundles that in turn name it.
- **Pre-check on a moved target.** A bundle merges directly into the target, as a sequential bundle does. When the target moved since the bundle was dispatched, which another bundle's landing usually causes, the merge is first composed in a throwaway candidate worktree, and `[verify]` runs there per `[scm] verify_candidate` (`never` composes and skips the verify). A conflict or a failing verify keeps the branch and escalates before the target is touched. After the direct merge, the target's tree must equal the candidate's: a mismatch is journaled `candidate-precheck-mismatch`, the target is restored to its pre-merge state, and the run pauses (`artifact target integration validation failed …`). The candidate's tree is recorded on the integration receipt before git runs, so a resume after a crash that interrupted a landed merge asserts the same tree. Under `verify_candidate = "always"` every bundle is pre-checked; a bundle whose target did not move merges with no candidate, as in a sequential sweep.
- **Re-cut.** A pre-check conflict escalates and drains the sweep unless `[parallel] recut_attempts` is above 0. Then the bundle is re-cut as a parallel ticket is ([Overlapping tickets](tickets-guide.md#running-tickets-in-parallel)): the attempt is kept under a `-recut` preserve ref, and a new worker run builds the bundle from the current target (`unit-recut`). `recut_on = ["conflict", "verify"]` also re-cuts a failing pre-check `[verify]` on a target that moved since dispatch, never a `[verify]` environment fault. A re-cut bundle is never graded or driven in the sweep run's own process while it waits. If the bundle's early close cannot be reopened in a shared-store ledger (`sweep-bundle-reopen-failed`), the bundle is not re-cut: the run drains and pauses at `story-gate` with the bundle still built and its close on record; repair the ledger and resume, which integrates the bundle again and re-cuts it only if it fails again. Once a bundle has been re-cut `recut_attempts` times, its next conflict escalates as before, naming the kept attempts.
- **After a re-cut.** Under `serialize_after_overlap` (the default) a re-cut latches the whole sweep (`overlap-latched`): from then on a bundle waits (`admission-held`, `overlap-serialized`) while any other bundle is building, waiting to land or waiting to be re-dispatched. With the ledger in a shared store, the re-cut reopens the close the bundle's worker made (`sweep-bundle-reopened`) and the new worker closes it again. With the ledger in the checkout nothing is undone: the sweep run carries the close and harvested deferrals once, after the re-cut bundle lands.
- **Integration lock.** The pre-check's `[verify]` runs under the repository's integration lock, and a sweep landing several bundles in a row can retake the lock for each before a waiting run gets a turn. Another run landing into the same repository pauses at `integration-lock-timeout` once its `[scm] integration_lock_timeout_min` elapses, so set that timeout well above the sweep's `[verify]` duration.
- **Shared append-only files.** Files listed in `[parallel] shared_append` use git's `union` merge driver in both the pre-check candidate and the direct merge, so bundles that each append to a changelog land without a conflict ([details](tickets-guide.md#running-tickets-in-parallel)).
- **Ledger.** With the ledger in a shared store, a worker closes its bundle's entries in the shared ledger as soon as its dev is accepted, as a sequential bundle does, and leaves every other ledger write to the sweep run. The sweep run settles each bundle in landing order: a landed bundle's close stands and its harvested deferrals are carried; a deferred bundle's close is reopened and its harvested deferrals are carried. In a store repository (nested or outside the checkout), the ledger's store commit waits until the cycle has no bundle in flight, then lands once as `chore(sweep): close resolved deferred-work entries`, so it never publishes the early close of a bundle whose code has not landed. Each bundle's plan is still committed there as it lands. A run that stops or crashes before that commit keeps it owed (`sweep_ledger_store_publish_owed`), and its resume makes it.
- **A ledger the code repository tracks.** When the checkout carries the ledger (it is committed with the code), each worktree writes its own copy: the worker closes its bundle's entries and files its harvested deferrals there, for its own gates, but leaves the ledger out of its unit commit, so bundles still fan out. The sweep run then carries each landed bundle's harvested deferrals and close onto the target in landing order, each as its own `chore(deferred-work)` commit. A ledger write in the worktree that no carry brings back, such as a review-timeout refile, a `seen-again` stamp on an existing entry, or an edit to an entry beyond its close, is journaled `isolated-ledger-writes-uncarried`. Because such an edit cannot land, the worker's proof-of-work gate does not count a ledger change as the bundle's work: a bundle whose only change is to the ledger fails that gate as having no changes.
- **Tracked-ledger commits.** A commit hook that restages the ledger into a worker's unit commit escalates the bundle (`commit failed: … (a commit hook restaged it)`). If the sweep run stops between carrying a bundle's close and committing it, or the close's commit fails (journaled `sweep-bundle-close-carry-uncommitted`, which stops the run), a resume commits the close when the ledger holds nothing else, even on a later day. When the ledger holds anything else, the resume journals `sweep-bundle-close-carry-uncommitted` and leaves the ledger for you to commit. A git or file-read fault while checking or committing that, or a ledger git will not stage (an `assume-unchanged` or `skip-worktree` flag, named in the row's `error`), also journals `sweep-bundle-close-carry-uncommitted` and stops the run; resume once the fault is cleared. A ledger the carry cannot read or decode when it writes the close journals `sweep-bundle-close-refused` instead and pauses the run: repair the ledger by hand, then resume.
- **Auto-sweeps.** An auto-sweep started from inside `bmad-loop run` fans its bundles out too. It runs in the launching run's process as a run of its own, and its `state.json` names the launching run as `owner_run`. A hard `bmad-loop stop <launching-run>` reaches its worker runs: the sweep stops at its next tick and stops them itself, and the stop command stops each that may still run, as it does for the launching run's own workers. A sweep you resume on its own is no longer reached by the launching run's stop while its engine runs: stop it by its own id.
- **Waiting for an auto-sweep's workers.** When the sweep crashes or returns while a worker run of it still runs, the launching run journals `nested-sweep-workers-wait` and waits until none runs (`nested-sweep-workers-settled`) before it goes on. Inside that wait it collects each worker that exited, and fences a worker whose launch never recorded a pid, as `stop` does. A run or worker it cannot read is journaled `nested-sweep-workers-unread` and not waited on, but the wait goes on for every worker it can read, and for each worker an earlier look saw running until a look reads it gone. The wait has no timeout; a hard stop request ends it. A hard stop, a signal or Ctrl-C during the wait first stops each worker that may still run, including one it holds while it cannot read it.
- **Resuming an auto-sweep during the wait.** The auto-sweep the run waits on still names the launching run's process in its `engine.pid`, so `bmad-loop resume` refuses it as live: hard-stop the launching run first to resume it on its own. An auto-sweep from before the launching run was last resumed can be resumed on its own during the wait, and is then left to its own engine.
- **Sequential fallbacks.** A chained initiative child's sweep, a replay and a v6 sweep run their bundles one at a time, whatever `max_parallel` says. With `max_parallel` above 1 such a sweep journals `coordinator-unavailable` once, with a `reason` (`chained-sweep`, `replay` or `v6-sweep`).

**Stop and resume.** `bmad-loop stop --graceful` drains the sweep: it admits no new bundle, lets the running worker runs finish, lands their bundles in dispatch order, then stops. A hard stop also stops every worker run. A worker that pauses, dies or faults drains the run to a `worker-drain` pause, as in a tickets run; its reason names each blocking worker run and its remedy. `bmad-loop resume <run-id>` first settles the bundles worker runs still hold: it re-adopts or resumes them and lands them in dispatch order before re-triaging. It does this even when `max_parallel` was lowered to 1, and refuses (exit 1) under an `[scm]` config that cannot land them. While the sweep run is unfinished, `bmad-loop clean`, `delete` and `archive` leave its worker runs untouched, and each new sweep warns about the closes its worker runs still hold (`sweep-prior-run-holds-closes`).

## Story-declared closure (`closes_deferred`)

A story can close ledger entries when it commits.

1. Add `closes_deferred: [DW-5, DW-6]` to the story spec's frontmatter or, in stories mode, to the `stories.yaml` entry. Both are combined.
2. Run `bmad-loop validate`. It warns on unknown ids (`deferred.closes-unknown`), a malformed declaration (`deferred.closes-malformed`) and entries whose status is neither open nor done (`deferred.closes-entry-unreadable`).
3. Run as usual. At the story's commit each entry becomes `status: done <date>` with `resolution: resolved by story <key>`. A story that fails or escalates closes nothing.

A non-list `closes_deferred` in `stories.yaml` stops the manifest from loading. In a spec it is only journaled. If the ledger cannot be read at commit time, the story still commits, nothing is closed, and you get a `declared deferred closes unapplied` notice. Repair the ledger, then run `bmad-loop sweep` to reconcile.

If the ledger lives outside the repo (`implementation_artifacts` configured outside the project tree), the annotation is still written at the commit but is part of no commit; the run journals `deferred-close-external-ledger`. The `stories.yaml` channel is hand-authored: upstream Story Breakdown does not emit `closes_deferred`, so re-deriving `stories.yaml` drops it. Note the intent beside the story if you expect to re-derive.

## Hard gates

A ledger entry can block stories until it is done.

1. In the entry, add a line `gate: 3-2, 3-3`: lowercase, at the start of the line, comma-separated story keys. A token matches a key it equals or prefixes at a `-` (and `3-2` also matches `3-2a-…`), so `3-2` matches `3-2-login` but not `3-20-x`.
2. `bmad-loop validate` fails `deferred.hard-gate` for each actionable story a gate matches, and warns `deferred.hard-gate-unstructured` for a malformed or misspelled gate line (`Gate:`, an indented line, or prose `HARD GATE:` with no `gate:` line).
3. If a run pauses at stage `story-gate` with `<story> is gated by unlanded deferred work`, either set the entry to `status: done <date>`, drop the token, or run `bmad-loop sweep`. Then `bmad-loop resume <run-id>`.

In tickets mode a token names a ticket instead: its ref (`1.2`), or its epic's id (`1`) or folder (`epic-cart`), with no prefix matching. A backlog file name gates nothing, because a run never dispatches a backlog row, so validate warns about it. A v6 story key such as `3-2` is looked up in the `v6_key` the v7 migration keeps on each ticket's `tickets.toml` entry: if exactly one ticket claims it, it gates that ticket. If no ticket or more than one claims it, validate fails it and a run pauses at `story-gate` until you rewrite it. While an unlanded entry carries such a token, an unreadable `tickets.toml` fails validate with kind `probe-failed` and pauses the run. To compare a gate against the queue, validate runs the project's `tickets.py next`, but only while an unlanded entry declares one. See [the format doc](../skills/bmad-loop-sweep/deferred-work-format.md).

Only an explicit `status: done` releases a gate; a missing or misspelled status still gates. Sweep runs are never gated. If the ledger cannot be read, validate fails `deferred.ledger-unreadable` and a run pauses at stage `story-gate` with `<ledger> cannot be read (…)` (journaled `story-gate-unreadable`): fix the file, then resume.

## Answering decisions

Each decision offers options, and each option has one effect:

| Effect      | What it does                                        |
| ----------- | --------------------------------------------------- |
| `build`     | the entry becomes a bundle and is built             |
| `close`     | the entry is set to `status: done` now              |
| `keep-open` | the answer is recorded and the entry is not bundled |

**During a sweep.** An attended `bmad-loop sweep` asks each decision in the terminal: `choice [k1/k2/…] (enter = <recommended>)`. Enter takes the recommendation, and an invalid key asks again. In the TUI, a `⚑ decision needed` banner appears and `a` attaches to the prompt. When you attached this way, the sweep hands the terminal back once the cycle's decisions are answered and prints one of the lines below (a sweep run directly in the foreground keeps the terminal and prints none of them):

- `✓ decisions recorded — sweep continues in the background`
- `! answers saved, but not every decision reached the deferred-work ledger …`
- `! answers saved, but the deferred-work ledger is not fit to publish … — repair the ledger and re-run`

**After a sweep** (decisions an unattended or interrupted sweep left open):

1. `bmad-loop status` shows `deferred-work decisions awaiting an answer: N (bmad-loop decisions)`.
2. Preview with `bmad-loop decisions --list` (or `--json`).
3. Answer with `bmad-loop decisions`, or `d` in the TUI. Each answer prints `closed now`, `queued — the next sweep will build it`, or `kept open (recorded)`.
4. Run `bmad-loop sweep` to build the queued answers.

### Project store and run store

| Store         | Path                                                            | Written by                     | Holds                                  |
| ------------- | --------------------------------------------------------------- | ------------------------------ | -------------------------------------- |
| Project store | `.bmad-loop/decisions.json` (v7: `decisions-<initiative>.json`) | `bmad-loop decisions`, TUI `d` | `build` and `keep-open` answers        |
| Run store     | `.bmad-loop/runs/<run-id>/decisions.json`                       | answers given during a sweep   | every in-run answer, including `close` |

An out-of-band `close` goes straight to the ledger and is not stored. A sweep reads its run store first. It uses a project-store answer only for an id that this triage asks and the run store has not answered (journaled `decision-preanswered`). `bmad-loop decisions` offers only ids that are still open, appear in a past triage, and have no usable project-store answer.

### Stale answers

A stored answer is checked against the option its key selects in the current triage (same label and effect); a mismatch is journaled as `sweep-decision-option-mismatch`. A mismatched keep-open answer is dropped as `stale-option`. A mismatched build answer is still built from its own stored intent, and is dropped only if it has none. An answer that cannot be carried out is dropped: the run journals `sweep-decision-answer-dropped` with a `drop_cause`, notifies you, leaves the entry open, and does not ask that id again for the rest of the run.

| `drop_cause`      | Meaning                                                                    | What to do                                                                  |
| ----------------- | -------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `effect-unlanded` | a build answer from this run never reached the ledger (entry or file gone) | restore the entry if you still want it; a new sweep asks again              |
| `entry-not-open`  | a stored build answer names an entry that is no longer open                | nothing, or reopen the entry                                                |
| `no-intent`       | a build answer has no intent and no matching option supplies one           | answer again in a later sweep                                               |
| `name-collision`  | no unique bundle name, even after `-2` … `-9` suffixes                     | rename the clashing bundles or run again later                              |
| `stale-option`    | a keep-open answer's option is gone or was rewritten                       | `bmad-loop decisions` offers the id again; answer it if it should stay open |

Only a `stale-option` drop removes the project-store entry (committed as `chore(sweep): drop stale deferred-work pre-answer`). At the end of each cycle, store entries for ids that are no longer open are pruned (`decision-preanswers-pruned`). If the ledger cannot be read, the prune is skipped (`sweep-preanswer-prune-refused`) and the stored answers survive.

### Validating decision stores

A stored answer is usable only if it is a JSON object whose `effect` is `build`, `close` or `keep-open`, and whose `key`, `label`, `intent` and `bundle_name` are strings when present. A `close` is accepted only from the run store. `intent` and `bundle_name` count only on a `build`.

| Store problem                                     | Result                                                                                             | What to do                                                   |
| ------------------------------------------------- | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------------ |
| a project-store value fails the check             | treated as unanswered; `bmad-loop decisions` offers the id again                                   | answer it; `build` or `keep-open` overwrites the bad value   |
| project store missing, not JSON, or not an object | read as empty, nothing journaled                                                                   | fix or delete the file                                       |
| a run-store value fails the check                 | kept in the file, reported in `sweep-decisions-reload-failed`                                      | none needed; the id is asked again                           |
| run store cannot be read (permissions, I/O)       | prompts withheld (`sweep-decisions-prompt-withheld`), `N deferred-work decisions not asked` notice | fix the file, then run `bmad-loop sweep` interactively again |

## What gets published

For a spec-only correction under ignored `implementation_artifacts`, the
executing session can request an artifact-only check. The engine first
checks for ordinary changes. If there are none, `verify_dev_bundle` compares
the scoped ignored files with the snapshot taken before this attempt.
A pre-existing file with unchanged size and modification time cannot
satisfy the check. This comparison shows activity, not content quality.
The journal records `bundle-artifact-only-accepted` and the count.
Configured checks, review and ledger closure still apply.

In an isolated worktree, publication separately checks the accepted spec,
its explicitly listed deliverables and destination baselines. A receipt
alone grants no permission to copy files. See the receipt and publication
cases in `tests/test_sweep.py`.

The sweep commits each ledger or store change it makes as its own file-scoped commit: only that file is staged, and the whole file is committed.

| Commit message                                                              | When                                                                                                                                                                             |
| --------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `chore(sweep): record deferred-work decisions`                              | after the decision phase                                                                                                                                                         |
| `chore(sweep): close resolved deferred-work entries`                        | already-resolved entries and decided closes; a landed bundle's close when the ledger is in a store repository; with parallel bundles, once per cycle when no bundle is in flight |
| `chore(sweep): record a deferred bundle's ledger writes`                    | a deferred bundle's reopened close and harvested deferrals when the ledger is in a store repository                                                                              |
| `chore(deferred-work): carry harvested findings from <bundle>`              | an isolated bundle's harvested deferrals when the ledger is in a store repository and the bundle landed with no close, or on resume of a deferred bundle's carry                 |
| `chore(sweep): commit ledger at the sweep cycle boundary`                   | between repeat cycles                                                                                                                                                            |
| `chore(sweep): commit ledger after recovering in-flight bundles`            | on resume, after in-flight bundles are recovered                                                                                                                                 |
| `chore(sweep): commit a ledger write an interrupted phase left unpublished` | on resume, for a write an interrupted phase did not commit                                                                                                                       |
| `chore(sweep): drop consumed deferred-work pre-answers`                     | end-of-cycle prune of the project store                                                                                                                                          |
| `chore(sweep): drop stale deferred-work pre-answer`                         | a `stale-option` drop                                                                                                                                                            |
| `chore(sweep): migrate legacy deferred-work entries to DW format`           | legacy-ledger migration                                                                                                                                                          |
| `chore(sweep): ingest retro action items`                                   | retro action items added to the ledger at sweep start                                                                                                                            |

`bmad-loop decisions` commits each file it wrote separately as `chore(decisions): pre-answer <id>`: the ledger only if a `decision:` line landed, and the project store only for `build` or `keep-open`. A ledger the sweep marked as in doubt blocks every further ledger publish for that run (`sweep-ledger-commit-withheld`).

Every run, sweep or not, also commits the ledger changes it left uncommitted itself (harvested deferrals, bundle closes, a restored ledger), so a session that refuses to finish on a dirty tree never stops on the engine's own writes:

| Commit message                                                   | When                                                                                                                                                                             |
| ---------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `chore(deferred-work): engine bookkeeping before <role> (<key>)` | right before a review session (every cycle), a repair dev session, or a dev retry after a rollback; `<role>` is `review` or `dev`. Squashed into the unit's commit when it lands |
| `chore(deferred-work): restore ledger after deferring <key>`     | after an in-place defer resets the attempt and restores the ledger; stays on the target branch                                                                                   |

Each commits the ledger file alone, with repository hooks and commit signing disabled, and holds only bytes the engine had already written. Nothing is committed when the ledger is gitignored, outside the repository, in a ticket store, or unchanged. A rollback treats these commits as the run's own: it restores a ledger they added and parks no `attempt-preserve` ref for a range that holds only them. A failed commit is journaled (`engine-ledger-commit-failed`) and the session launches anyway.

### Publication refusals

Before committing, the sweep checks the target file. A refusal journals `sweep-ledger-commit-refused` with a `refuse_cause`. A ledger refusal also marks the ledger as in doubt, which withholds later bundles. `bmad-loop decisions` reports the same causes in a `not committed to git: <file> (<cause>)` note, keeps the answer on disk, and still exits 0.

| `refuse_cause`       | Meaning                                                                                 | Fix                                                 |
| -------------------- | --------------------------------------------------------------------------------------- | --------------------------------------------------- |
| `target-absent`      | the file is missing (including a dangling symlink)                                      | restore the file or correct its path                |
| `target-not-a-file`  | the path is a directory, FIFO, device or socket                                         | put a regular file there                            |
| `target-undecodable` | the ledger is not valid UTF-8 (ledger only)                                             | repair the encoding                                 |
| `target-unreadable`  | the OS refused the probe or read (permissions, I/O, symlink loop)                       | fix the path, permissions or storage                |
| `commit-unavailable` | `bmad-loop decisions` only: git ran and failed (not a repo, ignored path, locked index) | commit by hand, or ignore it for a file outside git |

An empty ledger is publishable. A store that is not valid JSON is still publishable.

### Diagnostics

`bmad-loop diagnose [run-id]` collects the publication entries in a "Sweep publication and repeat stops" section. For the raw `message`, `repo` and `error` text, read `.bmad-loop/runs/<run-id>/journal.jsonl`.

| Journal kind                        | Meaning                                                                                                                                                                                                                                                         |
| ----------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `sweep-ledger-commit`               | committed (`message`, `commit`, `file`)                                                                                                                                                                                                                         |
| `sweep-ledger-commit-clean`         | nothing to commit; also seen when the path is gitignored                                                                                                                                                                                                        |
| `sweep-ledger-commit-refused`       | refused before staging (`refuse_cause`)                                                                                                                                                                                                                         |
| `sweep-ledger-commit-unavailable`   | the ledger is in no git repo, or a store commit failed (`repo`, `error`)                                                                                                                                                                                        |
| `sweep-ledger-commit-withheld`      | blocked because the ledger is in doubt (`reason: ledger-in-doubt`)                                                                                                                                                                                              |
| `sweep-bundles-withheld`            | bundles not dispatched (this cycle's, or in-flight ones on resume) because the ledger is in doubt                                                                                                                                                               |
| `sweep-bundle-skipped`              | a bundle skipped whole (`entry-not-open`, `failed-or-escalated-earlier`, `human-chose-keep-open`)                                                                                                                                                               |
| `sweep-bundle-prerequisite-unmet`   | a bundle skipped because a bundle named in its `after` did not land this run (`name`, `dw_ids`, `after`)                                                                                                                                                        |
| `admission-held`                    | parallel bundles: a bundle not yet admitted (`reason`: `prerequisite-pending` waits on its `after`; `overlap-serialized` waits for the other bundles of a sweep a re-cut latched to serial)                                                                     |
| `unit-recut`                        | parallel bundles: a bundle whose pre-check failed is re-cut for re-dispatch from the current target (`story_key`, `trigger`, `attempt`, `preserve_ref`, `worker_run`, `reason`)                                                                                 |
| `overlap-latched`                   | parallel bundles: the first re-cut latched the sweep to one bundle at a time (`scope`, `story_key`, `trigger`)                                                                                                                                                  |
| `coordinator-unavailable`           | `max_parallel` is above 1 but this sweep runs its bundles one at a time (`reason`: `chained-sweep`, `replay`, `v6-sweep`)                                                                                                                                       |
| `nested-sweep-workers-wait`         | in the launching run: an auto-sweep returned or crashed while worker runs of it may still run; the run waits for them (`trigger`, `runs`)                                                                                                                       |
| `nested-sweep-workers-settled`      | in the launching run: no worker run of its auto-sweep runs any more; the run goes on (`trigger`)                                                                                                                                                                |
| `nested-sweep-workers-unread`       | in the launching run: a run or worker that may belong to its auto-sweep could not be read; it is not waited on unless an earlier look saw it running, and the wait goes on for the workers that could be read (`trigger`, `error`)                              |
| `candidate-precheck-mismatch`       | a pre-checked bundle's merge left a target tree other than its verified candidate's; the target is restored and the run pauses (`story_key`, `branch`, `target`, `candidate` — absent when a resume finds the merge already landed —, `candidate_tree`, `head`) |
| `sweep-decision-effect-unavailable` | an answer's ledger effect did not land                                                                                                                                                                                                                          |
| `sweep-decision-effect-reapplied`   | a stored `close` the ledger had not taken was applied again                                                                                                                                                                                                     |
| `sweep-repeat-done`                 | a repeat run stopped (`stop_cause`)                                                                                                                                                                                                                             |
| `sweep-prior-run-holds-closes`      | at a sweep's start: an earlier run still holds closes whose code never landed (`run_id`, `dw_ids`)                                                                                                                                                              |
| `sweep-prior-run-closes-unknown`    | at a sweep's start: an earlier run could not be checked (`run_id`, absent when the runs dir could not be listed; `error`)                                                                                                                                       |
| `engine-ledger-commit`              | the engine committed its own ledger changes (`story_key`, `site`, `commit`, `added`)                                                                                                                                                                            |
| `engine-ledger-commit-failed`       | that commit failed or found nothing to commit; the session launched anyway (`story_key`, `site`, `error`)                                                                                                                                                       |
| `engine-ledger-commit-refused`      | the ledger failed the publication check, so nothing was committed (`story_key`, `site`, `refuse_cause`, `error`)                                                                                                                                                |

A ledger `git status` fault other than "not a repository", or a commit git refuses, ends the sweep as a crash: the run records `run-crash` and writes `crash.txt` in the run dir.

## Recovering unpublished decisions and bundles

**An out-of-band answer was not committed** (`not committed to git: …`):

1. Fix the cause using the [refusal table](#publication-refusals).
2. Commit the named file yourself, e.g. `git add <file> && git commit -m "chore(decisions): pre-answer DW-7"`. Skip this for a file outside git.
3. Do not answer again: the answer is on disk and the next sweep reads it.

**`no decision line was written`.** The entry or the ledger file was removed while the prompt was open (`: the ledger file is gone`, `: the ledger holds no entry for this id`) or could not be checked (`; ledger state unavailable`). A build or keep-open answer is still saved to the project store and is used only if the id is open again. Nothing needs undoing.

**`error: could not record DW-N: …`** (exit 1, the walk stops). Fix the cause it names (config changed mid-prompt, undecodable ledger, lock or write error) and run `bmad-loop decisions` again. Answered ids are not offered again.

**A sweep paused at `story-gate` because a bundle's intent cannot be rebuilt** (`sweep-intent-regen-refused` or `sweep-intent-ledger-refused`):

1. Restore the ledger file or the missing entries, or fix the read fault.
2. Commit the fix if the ledger is tracked.
3. `bmad-loop resume <run-id>`. The intent is regenerated and the bundle re-driven.

**A sweep paused because a bundle close could not read the ledger** (`sweep-bundle-close-refused`): repair the ledger, then `bmad-loop resume <run-id>`. The close repeats without a new session, except after a review-leg close: there resume rolls the attempt back and runs the bundle again from dev.

## When the ledger won't read

A ledger that does not decode as UTF-8 (`ledger-unreadable`) or that the OS refuses (`ledger-inaccessible`) stops or pauses the run, and the ATTENTION notice names the file.

If the sweep **stopped** (the run is finished and cannot be resumed):

1. Repair the ledger: make it valid UTF-8, or fix permissions or storage.
2. Commit the repaired ledger, and commit or stash anything else in the code repo.
3. Start a fresh `bmad-loop sweep`. Completed cycles keep their work.

If the run **paused** (a story run publishing a close, a bundle close, an intent rebuild):

1. Repair the ledger as the notice says.
2. `bmad-loop resume <run-id>`. Resume retries the write, reusing the recorded session result where one exists and otherwise running that leg again. `resume` and `resolve` refuse a sweep run while its ledger still cannot be read.

A missing ledger is not a fault: the sweep finds nothing open.
