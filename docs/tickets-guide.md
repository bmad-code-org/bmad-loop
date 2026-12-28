# Ticket-tree mode (BMAD v7)

Ticket-tree mode drives a BMAD v7 initiative ticket tree. bmad-loop picks the next startable ticket, dispatches `bmad-build-auto ticket <ref>` in a fresh session, verifies and reviews the result, and marks the plan `done` through the project's own `tickets.py`. It follows the orchestrator contract upstream wrote for bmad-loop (BMAD-METHOD `docs/build/autonomous-development-loops.md`). The v6 sprint-status and stories.yaml modes are unchanged and run side by side.

Tickets mode is **experimental**. It is built and tested against BMAD-METHOD main at `61e01f82` (`6.13.0-next`); the contract tests run against `bmad-agent-po`'s `tickets.py` vendored at that commit.

## Prerequisites

1. **Install BMAD v7 and bmad-loop.** Follow [Installing on BMAD v7](setup-guide.md#installing-on-bmad-v7-bmad-setup): `npx skills add bmad-code-org/bmad-loop`, then `/bmad setup bmad-loop`, then `/bmad-loop-setup`. The module record requires `bmad` and `bmad-build-auto` at 6.13.0 or newer and recommends `bmad-agent-po` and `bmad-retrospective`, which tickets mode uses.
2. **Plan the tree with Sofia.** Talk to Sofia, the Product Owner agent (`bmad-agent-po`): she creates the initiative, slices it into epics and stories, writes and refines the tickets, and readies them. She also replans mid-flight and runs the epic closure check. On v7 she replaces `bmad-spec`, `bmad-ticket` and `bmad-correct-course`.
3. **Select the source.** Set `[stories] source = "tickets"` in `.bmad-loop/policy.toml`.
4. **Pick an initiative.** `[core] active_initiative` in `_bmad/custom/config.user.toml` must name an initiative whose folder exists. A parent initiative passes the preflight only under `[scm] isolation = "worktree"` without `gates.retrospective = "auto"`. Sofia records the initiative she creates there, and the `bmad` skill shows, switches, creates or clears it, so you rarely edit the file by hand.
5. **Use a repo store.** With no `_bmad/custom/ticketing-store-config.toml` the store is the repo store. Sofia writes that file only when you connect a tracker or switch stores, and it must then say `store = "repo"`: tracker stores are refused.
6. **Check it.** Run `bmad-loop validate --probes`. Every `run` repeats the same `tickets.*` preflight and refuses on any problem.

| Check id                                                 | Requires                                                                                               |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `tickets.script-missing`                                 | `_bmad/method/scripts/tickets.py` exists. This file is also what marks the project as v7.              |
| `tickets.config-utils-missing`                           | `_bmad/scripts/config_utils.py` exists; `tickets.py` loads it.                                         |
| `tickets.uv-missing`                                     | `uv` is on `PATH`. build-auto runs `tickets.py` with `uv run`.                                         |
| `tickets.initiative-unset`, `tickets.initiative-missing` | `active_initiative` is set and its folder exists.                                                      |
| `tickets.initiative-parent`                              | the active initiative is no parent, unless worktree isolation runs without the auto retrospective.     |
| `tickets.store-not-repo`                                 | the store is a repo store, not a tracker.                                                              |
| `tickets.store-topology` and its siblings                | the store layout is one tickets runs can drive (see [Store layouts](#store-layouts)).                  |
| `tickets.branch-per-run`                                 | a warning: `[scm] branch_per = "run"` puts every ticket on one branch.                                 |
| `tickets.capability`                                     | `tickets.py --help` offers every verb and status bmad-loop needs. Runs only under `validate --probes`. |

`validate` also checks the dev skill's ticket route (`skills.tickets-dispatch*`). A project with leftover v6 artifact keys still resolves v7 paths under `source = "tickets"`, and `validate` warns about them (`bmad-config.v6-keys-ignored`).

### `tickets.py` runs project code

bmad-loop never parses the tree itself. It runs the project's installed `tickets.py` (`next`, `find`, `status`, `mark`) and reads its JSON. `tickets.py` in turn executes the project's `_bmad/scripts/config_utils.py`, so treat both as project code. bmad-loop runs the script with its own interpreter (`-I -B -X utf8`) when the script's `requires-python` allows, and through `uv run --no-project` otherwise.

These surfaces run it: `run` (including `--dry-run` and the selectors), `resume`, `resolve`, `confirm`, the `status` board, `validate --probes`, and plain `validate` only while an unlanded ledger entry declares a `gate:`. The TUI's tickets board and start-run preview run it too, on a worker thread rather than the UI thread, and the board re-reads only when the initiative's files change.

## Tree layout

An initiative folder holds its own `<initiative>.md` and, in a `tickets/` folder, its `tickets.toml` and one folder per epic. Each epic folder holds `<epic>.md` and its retrospective, with its `tickets.toml`, leaf ticket files and plans in its own `tickets/` folder. `backlog/` stays flat.

bmad-loop reads each folder the way the installed `tickets.py` does: a folder with a `tickets/` folder inside it is read there, and any other folder is read as the preview-era flat layout. A preview-era tree therefore still runs with the preview-era `tickets.py` it was installed with. The current `tickets.py` refuses that layout; `bmad migrate method` moves the tree into `tickets/` folders.

A parent initiative, whose `tickets.toml` lists child initiatives in `[[initiative]]` tables, holds no tickets of its own, and each child's folder sits beside the parent's. The preflight refuses a parent (`tickets.initiative-parent`) under `[scm] isolation = "none"`, because sessions in the main checkout read the parent from `config.user.toml`, and under `gates.retrospective = "auto"`, whose session also runs in the main checkout. Set `active_initiative` to one child, or switch to worktree isolation without the auto retrospective. There the parent is an ok line naming its children, and the store checks run once for each child that has a folder: a child declared but not sliced yet is skipped. Each child is held to the `config.user.toml` rule of a shared store whatever its layout (`tickets.own-repo-isolation`). An epic the initiative declares but has not sliced yet has no folder; it holds no tickets, and the tickets gated after it wait for it.

`bmad-loop run` on a parent builds its children one run at a time, taking the first child `next <parent>` lists as ready. It passes over a ready child that has no folder yet (`no-folder`) and one whose first pick finds nothing to dispatch (`drained`). Each child's run records the parent as `parent_initiative`. Before every pick, bmad-loop closes each drained child (below), so the children waiting on it become ready. One line per switch names the next child or why the chain ended. The chain ends when:

- a child's run does not finish (paused, escalated, stopped or crashed). Once `resume` or `resolve` (from the CLI or the TUI) drives that run to finished, the chain goes on to the next child as it does after `run`.
- a stop was asked of the run.
- the `--max-stories` budget is spent (`max-stories`).
- it would build the same child again after a run that landed no ticket (`stalled`).
- a launch check refuses the next child's run, such as a dirty worktree or the child's store (`launch-refused`). `run` exits with that check's exit code.
- no child can start: some still wait on a prerequisite (`waiting`), every child left was passed over (`passed-over`), or every child is done or dropped (`all-done`). A child waiting on a dropped prerequisite still counts as waiting. The end line names each waiting child's unmet prerequisites with their status, for example `initiative-billing on initiative-search (dropped), initiative-ledger (no-folder)`; `open` is a prerequisite whose file sets no status.

Closing a child writes `status: done` into its `<child>.md`. It happens before every pick, both when `run` starts and after each child's run finishes, for every child whose tickets are all done or dropped. That includes a child a stopped or interrupted chain left open, and one drained outside the chain. A line names each child closed.

Under `[scm] max_parallel` above 1, each child's run builds its tickets in worker runs (see [Running tickets in parallel](#running-tickets-in-parallel)). Before closing after such a run, the chain waits up to a minute for that run's worker runs to exit, printing one line while it waits. If one is still live after that, it says it stopped waiting and leaves the child open (`run-live`). A finished child run that still holds tickets its worker runs built but it never landed ends the chain (`fault`, exit 1), closing nothing.

A drained child is left open, with a line naming why, while a run of it is live, or while a run that builds it is paused or otherwise unfinished (resume that run). A sweep of it holds it only while live, and so does a worker run of a parallel run of it; the parallel run itself holds it while unfinished, and a worker whose parallel run is gone holds it as any run does. It is also left open while its first pick still finds work, such as an epic awaiting closure, which a run of the child then does, and while its store is refused.

When `run` starts, it closes only once the launch checks that no child changes have passed (a clean worktree, the skills, plugin trust), so a run they refuse writes and commits nothing. The first child's run journal then records those closes, ahead of its own.

Where the store is versioned, a close is committed as `chore(tickets): <child> done [bmad-loop <run>]` (`[bmad-loop chain <parent>]` for a close before the first child's run), in the code repo (T1) or in the store's own repository (T3/T4). A close that cannot be committed ends the chain (`store-commit-failed`, exit 1).

Each child's run pauses at `epic-boundary` after every epic it finishes, as a one-initiative run does, and no policy key skips that pause. Run `bmad-loop resolve <run-id>` to close the epic with bmad-agent-po and resume, or close and commit it yourself and `bmad-loop resume <run-id>` (see [closure](#epic-retrospective-and-closure)). The resumed run goes on with that child, and once its run finishes the chain goes on to the next child.

`--epic` and `--story` select within one initiative, so `run` on a parent, and its dry run, refuse them with exit 1. `--run-id` names the first child's run; each later child's run gets its own id. `--max-stories` caps the whole chain: each child's run starts with what the runs before it left, counting every ticket they dispatched.

`bmad-loop run --dry-run` on a parent writes nothing. It lists the children in build order, each with its status, closed and total tickets, the prerequisites it waits on and a tag (`next`, `ready`, `ready, passed over (<why>)`, `waiting`, `no folder`, `drained (the run closes it first)`, `done` or `dropped`). It then prints the `next` child's dry run, read through that child's folder, and ends `predicted: chain starts with <child>; later children are chosen as each finishes`, or with the end line `run` prints when no child can start. It closes no drained child, but picks as the tree would read once the run has closed them (a drained child with an epic still to close or break down stays open, as `run` leaves it); the predicted line names those the run closes before its first pick. Its `--max-stories` caps the first child's listing only, and its banner warns when the preflight would refuse the parent.

The TUI's start-run preview lists the same children, tags each drained child `closes first`, and shows the board of the first ready child once those are closed; `run --dry-run` names the exact first pick. A chained child run's [tickets board](tui-guide.md#tickets-board-middle-tickets-mode) shows that child's tickets. A chain the TUI launched runs in one control window, which takes the name of each chained run as the chain moves on, so attach and stop on the current child's run reach it.

## Store layouts

The ticket store is the initiative folder and its plans. Where it lives decides where a ticket's `done` mark lands. `validate --json` reports the layout as `ticket_store`, and every run records it. Resume, resolve and the TUI refuse a store whose layout changed since the run started.

| Layout | Store                                                      | Where the mark lands                                                  |
| ------ | ---------------------------------------------------------- | --------------------------------------------------------------------- |
| T1     | tracked in the code checkout                               | inside the unit's commit, so the plan lands with its code             |
| T2     | an ignored plain folder inside the checkout                | after the code lands; the store is unversioned                        |
| T3     | its own git repository, nested in the checkout and ignored | after the code lands, then a plan-only commit in the store repository |
| T4     | its own git repository outside the checkout                | as T3                                                                 |
| T6     | a plain folder outside any repository                      | as T2                                                                 |

In T1 a commit failure puts the pre-mark plan back; if a resumed commit window finds the plan already marked since the commit started and its commit then fails, the escalation names the plan, for you to restore by hand before resuming.

For T2, T3, T4 and T6 the code commit cannot carry the plan, so the mark is latched on the task when the commit starts and made after `finalize_commit`, or after the merge-back under worktree isolation. A resume replays a latched mark. A failed mark pauses the run at `ticket-tree` and keeps the latch. An unversioned store journals `store-unversioned` once per run.

In T3 and T4 each marked plan (plus the ledger, when the unit wrote to it) gets its own commit, `chore(tickets): <ref> <target> [bmad-loop <run>]`, with `Bmad-Code-*` trailers naming the code commit. Under `mark_done = "never"` nothing is marked, and the plan is committed at `built`. A store commit never overwrites a version of one of its paths that a person has staged, even when the file is gone from disk. A failed store commit is journaled (`store-commit-failed` or `store-commit-foreign-dirt`) and listed by `status`, and the run goes on; it is retried before the run can finish, and one still owed pauses at `ticket-tree` (`store-commit-owed`) so the resume retries it. A landed ticket's harvested deferrals ride its `chore(tickets)` commit. An isolated deferred ticket's harvest (in a parallel run, carried by the parent at the ticket's turn to land), or a resume's replay of it, gets its own best-effort commit, `chore(deferred-work): carry harvested findings from <ticket>`, whose failure is journaled but not retried.

Under worktree isolation a shared store is read in place: the unit worktree's `config.user.toml` is redirected to it. `tickets.own-repo-isolation` fails when that file is tracked or not ignored.

**Refused layouts:**

- **Workspace (T5):** a project root that is not a git repository, with code in several repositories. Every ticket would need a code-repository binding and a done-mark rule across repositories, which bmad-loop does not have yet (`tickets.workspace-unsupported`).
- **Partly tracked or untracked:** an initiative folder only partly tracked, or untracked but not ignored (`tickets.tree-untracked`).
- **Tracked outside the checkout:** a store the code repository tracks but that lies outside `repo_root`, the checkout bmad-loop commits in; the commits bmad-loop makes by path would skip its plans. Under worktree isolation a tracked store must also lie inside the project (`tickets.store-topology`).
- **Tracker store:** `store` is not `"repo"` (`tickets.store-not-repo`). The vendored `tickets.py` refuses a tracker store as well; the preflight refusal is the earlier, clearer one.

## How a run picks

Each pick reads `tickets.py next` and `status`. Candidates are the tickets ready to start or ready to refine, in initiative build order: the epic table's order, then each epic's entry order. Backlog rows are reported but never dispatched. The first candidate decides:

1. an earlier epic that is still open has a `rejected` retrospective → pause at `epic-boundary`;
2. the ticket needs refining → pause at `ticket-refine`;
3. it is a hitl ticket → pause at `ticket-hitl`;
4. it is refined, has a `plan_checkpoint`, and its story file is not approved → pause at `plan-checkpoint`;
5. otherwise dispatch `ticket <ref>`.

Tickets this run already touched are routed by their task state, never re-dispatched blindly. Tickets `in-progress` or `built` that this run did not start are never dispatched or marked: they are journaled `ticket-foreign-active`, and when only they stand in the way the run pauses at `ticket-tree`. When the remaining tickets wait only on tickets this run parked, the run ends with a parked summary. When nothing is left, the run finishes.

`bmad-loop run --epic <id|slug>` limits picks to one epic; the slug may omit its `epic-` prefix. `--story <ref>` runs one ticket, resolved through `tickets.py find`; it must be ready to start or refine. `bmad-loop run --dry-run` prints the build order, each `ticket <ref>` dispatch and the first pause a run would reach, and marks nothing.

A unit's commit carries a `Bmad-Ticket:` trailer, and a `Bmad-Plan:` trailer when the plan lies inside the code checkout (an external store's plan has none). Under worktree isolation its branch is `bmad-loop/<run>/<epic-slug>/<ref>`.

## Running tickets in parallel

Under worktree isolation a tickets run can build several tickets at once:

```toml
[scm]
isolation = "worktree"
max_parallel = 3

[stories]
source = "tickets"
```

Above 1, policy load refuses `isolation = "none"`, `branch_per = "run"`, `merge_strategy = "ff"` (a fast-forward cannot land a ticket cut from an older target) and any source other than `tickets`. `run --spec` exits 2, and `resume` or `resolve` (except `--abandon`) of a sprint or stories run exits 1 before writing anything (the TUI's re-arm and replan refuse it with an error notice); set `max_parallel = 1` for those. `run` on a parent initiative builds each child's tickets in parallel, one child at a time (a child's run-end sweep still runs its bundles one at a time). A sweep on a v7 project fans its bundles out under the same settings; see [Parallel bundles](sweep-guide.md#parallel-bundles).

**Admission.** The run admits ready tickets in build order while a slot is free. A ticket waits until its `after` prerequisites have landed on the target, not merely built, and a ticket of another epic waits until nothing is pending integration. A hitl, refine or refined plan-checkpoint ticket stops new admissions; the running tickets finish and land, then the run pauses on it as described above. An unrefined plan-checkpoint ticket is admitted, and its worker's `plan-checkpoint` pause drains the run (see Draining). Each held admission is journaled `admission-held` with its reason (for `overlap-serialized`, see Overlapping tickets). A ready ticket that a pick-time gate would pause on, such as an open `gate:` entry or a ticket-tree fault, is held quietly while tickets are pending: its `pick-pause` hold carries the pause reason as `detail` and sends no pause notice. The run pauses on it, with its notice, only once nothing is pending.

**Worker runs.** Each admitted ticket is built by a worker run, a run of its own under `.bmad-loop/runs/<worker-run-id>/` with its own state, journal, worktree and `bmad-loop-<worker-run-id>` agent session. Its process output goes to `.bmad-loop/runs/<run-id>/workers/<ticket>.log` in the parent run. A worker stops once its ticket is built; the parent run adopts the unit and lands it.

**Landing.** Tickets land in dispatch order, never completion order: a ticket that finishes first waits behind an earlier one still building. Each is composed on the current target in a candidate worktree, and `[verify]` reruns there per `[scm] verify_candidate`: under the default `if-moved`, only when the target moved since the ticket was cut or the composed tree differs from the ticket's commit; `always` and `never` force it on or off. The target then fast-forwards to the candidate. A conflict or a failing candidate escalates, unless `[parallel] recut_attempts` re-cuts the ticket (see Overlapping tickets); see [Worktree merge-back failures](escalations-guide.md#worktree-merge-back-failures). A deferred ticket lands no code, but the parent run carries its harvested deferrals into the ledger at its turn in the same order, so that ledger commit never lands ahead of an earlier ticket still building.

**Integration lock.** Each landing, its merge hooks and candidate `[verify]` included, holds the repository's integration lock, and a run landing several tickets in a row can retake the lock for each before a waiting run gets a turn. Another run landing into the same repository waits that whole time and pauses at `integration-lock-timeout` once its `[scm] integration_lock_timeout_min` elapses. Unless the landing run's `verify_candidate` is `never`, set that timeout well above its `[verify]` duration; each `[verify]` command can run up to `[verify] command_timeout_min`, which also defaults to 30.

**Shared append-only files.** Two tickets that both append to one file, such as a changelog or an index, conflict when the second is composed. List such files in `[parallel] shared_append` to compose them with git's built-in `union` merge driver instead:

```toml
[parallel]
shared_append = ["CHANGELOG.md", "docs/index.md"]
```

The candidate then keeps both sides' lines as git's union merge interleaves them, in no guaranteed order. Entries are literal project-relative file paths: no globs, quotes, backslashes or whitespace. The attribute reaches only the candidate's merge, through a per-merge `core.attributesFile` in the run directory that copies your global attributes file first; the main checkout, `.git/info/attributes` and tracked `.gitattributes` are never written. A tracked `.gitattributes` or `.git/info/attributes` that gives a listed path another `merge` value wins: the run journals `shared-append-overridden` and composes that path normally. Union resolves only text content conflicts: a delete, a rename or a binary file still escalates, as does a conflict on any unlisted path. It applies to every `merge` or `squash` candidate composition, `max_parallel = 1` included. It has no effect under `merge_strategy = "ff"`, which never merges content,. A sweep bundle merges directly; when the target moved since its dispatch, its pre-check candidate and its direct merge both use the union.

**Overlapping tickets.** Admission keeps apart only what the ticket tree states: `after` prerequisites and the epic barrier above. Two tickets that edit the same lines meet only when the second is composed, and by default that content conflict escalates it and drains the run until you resolve it. Set `[parallel] recut_attempts` above 0 to re-cut the ticket instead:

```toml
[parallel]
recut_attempts = 1
```

What a re-cut does:

- **Keeps the attempt.** Its commit goes to `refs/attempt-preserve-dirty/<run>-<head8>-recut` (pruned with that family under `[scm] preserve_keep`), and its branch in the old worker run stays; `clean` deletes neither. An edit to a skip-worktree-pinned hook config, which that commit cannot hold, is written first to `failed/<key>/recut-<attempt>.patch` in the run dir (`unit-closed` names it). Its worktree and candidate are torn down.
- **Rebuilds the ticket.** A new worker run builds it from the current target, ahead of any new admission, journaled `unit-recut` (`trigger`, `attempt`, `preserve_ref`, `worker_run`, `reason`). On a shared store the ticket's plan is first walked back to `ready-for-dev`; in place, the built plan lived in the discarded worktree. A walk-back that cannot run pauses the run at `ticket-tree`, draining the running workers first, with the ticket still `built` and waiting to land; the resume integrates it again and re-cuts it only if it fails again.
- **Counts the spend, not the ticket.** A re-cut does not count against `--max-stories`, and its sessions count toward the ticket's `[limits] max_tokens_per_story` and worked time.
- **Serializes the epic.** Under `[parallel] serialize_after_overlap` (the default) the first re-cut in an epic latches it to serial (`overlap-latched`). From then on a ticket of that epic, the re-cut one included, is held (`admission-held`, `overlap-serialized`) while another ticket of it is building, waiting to land or waiting to be re-dispatched.
- **Stops at the budget.** Once a ticket has been re-cut `recut_attempts` times, its next conflict escalates and drains as before, and the reason names the kept attempts.

`recut_on = ["conflict", "verify"]` also re-cuts a ticket whose candidate `[verify]` failed on a target that moved since its dispatch; an environment fault, or a failure on a target that did not move, still escalates. Only the parent's integration lane re-cuts, and a resume integrates a ticket left `built` through that lane, so it is re-cut the same way.

Overlaps you know of are cheaper to declare than to re-cut: order the tickets with `after`, list shared append-only files in `[parallel] shared_append`, and give each worker its own port or database through `BMAD_LOOP_SLOT` (see Slots).

**Draining.** When a worker pauses (an escalation, a usage limit, a gate), dies or faults, or the policy, a profile or the plugin grants change on disk, the run drains: it admits nothing new, lets the running workers finish, lands what it can in dispatch order, and pauses at `worker-drain` (or at the stage of an integration pause the lane raised meanwhile). Its pause reason also lists any re-cut tickets still waiting to be re-dispatched, which the resume dispatches. `bmad-loop stop --graceful` drains the same way and then stops; a hard stop also stops every worker run.

The `worker-drain` pause reason names each blocking worker run and its remedy. Resolve a worker paused on an escalation, a usage limit included, with `bmad-loop resolve <worker-run-id>`. When a usage limit drained the run, `bmad-loop resolve <run-id>` on the parent re-arms every usage-limited worker run and resumes the parent in one gesture ([details](escalations-guide.md#parallel-integration-failures)). A worker paused at `plan-checkpoint` or `spec-approval` waits for you: review its plan, then `bmad-loop resume <worker-run-id>` approves it; the parent's resume never does. The parent's resume resumes a worker paused for any other reason (a failed `environment` probe, a story gate); clear the cause first (`bmad-loop status <worker-run-id>` shows it), or the worker pauses again.

**Resuming.** `bmad-loop resume <run-id>` re-adopts live workers, resumes the other paused ones, re-dispatches dead ones and retries a worker whose outcome it could not read or adopt. A dead worker whose run finished but never wrote its final outcome (none, or still the paused one from before you approved it) has the outcome rebuilt from its run state (`worker-outcome-republished`) instead of being resumed. A worker caught between composing its run and publishing its pid is waited out and re-adopted, never resumed a second time. A worker whose launch was cut off before the parent saved its pid has its run id fenced, so that launch can never start, and is then re-dispatched; if that launch had already claimed the run, the worker reads `faulted` until it has composed, or until you remove the claimed run directory when no worker process runs.

**Unreadable outcomes.** A worker whose `worker-outcome.json` is unreadable faults again on every resume. Delete that file (the pause names it), and the next resume rebuilds the outcome from the worker's finished run state or resumes the worker.

**Submodules.** A ticket whose build initialized a submodule fans out like any other: the parent adopts the unit where it stands, in the worker run's worktree, and lands it from there. Tearing that worktree down after the merge-back also removes its private clone of each submodule, so a commit made inside a submodule and not pushed is lost. Push submodule commits from the build.

**Lowering `max_parallel`.** A stopped or drained parallel run resumed with `max_parallel = 1` first lands the tickets its worker runs still hold: it re-adopts or resumes those workers, admits no new one, lands their tickets in dispatch order, then builds the remaining tickets one at a time. Resuming such a run under an `[scm]` config that cannot land them exits 1, naming the tickets and the settings to restore: landing them needs `isolation = "worktree"`, `branch_per = "story"` and a `merge` or `squash` `merge_strategy`.

**Slots.** Each worker's sessions and the commands it runs (`[verify]`, `[environment]` probes, declarative plugin hooks) get `BMAD_LOOP_SLOT` (1-based, at most `BMAD_LOOP_SLOTS`) and `BMAD_LOOP_SLOTS` (`max_parallel`, or the highest slot a leftover worker holds after `max_parallel` was lowered). Use them to give each worker its own port or database. The candidate `[verify]` runs in the parent run under a reserved slot one past every worker's: its commands and probes get `BMAD_LOOP_SLOT` and `BMAD_LOOP_SLOTS` both set to the workers' slot count plus one. Partition by `BMAD_LOOP_SLOT` as an index, not as a share of `BMAD_LOOP_SLOTS`: the candidate pass's slot count is one more than the workers'.

## Pauses and how to clear them

A pick pause fires before the ticket is registered, so a resume re-reads the tree and picks again. A resume never rebinds a unit it already started: it pauses at `ticket-tree` instead. `bmad-loop status <run-id>` and the TUI show the stage; the TUI badges the ticket stages `hitl`, `refine` and `tree`.

| Stage              | Why the run paused                                                                                                                                                            | Clear it                                                                                                                                                                                                              |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ticket-hitl`      | the next ticket is a hitl ticket                                                                                                                                              | build it with a person, then `bmad-loop resume <run-id>`                                                                                                                                                              |
| `ticket-refine`    | the next ticket needs refining, or a blocked ticket has an open unknown                                                                                                       | refine it with bmad-agent-po, then resume                                                                                                                                                                             |
| `ticket-tree`      | `active_initiative` no longer matches the run's pinned initiative                                                                                                             | set it back, then resume                                                                                                                                                                                              |
| `ticket-tree`      | `tickets.py` failed, or a mark (done, park or rollback re-arm) failed                                                                                                         | fix the tree, then resume; the mark is retried                                                                                                                                                                        |
| `ticket-tree`      | a store-repository commit is still owed at run end (`store-commit-owed`)                                                                                                      | commit or unstage the store's own changes to those paths, then resume; the commit is retried                                                                                                                          |
| `ticket-tree`      | only tickets this run did not start stand in the way, or the tree is stalled                                                                                                  | finish or unblock those tickets, then resume                                                                                                                                                                          |
| `ticket-tree`      | the initiative folder holds uncommitted changes the run does not own                                                                                                          | commit or stash them, then resume                                                                                                                                                                                     |
| `ticket-tree`      | under worktree isolation the code repo gitignores a tracked store's plan (`ignored-plan`)                                                                                     | commit the plans with the initiative folder, or gitignore the whole store, then resume                                                                                                                                |
| `ticket-tree`      | on resume, an in-flight unit's ticket was moved (`tickets.py move`) or its plan is gone (`binding-moved`); the reason names the old and new ref and plan, or the missing plan | undo the move (`move` renumbers, so restore the entry and plan, e.g. with git), then resume; or archive the run and start a new one                                                                                   |
| `plan-checkpoint`  | a refined `plan_checkpoint` ticket waits for story-file approval                                                                                                              | review the story file; `resume` records the approval and dispatches                                                                                                                                                   |
| `plan-checkpoint`  | an unrefined `plan_checkpoint` ticket finished its planning leg                                                                                                               | review the plan, then resume; TUI **Request replan** sends it back to `draft`                                                                                                                                         |
| `story-checkpoint` | a `done_checkpoint` ticket committed                                                                                                                                          | resume                                                                                                                                                                                                                |
| `epic-boundary`    | an epic awaits closure, its verdict is `rejected`, or a later ticket waits on an unclosed epic                                                                                | `bmad-loop resolve <run-id>` closes it with bmad-agent-po and resumes; or close and commit it yourself, then resume (see [closure](#epic-retrospective-and-closure))                                                  |
| `epic-boundary`    | an epic's retrospective document could not be committed in the store repository                                                                                               | commit or unstage the store's own changes to it, then resume; the commit is retried                                                                                                                                   |
| `escalation`       | a plan is `blocked` and this run did not park it, or a session escalated                                                                                                      | `bmad-loop resolve <run-id>` (see [Parking and resolve](#parking-and-resolve))                                                                                                                                        |
| `story-gate`       | a deferred-work `gate:` names the ticket, or a gate is a v6 story key no single ticket claims                                                                                 | close the entry or rewrite the token, then resume (see [Ledger and sweeps](#ledger-and-sweeps))                                                                                                                       |
| `story-gate`       | a `tickets.toml` cannot be read for its `v6_key` claims while a v6 story-key gate stands                                                                                      | fix the file, then resume                                                                                                                                                                                             |
| `worker-drain`     | a parallel run: a worker run paused, died, was stopped or faulted, or the policy or plugin grants changed; running workers finished first                                     | clear each worker's own pause as the reason names (see [Running tickets in parallel](#running-tickets-in-parallel)), then `bmad-loop resume <run-id>`; on a usage-limit drain, `bmad-loop resolve <run-id>` does both |

Every resume also checks that this bmad-loop knows the run's work source, that the store layout is unchanged, and the isolation settings. The [escalations guide](escalations-guide.md) covers the stages tickets mode shares with the other modes.

## Marking done and review depth

`[tickets] mark_done` decides who marks a ticket done:

- `"auto"` (default): after the ticket passes verify and review, bmad-loop runs `tickets.py mark <ref> done`. That unblocks the ticket's dependents in `next`.
- `"never"`: the plan stays at `built` for a person to mark.

The build skill writes a plan's `status` during its own session; every other write of `status` and `blocked_*` during a run is bmad-loop's, and none lands while a session for that ticket is live. Each bmad-loop write goes through `tickets.py mark` under a lock, is read back from the plan's frontmatter, and must be a move the plan transition table allows. A plan never moves backward without an explicit reason (park, park-review, repair, rearm, rollback, replan or salvage), and `done` and `dropped` are final. bmad-loop never writes `dropped` and never edits epic or initiative files.

`[tickets] thorough_review` asks build-auto for a thorough pass: `"never"`, `"high-risk"` (default) or `"always"`. Under `"high-risk"` a dev leg reads the ticket's risk from `tickets.py find` and a review leg reads the plan's `risk`. A ticket it selects, by either risk, always gets bmad-loop's follow-up review pass, even under `[review] trigger = "recommended"` when its build recommended none (journal `review-required`): the build's `followup_review_recommended` is written by its own review step, so a build that skipped that step would otherwise reach `done` unreviewed. See the [configuration reference](reference/configuration.md) for both keys.

That holds for a ticket its dev session parks at `awaiting-operator` too: bmad-loop re-opens the plan to `built` (reason `park-review`, since build-auto has no route for the park status) and runs the review before the park commits. The review is asked to park it again, and the actions the dev session listed stay latched, so the ticket parks whatever status the review leaves. A ticket that reaches `done` or parks with no review pass is named on the run summary (`N without a review pass`).

A review converges when the plan is `built` or `done`. A review that times out lands its plan at `built`, never `done`.

## Checkpoints

Checkpoints follow upstream's entries in the epic file:

- **Refined `plan_checkpoint`:** the run pauses at `plan-checkpoint` **before** dispatch. Review the ticket's story file; resuming records the approval (`ticket-story-approved`) and dispatches.
- **Unrefined `plan_checkpoint`:** the run dispatches `ticket <ref> Halt after planning.`, verifies the plan reached `ready-for-dev`, and pauses at `plan-checkpoint`. Nothing is committed yet. Resuming dispatches the build leg on the uncommitted plan, and the unit's commit carries both. A session that builds past the halt pauses the run before its commit.
- **`done_checkpoint`:** the run pauses at `story-checkpoint` after the ticket commits. It skips the pause for the last ticket, at `--max-stories`, and on a graceful stop. On a parallel run the last ticket is the last to land: the pause stays while another dispatched ticket has still to land, and a graceful stop requested while a worker's pause drains the run does not skip it.

## Epic retrospective and closure

Before each pick and at run end, the run checks the epic table. An open epic is finished when every ticket is `built`, `done` or `dropped`. If this run committed one of its tickets, the epic gets its retrospective:

- `gates.retrospective = "auto"` runs `/bmad-retrospective -H <epic-slug>`, verifies `<epic-slug>-retrospective.md` beside the epic file, and commits only that document (in the store repository for T3 and T4; a failed store commit pauses at `epic-boundary` before the closure is recorded, and the resume commits it). A valid document already on disk counts. A dirty tree or a git fault pauses at `epic-boundary` before the session and a stop request stops the run; neither records a closure, so the resume runs the retrospective.
- `"notify"` and `"never"` run no session.

The run records the document's `verdict` (or `unknown` when there is none) and pauses at `epic-boundary`. bmad-loop never writes the epic's file. `bmad-loop resolve <run-id>` opens bmad-agent-po on its closure check, then checks that the epic reads `done` or `dropped` with its epic folder committed, and resumes; `--no-interactive` only checks an epic you closed and committed yourself. Closing and committing it yourself, then `bmad-loop resume`, also works. A `rejected` verdict pauses every later pick while the epic stays open, though fix-up tickets added to the rejected epic still run. Any other verdict pauses once; resuming past an epic still open journals `epic-closure-not-recorded`. A `--story` run checks no epic: it finishes past the epic its ticket finished and journals `retro-run-end-skipped` (`out-of-scope`). Details, flags and refusals: [Epic closure in tickets mode](escalations-guide.md#epic-closure-in-tickets-mode).

## Parking and resolve

When a session parks a ticket for a person (an `awaiting-operator` result, or a review demotion under `[operator] on_review_demotion = "park"`), the unit commits and its plan is marked `blocked` with the reason `awaiting operator: <actions>`, never `done`. Do the actions, then run `bmad-loop confirm <ref>`: it marks the plan `done` (`built` under `mark_done = "never"`) and clears `blocked_*`. The plan is committed with the park record's deletion when the code checkout tracks the store, in the store's own repository when it has one, and not at all in an unversioned store.

When the build session recommended a follow-up review, the park keeps that recommendation (`confirm --list`, `followup_review_recommended` in `confirm --json` and `status --json`) and `confirm <ref>` repeats it with the plan's path. Run the pass after confirming: the plan is then `done` (`built` under `mark_done = "never"`), and bmad-build-auto routes either status to a follow-up review. A parked plan reads `blocked`, which the skill refuses. See [When a parked story's build recommended a follow-up review](escalations-guide.md#when-a-parked-storys-build-recommended-a-follow-up-review).

An escalated ticket is recovered with `bmad-loop resolve <run-id>`. The ticket's plan is the frozen spec, and its `<intent-contract>` block is the intent. The re-arm moves the plan through `tickets.py mark` (back to `ready-for-dev`, or `in-review` for a restore) and clears `blocked_*`; a refused move aborts the re-arm and puts the plan back byte for byte. See [Resolve in tickets mode](escalations-guide.md#resolve-in-tickets-mode).

A code rollback re-arms the plan too: a plan past `ready-for-dev` returns to `ready-for-dev`, and a plan that holds only frontmatter is deleted.

## Ledger and sweeps

On v7 the deferred-work ledger is `deferred-work.md` in the initiative folder. When a ticket's plan reaches `built`, its frontmatter `deferred:` findings are harvested into the ledger, each naming the plan by its path inside the initiative folder.

A ledger `gate:` holds a ticket until the entry closes. In tickets mode a gate token names a ticket ref (`1.2`), or an epic by id (`1`) or folder (`epic-cart`). A backlog file name gates nothing, since backlog rows never dispatch, and neither does an id of `true` or `false`, which `tickets.py` reads as a boolean. `validate` warns about both.

A v6 story key (`1-2-foo`, or its `1-2` prefix) is resolved through the `v6_key` the v7 migration records on each ticket's `tickets.toml` entry: when exactly one ticket claims it, it gates that ticket as its ref would, and messages still show the token as written. A key that no ticket claims, or that two or more claim (both halves of a split `1-2a-…` / `1-2b-…`), fails `deferred.hard-gate` in `validate` and pauses the run at `story-gate` before every ticket until it is rewritten. While an unlanded entry carries such a token, a `tickets.toml` that cannot be read for its `v6_key` claims pauses the run at `story-gate` (journaled `story-gate-unreadable`) and fails `validate` with kind `probe-failed`.

Sweeps run on v7 initiatives with no sprint board; each bundle writes `plan-<slug>.md` in the initiative folder and closes at `built`. A sweep is pinned to the initiative it started on, and pre-answers are kept per initiative in `.bmad-loop/decisions-<initiative>.json`. See [Sweeps on BMAD v7](sweep-guide.md#sweeps-on-bmad-v7) and [Hard gates](sweep-guide.md#hard-gates).

## Watching a run

- `bmad-loop status <run-id>` prints the tickets board: the initiative's tickets grouped by epic in build order, with plan status, flags and the run's phase.
- `bmad-loop status --json` adds a run-level `tickets` object (initiative, store layout, epic closures) and a per-task `ticket` object (ref, epic, plan, pending marks). See the [CLI reference](reference/cli.md).
- The TUI shows a [tickets board](tui-guide.md#tickets-board-middle-tickets-mode), pause-reason and epic-closure viewers, and a tickets preview in the start-run dialog.
- `status --json` carries `max_parallel`, `in_flight` (tickets still building), `draining`, `worker_of` / `worker_slot` (set on a worker run) and a per-task `worker` object (`slot`, `run_id`, `dispatch_seq`, `dispatch_base`, `state`; null on a serial run); `bmad-loop list` nests each worker run under its run; `bmad-loop attach <run-id> --story <ref>` attaches to a ticket's worker; the TUI header lists every live agent.

## Do not downgrade bmad-loop mid-run

A run records its work source. A bmad-loop that does not know `tickets` refuses to resume such a run ("this run's work source 'tickets' is unknown to this bmad-loop") instead of resuming it as a sprint run. Finish or stop tickets runs before installing an older bmad-loop.
