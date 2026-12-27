# CLI reference

Every `bmad-loop` subcommand, its options, its `--json` document, the process exit codes, and the `validate` check ids. `bmad-loop <command> --help` prints the same option list from the installed version. For where run state lives on disk, see [run state](run-state.md); for policy keys, see [configuration](configuration.md).

## Global options

- The top-level parser documents only `-h` and `--version`. A subcommand is required; a missing or unknown one exits 2.
- **`--project PROJECT`** — every subcommand except `relay` accepts it. It names the target project root; the default is the current directory. Before dispatch, these subcommands apply the project's `[mux] backend` choice; a broken `policy.toml` falls back to auto-selection there. Commands that need the policy load it themselves and fail with `error: …`, exit 1.
- **`--json`** — accepted by `validate`, `plugins`, `probe-adapter`, `decisions`, `confirm`, `list`, `status`, `diagnose`, `cleanup` and `clean`. See [Machine-readable output](#machine-readable-output---json).

### Run references

`resume`, `resolve`, `status`, `attach`, `stop`, `delete`, `archive` and `diagnose` take a `run_id` that may be partial. A run's short ref is the segment after the last `-` of its id (`bmad-loop list` prints it).

| Ref                 | Resolves to                                                                                                                 |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| exact run id        | that run                                                                                                                    |
| partial             | the one run whose short ref starts with it, or whose full id ends with it                                                   |
| empty               | refused (`empty run ref`)                                                                                                   |
| no match            | `no such run: <ref>`, exit 1                                                                                                |
| several matches     | `ambiguous run ref '<ref>' matches N runs:` plus each id, exit 1                                                            |
| omitted             | `status`, `attach`, `diagnose` only: the newest run that is not a parallel worker run; `no runs found` and exit 1 when none |
| unreadable run list | refused, naming the fault, when the unreadable entries could change the answer                                              |

`clean --keep RUN_ID` is the exception: it compares full run ids exactly.

## Subcommands

Listed in `bmad-loop --help` order. `--project` is omitted from the option tables below.

### `init`

Installs the hook relay, the bundled `bmad-loop-*` skills, the policy template, and `.gitignore` entries into the target project.

```text
bmad-loop init [--project PROJECT] [--cli PROFILE] [--no-skills] [--force-skills]
```

| Option           | Description                                                                                                                                                                                                                                   |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--cli PROFILE`  | Profile to register hooks for; repeatable. A packaged profile (`claude`, `codex`, `gemini`, `copilot`, `antigravity`, `opencode-http`) or an overlay profile name. Default: the profiles `policy.toml` names across all roles, else `claude`. |
| `--no-skills`    | Skip the skill copy; write only hooks, policy and `.gitignore`.                                                                                                                                                                               |
| `--force-skills` | Replace `bmad-loop-*` skill directories that already exist (default: keep them and print a hint).                                                                                                                                             |

- For each profile, merges a `bmad-loop relay <Event>` registration (absolute path of this installation's console script) into the profile's hook config file. Hookless profiles print `no hooks needed`.
- Copies `bmad-loop-resolve`, `bmad-loop-sweep`, `bmad-loop-map-repos` and `bmad-loop-setup` into each profile's skill tree. In a [workspace](../workspaces-guide.md) it installs into the BMAD repository the policy names. Writes `.bmad-loop/policy.toml` only when it is missing. Appends any missing `.gitignore` lines from `.bmad-loop/runs/`, `.bmad-loop/cache/`, `.bmad-loop/policy.toml`, `_bmad/render/`.
- Exits 1 with `FAIL: …` on an unknown profile, a target path that resolves outside the project, or a hook config file that is not valid JSON.

### `validate`

Runs the preflight checks.

```text
bmad-loop validate [--project PROJECT] [--spec FOLDER] [--render-probe] [--probes] [--json]
```

| Option           | Description                                                                                                                                                                                                                               |
| ---------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--spec FOLDER`  | Validate stories mode against `FOLDER/stories.yaml`. Overrides `[stories] source` and skips the sprint-status gate.                                                                                                                       |
| `--render-probe` | Also run each dev skill's render command in a throwaway copy of `_bmad/` (needs network access).                                                                                                                                          |
| `--probes`       | Also run every `[environment]` probe on this host. All probes run, each bounded by `probe_timeout_s`; any failure is a problem. Also run the launch probe (below). In tickets mode, also run the project's `tickets.py` capability probe. |
| `--json`         | Print the findings as one JSON document.                                                                                                                                                                                                  |

- Exit 0 when no finding has severity `problem`, else 1. Warnings do not change the exit code.
- The `--probes` launch probe launches each distinct role launch whose `generic`-adapter profile declares `parked_prompt_patterns` once, with no prompt, and fails on a startup dialog its first screen shows. A profile without patterns is reported, not launched. Launches run one after another, each watching its screen for a fixed 15 s that `probe_timeout_s` does not change, so a clean launch takes the full 15 s.
- Runs no project-controlled commands, and launches no coding CLI, unless `--render-probe` or `--probes` is given. One exception: in tickets mode, when an unlanded deferred-work entry declares a `gate:` token, it runs the project's `tickets.py next` to compare the gate against the startable tickets.
- Checks are chained: when an earlier gate fails (for example the policy does not load), the checks that depend on it emit nothing. A missing check id means the check did not run, not that it passed. Every id is listed under [validate checks](#validate-checks).

JSON: [`validate --json`](#validate---json).

### `mux`

Lists the registered terminal-multiplexer backends and the selected one, or saves a backend choice.

```text
bmad-loop mux [--project PROJECT] [--clear] [--force] [{set}] [name]
```

| Option / action | Description                                                                                                      |
| --------------- | ---------------------------------------------------------------------------------------------------------------- |
| _(none)_        | Print a `NAME PLATFORM AVAILABLE VERSION SELECTED` table with the selection reason.                              |
| `set <name>`    | Save `name` as `[mux] backend` in `.bmad-loop/policy.toml` (created from the template if missing).               |
| `set --clear`   | Comment the key back out so auto-selection applies.                                                              |
| `--force`       | With `set`: save a name that is not registered in this process (for example a backend installed only elsewhere). |

- Built-in backends: `tmux` (non-Windows) and `psmux` (Windows). Selection precedence is described in [multiplexer backends](../multiplexer-backends.md).
- If the forced backend (`BMAD_LOOP_MUX_BACKEND` or `[mux] backend`) cannot be resolved, the table still prints, then `FAIL: …` and exit 1. Never prompts.

### `plugins`

Lists discovered plugins and their trust grants, or manages a project plugin's grant.

```text
bmad-loop plugins [--project PROJECT] [--json] [{list,enable,accept,revoke}] [name]
```

| Action          | Effect                                                                                                                   |
| --------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `list`          | Default. Print `NAME ORIGIN SURFACE GRANT ENABLED PATH`. Exits 0 whatever the trust state (`validate` owns the verdict). |
| `enable <name>` | Hash the plugin directory without running it and record the grant. Refuses a grant that already exists and changed.      |
| `accept <name>` | Re-pin a granted plugin that changed, after printing the file changes.                                                   |
| `revoke <name>` | Remove the grant (works after the plugin directory is gone).                                                             |

- GRANT is one of `granted`, `ungranted`, `mismatch`, `stale`, `unreadable`, `missing` (grant without a plugin) or `n/a` (no grant needed). The grant store lives outside the project tree, under the [state root](run-state.md#state-root).
- `--json` works only with `list`; with another action it exits 2. A name with `list` exits 1.
- Refuses (exit 1) built-in and entry-point plugins (trusted by provenance; enable those with `[plugins] enabled`), plugins with no executable surface, and an unreadable grant store. Never writes `policy.toml`.

JSON: [`plugins --json`](#plugins---json).

### `adapters`

Lists the registered coding-CLI adapter kinds and which profiles select each.

```text
bmad-loop adapters [--project PROJECT]
```

- Prints `NAME ORIGIN NEEDS MUX PROFILES`. ORIGIN is `builtin` or `external`. A profile's `adapter` field selects its kind (default `generic`).
- Warns on stderr about profiles naming an unregistered kind and about external packages that failed to load; exits 0. A malformed project profile overlay exits 1.

### `probe-adapter`

Collects and sanitizes the data needed to finalize a coding-CLI profile. Alias: `collect-adapter-data`. See the [adapter authoring guide](../adapter-authoring-guide.md).

```text
bmad-loop probe-adapter [--project PROJECT] [--probe] [--transcript TRANSCRIPT] [--session-dir SESSION_DIR]
                        [--binary BINARY] [--model MODEL] [--workspace PATH] [--timeout TIMEOUT] [--out OUT] [--json] cli
```

| Option                      | Description                                                                                                                                                                                                                                              |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cli`                       | Profile name. Hookless (HTTP) profiles are refused.                                                                                                                                                                                                      |
| `--probe`                   | Live capture: one trivial turn in a temp workspace (Codex: a stable per-user probe workspace under the state root; the first run exits 1 until you trust it once), recording only the shape of each hook payload. Default: a scan that launches nothing. |
| `--transcript TRANSCRIPT`   | Transcript file to inspect; skips discovery.                                                                                                                                                                                                             |
| `--session-dir SESSION_DIR` | Directory searched for the newest transcript.                                                                                                                                                                                                            |
| `--binary BINARY`           | Binary for a CLI with no profile; produces a reduced report.                                                                                                                                                                                             |
| `--model MODEL`             | Model for the probe turn (`--probe` only).                                                                                                                                                                                                               |
| `--workspace PATH`          | Also report whether PATH is in the profile's `[workspace_trust]` list; exit 1 unless trusted or when the profile declares no such list.                                                                                                                  |
| `--timeout TIMEOUT`         | Probe turn timeout in seconds. Default: 90.                                                                                                                                                                                                              |
| `--out OUT`                 | Write the report (or JSON document) to this file instead of stdout.                                                                                                                                                                                      |
| `--json`                    | Emit a JSON document instead of the Markdown report.                                                                                                                                                                                                     |

- The hook-registration check (`hooks registered`; JSON `hooks_registered`) reads only the project hook config (the profile's `config_path`, where `bmad-loop init --cli <profile>` registers the relay), never user- or local-scope settings, managed policy or plugin hooks: the same file `validate`'s `hooks.registered` reads. A relay registered only there reads as unregistered, and the next step says so. A broken project config (invalid JSON, unreadable, not a JSON object, or malformed handlers for a declared event) also reads as unregistered, but is reported as a config fault: a warning and a next step to fix that file, in place of the scope explanation.
- Exits 1 when the profile is unknown (without `--binary`), the leak self-check fires (nothing is written), or hook or workspace trust is not `trusted` (the report is still written).

JSON: [`probe-adapter --json`](#probe-adapter---json).

### `run`

Runs the story loop (dev → review → verify → commit) over actionable stories from `sprint-status.yaml`, or from `stories.yaml` in stories mode.

```text
bmad-loop run [--project PROJECT] [--spec FOLDER] [--epic EPIC] [--story STORY] [--max-stories MAX_STORIES] [--dry-run]
```

| Option                      | Description                                                                                                                               |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `--spec FOLDER`             | Stories mode: dispatch from `FOLDER/stories.yaml`. Overrides `[stories] source`.                                                          |
| `--epic EPIC`               | Only stories of this epic. Sprint mode: an integer. Tickets mode: an epic id, slug or `epic-<slug>`. Ignored with a note in stories mode. |
| `--story STORY`             | Sprint mode: `E-S` / `E.S`, a slug fragment, or a full key. Stories mode: a story id. Tickets mode: a ticket ref.                         |
| `--max-stories MAX_STORIES` | Stop after N stories.                                                                                                                     |
| `--dry-run`                 | Print the per-story plan and spawn nothing.                                                                                               |

- Sprint mode selects stories at `backlog` or `ready-for-dev`. A `--story` that matches nothing, matches several stories, or is not actionable exits 1.
- A non-integer `--epic` exits 2 outside tickets mode.
- In tickets mode `run` resolves the selectors against the active initiative before anything is created. `--epic` must name one epic of the initiative table. `--story` goes through `tickets.py find` and must name one ticket that `next` lists as ready to start or to refine (and that is in the `--epic` epic, when both are given). Anything else exits 1. The run then picks only within the selection, and finishes once it has nothing left to start there. `--dry-run` applies the same selection.
- Refused with exit 1 before anything is created on: git below the supported floor, a dirty worktree, a worktree-isolation conflict, missing base skills, a skill tree that leaves the repository under worktree isolation (`skills.tree-outside`), or a failing plugin-trust verdict.
- Under `[skills] user_roots`, `--dry-run` prints one `note:` line on stderr for each skill that resolves from a user root (`~/…`), naming the copy the sessions will load.
- `[stories] source = "tickets"` runs the active initiative's ticket tree. Before anything is created, `run` executes the `tickets.*` preflight (capability probe included) and refuses with exit 1 on a problem, including a ticket store it cannot classify or drive (`tickets.store-topology` and the refusals below). The classified topology is recorded on the run, and `resume`, `resolve` and the TUI refuse a store that changed since; `branch_per = "run"` prints the `tickets.branch-per-run` warning. Each picked ticket is dispatched as `ticket <ref>` and, once verified at `built`, marked `done` under `[tickets] mark_done = "auto"` (left at `built` under `"never"`): inside its unit's commit for a store tracked in the code checkout (T1), after the code lands for a shared store, with a plan-only commit in a store that is its own repository (T3/T4). Under worktree isolation a unit's branch is `bmad-loop/<run>/<epic-slug>/<ref>`.
- On a parent initiative, `run` builds the children one run each: the first child `next <parent>` lists as ready, skipping one with no folder or nothing left to dispatch, then the next after each run that finishes. Before each pick, its first included (after the clean-worktree, skills and plugin-trust checks, and journaled in the first child's run), it marks every drained child's initiative `done` and prints `... closed <child> (drained)`, or `... leaves <child> open (<why>: ...)` while a run holds the child, its first pick still finds work, or its store is refused. It prints `initiative chain <parent>: <child> -> <next>` per switch, or `... ends (<why>)` with each waiting child's unmet prerequisites and their status, and stops at a run that does not finish, including each child's pause at `epic-boundary` after every epic it finishes; `resume` or `resolve` driving that run to finished continues the chain. `--epic` and `--story` exit 1 there; `--run-id` names the first child's run; `--max-stories` is one budget for the whole chain, and the chain ends `max-stories` once it is spent.
- `[scm] max_parallel` above 1 builds up to that many tickets at once, each in its own worker run, and lands them in dispatch order; see [Running tickets in parallel](../tickets-guide.md#running-tickets-in-parallel). `--spec` with it exits 2 (`error: run --spec runs stories mode, …`). On a parent initiative each child's run builds its tickets that way; before closing a finished child, the chain waits up to a minute for that run's worker runs to exit (`... waiting for worker run(s) …`, then `... stopped waiting …` and the child left open `run-live`), and ends `fault` with exit 1 when that run still holds tickets it never landed.
- A launch check that refuses the next child's run of a parent initiative (a dirty worktree, the skills, plugin trust, the child's store) ends the chain `launch-refused`, and `run` exits with that check's exit code.
- `--dry-run` in tickets mode reads the active initiative through its `tickets.py` and marks nothing. It prints the startable tickets in build order (initiative epic table, then entry order), each with its badges, its `ticket <ref>` dispatch (`thorough` when `[tickets] thorough_review` selects it, `Halt after planning.` on an unrefined plan-checkpoint ticket) and its env, then the first pause a run would reach (`predicted:`), the `next` group counts and the tree's problems. A `tickets.py` failure exits 1. On a parent initiative it lists the children in build order (status, closed and total tickets, unmet prerequisites, and a tag: `next`, `ready`, `ready, passed over (<why>)`, `waiting`, `no folder`, `drained (the run closes it first)`, `done` or `dropped`), prints the `next` child's block, and ends `predicted: chain starts with <child>; later children are chosen as each finishes`, or with the chain's end line when no child can start. It closes no drained child but picks as if the run had, and the predicted line names them. `--max-stories` caps the first child's block only, `--epic` and `--story` exit 1, and the banner warns when the preflight would refuse the parent.
- Warns, never refuses, when a role's CLI hook config does not register the bmad-loop relay: one `warning: <roles> (<profile>): the bmad-loop hook relay may be unregistered — <problem>. …` line on stderr per hooked profile, and one `hook-relay-unregistered` journal row per role (`role`, `profile`, `problem`). `<problem>` names the config: missing, not valid JSON, not a JSON object, malformed handlers, no relay, or unreadable. The check reads only the project hook config (the profile's `config_path`, where `bmad-loop init --cli <profile>` registers the relay), never user- or local-scope settings, managed policy or plugin hooks, so a relay registered only there still warns. `bmad-loop validate` reads the same config for `hooks.registered`, so it fails there too. Under worktree isolation only the main-checkout roles (triage, retro) are checked. A dry run does not check.
- Prints `run <id> starting (attach: bmad-loop attach)`, then the run summary; exits 0 once the engine has run.

### `sweep`

Triages open entries in the deferred-work ledger and executes them as bundles through the normal pipeline. With `--archive`, moves closed entries to an archive file instead.

```text
bmad-loop sweep [--project PROJECT] [--no-prompt] [--decisions-only] [--max-bundles MAX_BUNDLES]
                [--only DW-ID,... | --min-severity {low,medium,high,critical}] [--repeat | --no-repeat]
                [--max-cycles MAX_CYCLES] [--dry-run] [--archive] [--before DATE]
```

| Option                      | Description                                                                                     |
| --------------------------- | ----------------------------------------------------------------------------------------------- |
| `--no-prompt`               | Skip decision prompts; run only decision-free bundles.                                          |
| `--decisions-only`          | Triage and record decisions; run no bundles.                                                    |
| `--max-bundles MAX_BUNDLES` | Override `[sweep] max_bundles`.                                                                 |
| `--only DW-ID,...`          | Triage only these open entries (comma-separated). Exclusive with `--min-severity`.              |
| `--min-severity {low,…}`    | Triage entries at this severity or higher. Exclusive with `--only`.                             |
| `--repeat`, `--no-repeat`   | Override `[sweep] repeat` (re-triage newly deferred work after each cycle).                     |
| `--max-cycles MAX_CYCLES`   | Override `[sweep] max_cycles`.                                                                  |
| `--dry-run`                 | List open entries (or, with `--archive`, the entries that would move) and write nothing.        |
| `--archive`                 | Move closed entries to `deferred-work-archive.md`, leaving an id-preserving stub in the ledger. |
| `--before DATE`             | With `--archive` only: archive entries closed before this ISO date.                             |

- `--archive` starts no sessions and combines only with `--dry-run` and `--before`. It is refused while any run of the project may be live.
- A normal sweep has the same launch refusals as `run`, plus a missing `bmad-loop-sweep` skill, and the same hook-relay launch warning (`hook-relay-unregistered`).
- On BMAD v7 a sweep is pinned to the active initiative; a resume refuses with exit 1 while `[core] active_initiative` names another, or when the ticket store's layout changed. See [Sweeps on BMAD v7](../sweep-guide.md#sweeps-on-bmad-v7).
- Prints `sweep <id> starting (attach: bmad-loop attach)`, then the summary. Exits 0, except 1 when the engine crashed on an `--only` sweep.

### `resume`

Continues a paused or interrupted run or sweep.

```text
bmad-loop resume [--project PROJECT] [--accept-baseline] run_id
```

| Option              | Description                                                                                                                                          |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--accept-baseline` | For this resume only, adopt the current HEAD as the baseline of every restarted in-place story instead of preserving commits above the old baseline. |

- Refused with exit 1 for a live engine, a finished run, a sweep whose ledger cannot be read, and the same git-floor, isolation, skill and plugin-trust gates as `run`. Does not require a clean worktree.
- Refused with exit 1, before any side effect, for a story run whose work source this version does not know (the run was started by a newer bmad-loop) or cannot run yet. Do not downgrade bmad-loop while a run is in progress.
- Discards any pending stop request and re-reads the policy and config before continuing.
- Under `[scm] max_parallel` above 1, refused with exit 1 for a sprint or stories run (`run <id>: [scm] max_parallel = N runs tickets only, …`); `resolve` refuses the same runs on every path except `--abandon` (including `--reverify` and `--adopt-branch`), before it writes anything. Resuming a parallel tickets run re-adopts its live worker runs and resumes or re-dispatches dead ones; a worker still escalated or paused for an approval drains the run to `worker-drain` instead; with `max_parallel` lowered to 1 it lands those workers' tickets in dispatch order before building the rest one at a time. A run whose worker tickets have not landed is refused with exit 1 under an `[scm]` config that cannot land them (`run <id>: its parallel units … are not landed yet, …`).
- Prints the same hook-relay launch warning as `run` (`hook-relay-unregistered`). On a run paused with a `hook channel silent:` reason, the warning adds that resuming will hit the same silent channel unless the relay is registered.
- For a story run, prints `warning: run <id>: story '<key>' is still escalated — resume skips it; resolve it with bmad-loop resolve <id>` on stderr for each escalated story, then continues.
- Clears the pause before the engine starts. A resume that fails before that (an adapter, profile or multiplexer error, `error: …`) puts the cleared pause fields back and journals `resume-aborted` with `error` set to the exception class, unless the run finished or was paused again meanwhile; a restore that fails prints `could not restore the pause this resume cleared` and the original error still ends the command. After a resolve re-arm the story is already `pending`, so a plain `resume` re-drives it.

### `resolve`

Resolves an escalated story, then re-arms it and resumes the run. Without a mode flag it launches an interactive resolve agent for a CRITICAL escalation, or bmad-agent-po for a tickets run paused at `epic-boundary`. Procedures: [escalation recovery](../escalations-guide.md#resolve-reverify).

```text
bmad-loop resolve [--project PROJECT] [--story STORY] [--no-interactive]
                  [--restore-patch PATH | --adopt-branch | --adopt-result | --reverify | --abandon]
                  [--resume | --no-resume] [--force]
                  [--at-reset [--margin-min N]] run_id
```

| Option                     | Description                                                                                                                                               |
| -------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--story STORY`            | Story to resolve. Default: the paused story, or with no pause stage the first escalated story.                                                            |
| `--no-interactive`         | Skip the resolve agent (the spec was fixed by hand), then re-arm and resume. With `--abandon`: skip the confirm prompt.                                   |
| `--restore-patch PATH`     | Re-arm the spec to `in-review` and re-apply this saved patch, so review resumes on the attempted change.                                                  |
| `--adopt-branch`           | Commit and merge the kept worktree branch as-is and mark the story done. Worktree isolation only; not for sweeps.                                         |
| `--adopt-result`           | Sweeps only: show a silent-channel triage attempt's `result.json` and, on an explicit `y`, use it as the triage plan. The confirm is never skipped.       |
| `--reverify`               | Keep a DEFERRED (or environment-fault ESCALATED) story's attempt, replay `[verify]`, then review and commit. No dev session; not for sweeps.              |
| `--abandon`                | Close an escalated replay run unmerged: park dirty work on a preserve ref, remove the worktree, keep the branch.                                          |
| `--resume` / `--no-resume` | Resume without prompting / only re-arm. Default: prompt, then resume. Not with `--abandon` (exit 2).                                                      |
| `--force`                  | Proceed when engine liveness cannot be verified. A provably live engine still blocks.                                                                     |
| `--at-reset`               | For a usage limit the coding CLI waits out: wait in the foreground until the recorded reset plus `--margin-min`, then act as `--no-interactive --resume`. |
| `--margin-min N`           | With `--at-reset`: minutes to wait past the reset, an integer of 0 or more. Default: 2.                                                                   |

- `--restore-patch`, `--adopt-branch`, `--adopt-result`, `--reverify` and `--abandon` are mutually exclusive.
- `--adopt-result` acts only on a sweep paused at `escalation` with a `hook channel silent:` reason on a triage task. It prints the attempt's `result.json` path, mtime, size, sha256, plan summary and full document, then asks to adopt it. `--resume`, `--no-interactive` and `--force` never skip that confirm, and any answer but `y`/`yes`, or end of input, exits 0 with nothing written. After a `y` it re-checks the pause, liveness, task and sha256 under the run lock, writes `adopt-<triage-key>.json`, journals `sweep-triage-adopt-confirmed`, then resumes (`--no-resume`: prints the resume hint). Exits 1 with nothing written for any other run, task or pause reason, for a missing, unreadable or invalid `result.json` or one that carries a CRITICAL escalation, and for a file that changed after it was shown. The resumed sweep re-validates the file against the live ledger and pauses `adopt rejected:` when it no longer fits. See [Adopt a silent triage attempt's result](../escalations-guide.md#adopt-a-silent-triage-attempts-result).
- Tickets mode: `--story` takes a ticket ref. The re-arm moves the plan through `tickets.py mark` to `ready-for-dev`, or `in-review` for a restore, and a refused move aborts it. Refused with exit 1 when the ticket store's layout changed since the run started. See the [tickets guide](../tickets-guide.md#parking-and-resolve).
- `--at-reset` reads the pause's recorded `paused_limit_class` and `paused_reset_at`, never the reason text. It takes resolve's other refusals first, then refuses with exit 1, leaving the run unchanged, when the run is not paused on a usage limit, the limit is a blocking one (credit exhaustion, including every opencode quota pause: add credits, then resolve without `--at-reset`), the reset did not resolve to a time, or the reset is more than `[limits] quota_wait_max_min` minutes away (0 = no cap). With `--no-resume`, `--abandon`, `--restore-patch`, `--adopt-branch`, `--adopt-result` or `--reverify`, or `--margin-min` without `--at-reset` or below 0, it exits 2.
- `--at-reset` prints the wake time and journals `at-reset-wait-start` / `at-reset-wait-end`. With the wake time already past it resolves at once. After the wait every check is taken again on the run as it then stands, and it exits 1 with nothing re-armed when the pause is no longer the one it waited on (another story, limit class or reset). Ctrl-C during the wait exits 130 and leaves the run paused, with nothing re-armed.
- Tickets mode, `epic-boundary` pause, no mode flag: opens bmad-agent-po on its closure check of the paused epic (`--no-interactive`: no session), then verifies that the epic reads `done` or `dropped` and its epic folder has no uncommitted change (in the store repository for T3/T4; not checked for an unversioned store). The session's exit code is never trusted. A pass journals `epic-close-verified`, then confirms `resume run <id>?` and resumes; `--story` must name the paused epic. Exits 1, the run still paused, when the check fails (journals `epic-close-unverified`), when the pause names no epic or the epic's retrospective has not run or is not committed (the refusal names the step, then `resume`), when the dev CLI's skill tree has no bmad-agent-po or the dev CLI has no interactive mode, and when the run's store cannot be checked. The session journals `epic-close-session-start` / `epic-close-session-end`. A mode flag keeps the refusal below. See [epic closure](../escalations-guide.md#epic-closure-in-tickets-mode).
- Parallel tickets run paused at `worker-drain` by a usage-limit drain (no lane pause), no mode flag and no `--story`: re-arms every usage-limited worker run in dispatch order through that worker's own `resolve --no-interactive --no-resume` (all its refusals apply; `--force` is never passed on), then resumes the parent. No resolve agent runs. Confirms first unless `--resume`/`--no-resume`; declining writes nothing. `--no-resume` prints `resume when ready: bmad-loop resume <run-id>` and no per-worker hint, or, when a worker re-arm held the resume, the dispatch-base line below. Any other `worker-drain` cause keeps the refusal below. See [parallel integration failures](../escalations-guide.md#parallel-integration-failures).
- In that usage-limit gesture: exits 1 with nothing re-armed when the drain changed since the list it printed (other usage-limited worker runs, or the same ones re-adopted and limited again), or, unless `--no-resume`, when the project config cannot be read. It checks the drain again under the lock that clears the parent's pause and exits 1 without resuming if it changed; a TUI-launched command hands the terminal back only after that check.
- A worker re-arm in that gesture checks the plan's required status at the worker's pinned dispatch base, the commit its re-drive is cut from, not at the target branch. It reads that status only, not the rest of the correction. A worker no longer escalated is skipped, so the command can be re-run. A worker whose own pause is no longer its usage limit is skipped and named with `bmad-loop resolve <worker-run-id>`. A worker re-arm that holds the resume leaves the parent paused after the rest are re-armed, also on a re-run that skips that worker; the line printed says the worker re-drives from its pinned dispatch base, not the target branch. The first refused worker ends it with that worker's exit code, the parent still paused; a recorded worker run with no run directory ends it with exit 1.
- `--reverify --story KEY` on a finished sprint run creates a new replay run for a kept DEFERRED worktree unit. The replay re-verifies the worktree where it stands; the finished run stays finished and is held from `clean`, `delete` and `archive` until the replay run finishes.
- Acts on a run paused at `escalation`, or on an unfinished story run with no pause stage and a story still escalated (a resume whose engine exited before run end leaves this). With no pause stage, `--story` must name an escalated story.
- Refuses with exit 1, leaving the run unchanged, in this order: the engine is live (`still live`; stop it first), the run is neither of the shapes above (any other pause stage, a finished run, a sweep with no pause stage; `--reverify --story` accepts any pause), there is no escalated story, or a DEFERRED story is targeted without `--reverify`. Declining the confirm prompt exits 0 and leaves the run paused.

### `decisions`

Answers deferred-work decisions that earlier sweeps left unanswered.

```text
bmad-loop decisions [--project PROJECT] [--list] [--json]
```

| Option   | Description                                                        |
| -------- | ------------------------------------------------------------------ |
| `--list` | List pending decisions with their options and the recommended one. |
| `--json` | Emit the pending decisions as one JSON document. Implies `--list`. |

- Prompts once per decision. `close` marks the ledger entry done immediately; `build` and `keep-open` are saved to `.bmad-loop/decisions.json` (on BMAD v7, the active initiative's `decisions-<initiative>.json`) for the next sweep.
- Exits 1 if an answer fails to record. Unreadable ledger or run directories produce a `note:` on stderr and exit 0.

JSON: [`decisions --json`](#decisions---json).

### `confirm`

Completes a story parked at `awaiting-operator` once the external actions it lists are done. Nothing is re-driven.

```text
bmad-loop confirm [--project PROJECT] [--list] [--yes] [--reverify] [--json] [story_key]
```

| Option       | Description                                                                                                                                                                |
| ------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `story_key`  | Parked story to confirm.                                                                                                                                                   |
| `--list`     | List parked stories and their owed actions.                                                                                                                                |
| `--yes`      | Skip the per-action acknowledgment prompt.                                                                                                                                 |
| `--reverify` | After the acknowledgments, run the environment probes, then the `[verify]` commands; any failure blocks (exit 1). Nothing runs when no `[verify] commands` are configured. |
| `--json`     | Emit the parked set as one JSON document. Implies `--list`.                                                                                                                |

- After each action is acknowledged, appends an `## Operator Confirmation` section to the spec, sets the spec and board to `done`, removes the park record, and commits the result (best-effort). Declining any action changes nothing and exits 0.
- Tickets mode: `story_key` is the ticket ref, and there is no board. The plan is marked through `tickets.py mark` (`done` under `[tickets] mark_done = "auto"`, else `built`), which clears its `blocked_*` fields. A failed mark exits 1 and keeps the park record.
- Exits 2 without a `story_key`, `--list` or `--json`. Exits 1 when the story is not parked in this checkout or its park record disagrees with the committed state.

JSON: [`confirm --json`](#confirm---json).

### `list`

Lists every run and sweep. Alias: `ls`.

```text
bmad-loop list [--project PROJECT] [--json]
```

- Prints `REF TYPE STATUS RUN ID`, oldest first. Status is `running`, `paused`, `finished`, `stopped`, `crashed`, `interrupted` or `unknown` (see [derived status](run-state.md#derived-run-status)).
- Prints `no runs found` and exits 0 when there are none. A run whose `state.json` cannot be read is listed with TYPE `?` and status `unknown`. When the run listing itself is incomplete, stderr gets `warning: run listing incomplete: …`.
- A parallel run's worker runs are nested under it as `└ <run-id> (worker slot N)`; a worker whose parent is not listed shows at top level with `(worker of <id>)`.

JSON: [`list --json`](#list---json).

### `status`

Shows a run's state: status line, token totals, one row per story (phase, dev and review counts, tokens, commit or defer reason, preserve ref), the sprint backlog remaining (stories mode: the stories done count; tickets mode: the tickets board), and the count of pending decisions.

```text
bmad-loop status [--project PROJECT] [--json] [run_id]
```

- The status line (`status: …`) is `finished`, `PAUSED (<stage>) — <reason>`, `in progress — graceful stop pending (will stop after the current item)` (`… (will stop after in-flight work)` on a parallel coordinator), or `in progress (or interrupted)`.
- A parallel worker run adds `worker of run <id> (slot N)` under the run line. A parallel coordinator adds `parallel: <n>/<max> in flight — <keys>`, and while it drains `draining: <reason> (triggered by <unit>) — admitting no new units`.
- A story row's tokens are followed by `worked <time>`, the worked time banked in `state.json`, in the TUI `time` cell's format (see `worked_s` below). Not shown for a task with no worked time recorded.
- A story row's phase reads `awaiting-merge` for a unit committed in its worktree and awaiting merge-back, as does a ticket's `[run: …]` tag on the tickets board; `state.json` and `--json` keep the phase value `built`.
- A story row's `dev×N review×N` is followed by `↻M` when M of those sessions were uncharged usage-limit relaunches (dev and review together), which is why either count can exceed its cap. Not shown when M is 0.
- For an unfinished story run with no pause stage, each story still escalated adds `escalated: story '<key>' awaiting resolve — bmad-loop resolve <id>` below the status line. Not in `--json`.
- For a tickets run, the footer is the tickets board, read live through the project's `tickets.py status` and pinned to the run's initiative. It shows the run's selectors, the ticket counts by state, then one block per epic in build order: done count, epic status and any recorded closure, and each ticket's state, plan status, flags and this run's phase. A tree that cannot be read prints `tickets board unavailable: <reason>`, and `status` still exits 0. Marks or store commits still owed after landing are listed last.
- Exits 1 with `no runs found`, or on a bad or ambiguous ref (stdout stays empty under `--json`).

JSON: [`status --json`](#status---json).

### `diagnose`

Writes a sanitized diagnostic dump of a run or sweep to hand to maintainers. Alias: `diag`.

```text
bmad-loop diagnose [--project PROJECT] [--all] [--out OUT] [--json] [--max-journal-entries N] [run_id]
```

| Option                    | Description                                                                   |
| ------------------------- | ----------------------------------------------------------------------------- |
| `--all`                   | Dump every run in the project (`run_id` is ignored).                          |
| `--out OUT`               | Write the report or JSON document to this file instead of stdout.             |
| `--json`                  | Emit JSON instead of the Markdown report.                                     |
| `--max-journal-entries N` | Maximum scrubbed journal entries per run; `0` = histogram only. Default: 200. |

- Identifiers are pseudonymized and the output is re-scanned before it is written. If the leak self-check fires, it prints `FAIL: refusing to emit …` on stderr, writes nothing, and exits 1.
- With `--out`, the `ok: …` confirmation goes to stdout in text mode and to stderr under `--json`.

JSON: [`diagnose --json`](#diagnose---json).

### `attach`

Attaches the terminal to a run through the selected multiplexer backend.

```text
bmad-loop attach [--project PROJECT] [--story KEY] [run_id]
```

- Attaches to the run's control window when a sweep is waiting on a decision or no agent session is live; otherwise to the live agent session, selecting its task window first (task windows open detached): the window named for the journal's open session, else the session's highest-index window.
- Exits 1 with `nothing to attach for run <id>` when there is no target; otherwise exits with the multiplexer client's exit code.
- `--story KEY` attaches to the worker run the run (a parallel coordinator) dispatched for that story instead, resolved from the coordinator's worker record, then follows the same rules on that worker run. It exits 1 when the run's state cannot be read, when the run has no worker run for the story, when the record names no valid run id, or when the worker run's `state.json` is gone. With no session to attach to, it prints `nothing to attach for story <key> (worker run <id>)`.

### `stop`

Stops a run. The default is a hard stop. See [stopping a run](run-state.md#stopping-a-run).

```text
bmad-loop stop [--project PROJECT] [--graceful | --cancel-graceful] run_id
```

| Option              | Description                                                                                                   |
| ------------------- | ------------------------------------------------------------------------------------------------------------- |
| `--graceful`        | Let the in-flight story or bundle finish through commit, then stop resumably. Suppresses pending auto-sweeps. |
| `--cancel-graceful` | Withdraw a pending stop request of either mode.                                                               |

- Hard stop: exits 0 once the engine is stopped, or marks a non-finished run with a dead engine `stopped`. A finished run prints `already finished` and exits 1. Exits 1 if the engine's process identity cannot be verified.
- `--graceful` exits 0 when the request is lodged or one is already pending; exits 1 when the run is finished or its engine is provably dead (use `resume`).
- On a parallel tickets run or sweep, a graceful stop admits nothing new, lets the running worker runs settle and lands what it can before stopping. A worker that pauses (a usage limit, an escalation, a gate), dies or faults, or a pause the integration lane raises, leaves the run paused (`worker-drain`, or that lane pause's stage) instead of stopped.
- The `--graceful` confirmation names what the run finishes first: `current item: <key>` (or `current item: none in flight`) on a sequential run, `in flight: <keys>` (the running worker runs, or `none`) on a parallel coordinator.
- On a parallel tickets run or sweep, a hard stop also stops every worker run that is still building: a live parent stops them itself (journaled `worker-stop`), and `stop` then stops any it still finds running, or all of them when the parent's engine is already dead, printing `worker run <id> (<ticket>): stopped` (or `already-finished`) for each one it stops. A worker that cannot be stopped (its run state cannot be read, among other causes) prints `could not be stopped: <why>`, and one whose pid file cannot be checked prints `could not be checked: <why>`; either makes the stop exit 1, and the others are still stopped. The stop also exits 1 when the parent's state cannot be read back to find its worker runs; stop each with `bmad-loop stop <worker-run-id>`.
- A hard stop of a run also reaches the worker runs of each auto-sweep that run started (each sweep run whose `owner_run` names it): a live sweep stops them itself, and `stop` stops any it finds still running, with the same lines. A sweep resumed on its own whose engine still runs is left out: stop it by its own id. A run state that cannot be read while looking for such sweeps prints an error naming it and makes the stop exit 1. A stop of a sweep run or a worker run does not look for such sweeps.
- `--cancel-graceful` exits 1 when nothing was pending.

### `delete`

Permanently removes a run directory and its out-of-tree control-plane directory.

```text
bmad-loop delete [--project PROJECT] [--force] run_id
```

| Option    | Description                                                                                                                        |
| --------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `--force` | Hard-stop a live engine first (this ends its agent session), and skip the live-agent-session guard (skipping it kills no session). |

- Without `--force`, refuses (exit 1) when the engine is provably alive or an agent session that may belong to the project is live. Unverifiable liveness only warns.
- Refuses (exit 1), even with `--force` and before `--force` stops anything, an unfinished worktree-isolated sweep run that still holds ledger closes in a shared ticket store for code that never landed. The message names the entries and `bmad-loop resume <run>`, which lands or reopens them. See [the sweep guide](../sweep-guide.md#sweeps-on-bmad-v7).
- Also refuses (exit 1), even with `--force`, any run of any type whose state cannot be read, and such a sweep run whose config, store topology or ledger cannot be read, or whose pinned initiative is no longer active while its store is shared, since it cannot be told whether it holds such closes. Repair what could not be read and retry; a run you have confirmed holds no closes can be removed by hand.
- Refuses (exit 1), even with `--force` and before `--force` stops anything, a parallel worker run whose parent run has not finished: the parent lands the worker's ticket from its worktree. Let the parent finish, or delete the parent first.
- Also prunes git worktree entries for worktrees the run held. That prune destroys any submodule clone private to a kept unit worktree. Each such clone gets a stderr `warning:` line naming it and the gitlink commit it holds, including a clone whose worktree checkout is already gone (removed by hand, or by an interrupted delete), another run's included, since the prune is repository-wide; the delete is never refused over one. A clone still on disk after the prune (git never prunes a locked worktree, this run's or another's) is reported as surviving, not destroyed.

### `archive`

Compresses a run into `.bmad-loop/archive/<run-id>.tar.gz`, then removes the run directory and its control-plane directory. To archive the deferred-work ledger, use `sweep --archive`.

```text
bmad-loop archive [--project PROJECT] [--force] run_id
```

- `--force` and the live-engine and live-session refusals are the same as `delete`, and so is the refusal (exit 1, even with `--force` and before `--force` stops anything) of a sweep run that holds unlanded sweep ledger closes or cannot be checked for them: nothing restores an archive, so `resume` could never land or reopen them. A worker run whose parent run has not finished is refused the same way. The tarball holds the in-tree run directory only.

### `cleanup`

Removes leftover multiplexer sessions and parked control windows for this project's runs. Scope: [cleanup vs clean](run-state.md#reclaiming-sessions-and-disk).

```text
bmad-loop cleanup [--project PROJECT] [--dry-run] [--json]
```

| Option      | Description                               |
| ----------- | ----------------------------------------- |
| `--dry-run` | List what would be removed; kill nothing. |
| `--json`    | Emit one JSON document instead of text.   |

- Always exits 0. Scan failures and kills that could not be verified are reported on stderr (or in the JSON document).

JSON: [`cleanup --json`](#cleanup---json).

### `clean`

Reclaims disk from concluded runs according to `[cleanup]`. Scope: [cleanup vs clean](run-state.md#reclaiming-sessions-and-disk).

```text
bmad-loop clean [--project PROJECT] [--dry-run] [--keep RUN_ID] [--retain N] [--hard] [--json]
```

| Option          | Description                                                                                                                                                                 |
| --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--dry-run`     | List what would be reclaimed; remove nothing.                                                                                                                               |
| `--keep RUN_ID` | Never touch this run (full id, exact match). Repeatable.                                                                                                                    |
| `--retain N`    | Keep the newest N concluded runs out of archive/delete (still trimmed when `[cleanup] trim_artifacts` is on). Overrides `[cleanup] run_retention`. `0` keeps none by count. |
| `--hard`        | Delete runs past retention instead of archiving them.                                                                                                                       |
| `--json`        | Emit one JSON document instead of text.                                                                                                                                     |

- Exits 0 once the policy loads; per-run faults are warnings on stderr or fields in the JSON document.
- A run that `delete` would refuse because it holds unlanded sweep ledger closes (or cannot be checked for them) is skipped on every arm before anything of it is touched: it is never archived, deleted, trimmed or worktree-reconciled, so its unit worktree survives. Stderr names it and the entries; `--json` (and `--dry-run`) lists it under `protected`.
- A worker run whose parent run is unfinished is skipped and left untouched (`held by coordinator run <id>`); `--json` lists it under `protected`.

JSON: [`clean --json`](#clean---json).

### `tui`

Opens the interactive dashboard. Needs the `tui` extra (`uv tool install 'bmad-loop[tui]'`); without it, prints an install hint and exits 1. See the [TUI guide](../tui-guide.md).

```text
bmad-loop tui [--project PROJECT] [--low-frame-rate]
```

| Option             | Description                                                                                                                                                              |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `--low-frame-rate` | Cap rendering at 15 fps and turn off animations (for slow or SSH links). `[tui] low_frame_rate` does the same. Existing `TEXTUAL_FPS` / `TEXTUAL_ANIMATIONS` values win. |

### `relay`

Writes one session event file from a coding-CLI hook payload on stdin. A hook target that `init` registers, not a command to run by hand.

```text
bmad-loop relay [event]
```

- `event` is the canonical event name (`Stop`, `SessionStart`, …); default `Unknown`.
- Does nothing unless `BMAD_LOOP_RUN_DIR` and `BMAD_LOOP_TASK_ID` are set (the session was launched by bmad-loop). Writes the event to `$BMAD_LOOP_EVENTS_DIR` (default `$BMAD_LOOP_RUN_DIR/events`).
- Always exits 0 and never writes to stdout. Takes no `--project` and never reads policy.

## Machine-readable output (`--json`)

- **stdout** carries exactly one JSON object and nothing else.
- **`schema_version`** is a top-level integer in every document, versioned per command. Changes are additive: a new field may appear without a bump; removing or renaming a field, or changing a field's type or meaning, bumps that command's version.
- **Errors** produce no document: the message goes to stderr, stdout stays empty, and the exit code is nonzero.
- **Verdict commands** emit the full document and also exit nonzero to carry their answer: `validate` (read `ok`) and `probe-adapter` (read `hook_trust` / `workspace_trust`). Parse non-empty stdout whatever the exit code.
- **stderr** carries notes, warnings and `ok:` confirmations. Warnings that text mode prints become document fields in JSON mode where the schema has one.
- **`--out FILE`** (`diagnose`, `probe-adapter`) writes the same bytes `--json > FILE` would; stdout is then empty, and the exit code still carries any verdict.
- `diagnose` and `probe-adapter` documents have sorted keys and pass the leak guard; an optional top-level `backstop_repairs` appears when the guard pseudonymized a stray value.

| Command         | `schema_version` |
| --------------- | ---------------- |
| `validate`      | 1                |
| `plugins`       | 1                |
| `probe-adapter` | 2                |
| `decisions`     | 1                |
| `confirm`       | 1                |
| `list`          | 1                |
| `status`        | 1                |
| `diagnose`      | 4                |
| `cleanup`       | 2                |
| `clean`         | 1                |

### `validate --json`

| Field          | Type           | Meaning                                                                                                                                                            |
| -------------- | -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ok`           | bool           | no finding has severity `problem`; matches the exit code                                                                                                           |
| `mode`         | str            | the work source: `sprint`, `stories` or `tickets` — an open enum                                                                                                   |
| `spec_folder`  | str            | stories spec folder; `""` in the other modes                                                                                                                       |
| `initiative`   | str            | the BMAD v7 active initiative tickets mode drives; `""` in the other modes                                                                                         |
| `era`          | str            | the BMAD config shape the project resolved as: `v6` or `v7`; `""` when the config did not load                                                                     |
| `ticket_store` | object \| null | tickets mode: the classified ticket store (`layout` T1–T4/T6, `placement`, `versioning`, `store_root`, `store_repo`); null when unclassified or in the other modes |
| `counts`       | object         | `{ok, warning, problem}` counts                                                                                                                                    |
| `findings`     | array          | one entry per finding, in the order the checks ran                                                                                                                 |

`mode` is an open enum: a new work source adds a value without a `schema_version` bump, and an existing value never changes meaning. Treat an unknown value as "another mode", never as sprint.

Each finding has `check` (the stable [check id](#validate-checks) — the only field safe to match on), `severity` (`ok` / `warning` / `problem`), `message` (free text), and `detail` (check-specific object, or null).

### `plugins --json`

| Field         | Type        | Meaning                                                                    |
| ------------- | ----------- | -------------------------------------------------------------------------- |
| `plugins`     | array       | one row per discovered plugin, plus one per grant whose plugin is gone     |
| `store_fault` | str \| null | why the grant store could not be read (every row is then judged ungranted) |

Each row: `name`, `origin`, `path` (POSIX path from the code root), `surface` (`{hooks, workflows, python, seeds}` bools), `grant_required`, `status` (the GRANT values above), `enabled` (listed in `[plugins] enabled`), `active` (a launch would run it), `pinned_digest`, `current_digest`, `changed` (list of paths).

### `probe-adapter --json`

| Field                           | Type           | Meaning                                                                             |
| ------------------------------- | -------------- | ----------------------------------------------------------------------------------- |
| `cli`, `binary`                 | str            | probed CLI and binary                                                               |
| `mode`                          | str            | `scan` or `probe`                                                                   |
| `known_profile`, `binary_found` | bool           | a packaged profile exists; the binary resolved                                      |
| `dialect`                       | str \| null    | hook dialect                                                                        |
| `usage_parser`                  | str            | usage parser (`none` without a known profile)                                       |
| `hooks_registered`              | bool \| null   | relay hooks are registered in the project hook config, which parsed without a fault |
| `hook_trust`, `workspace_trust` | str \| null    | `trusted`, `untrusted` or `unverifiable`                                            |
| `declared_events`               | object         | native event → canonical event, as the profile declares                             |
| `version`, `help`               | str \| null    | the CLI's own `--version` / `--help` output                                         |
| `captured_events`               | array          | `{native_event, canonical_event, payload_keys, payload_schema}`                     |
| `transcript`                    | object \| null | location, format and size of the discovered transcript                              |
| `tokens`                        | object \| null | token-schema inference                                                              |
| `warnings`, `next_steps`        | list[str]      | advisory text                                                                       |

### `decisions --json`

`decisions`: pending decisions in ledger order. Each has `id`, `question`, `context`, `recommendation`, and `options[]`; each option has `key`, `label`, `effect`, `intent`, `resolution`, `bundle_name`, and `recommended` (true when `key == recommendation`).

### `confirm --json`

`parked`: stories at `awaiting-operator`, in story-key order. Each has `story_key`, `actions` (list of str), `spec_file`, `spec_status`, `board_status`, `commit` (`""` until a commit carries the park record), `run_id`, `parked_at`, `confirmable`, `confirmation_recorded`, `resumable` (an interrupted confirmation `confirm` will finish), `drift` (human-readable), and `followup_review_recommended` (bool: the build recommended a follow-up review the park skipped; null for a park record that predates the field).

### `list --json`

| Field           | Type        | Meaning                                                                  |
| --------------- | ----------- | ------------------------------------------------------------------------ |
| `runs`          | array       | one entry per run, oldest first                                          |
| `listing_fault` | str \| null | what could not be read; when set, an empty `runs` means "could not list" |

Each run: `ref`, `run_id`, `run_type` (`?` when `state.json` is unreadable), `started_at`, `status`, `paused_stage` (`""` unless paused), `worker_of` (the coordinator run id of a parallel worker run, else null) and `worker_slot` (its 1-based slot, else null). The list stays flat; the text listing nests each worker run under its coordinator.

### `status --json`

Built from the run's `state.json`.

| Field                                               | Type                     | Meaning                                                                                                                                             |
| --------------------------------------------------- | ------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `run_id`, `run_type`, `source`, `started_at`        | str                      | run identity                                                                                                                                        |
| `status`                                            | str                      | `finished`, `paused`, `crashed`, `stopped` or `in-progress`                                                                                         |
| `finished`, `stopped`, `crashed`                    | bool                     | raw flags                                                                                                                                           |
| `graceful_stop_pending`                             | bool                     | a graceful stop request is pending and the engine is not dead                                                                                       |
| `crash_error`                                       | str \| null              | crash message                                                                                                                                       |
| `paused_stage`, `paused_reason`, `paused_story_key` | str \| null              | pause context                                                                                                                                       |
| `cache_read_weight`                                 | number                   | cache-read token weight from the run's policy snapshot                                                                                              |
| `tokens`                                            | object                   | `{raw, weighted}` run totals                                                                                                                        |
| `adapters`                                          | object \| null           | `{dev, review, triage, retro: {name, model}}` from the policy snapshot                                                                              |
| `sweeps_refused`                                    | object                   | auto-sweep trigger → refusal reason; `{}` when none                                                                                                 |
| `tickets`                                           | object \| null           | tickets runs only, below; null for every other source                                                                                               |
| `max_parallel`                                      | int                      | `[scm] max_parallel` from the run's policy snapshot; 1 for a serial run                                                                             |
| `in_flight`                                         | array                    | story keys whose worker run is still building, in dispatch order; `[]` when none                                                                    |
| `draining`                                          | object \| null           | the drain record (`reason`, `trigger_unit`, …) while the coordinator admits no new units, kept on the pause or stop it settles into; null otherwise |
| `worker_of`, `worker_slot`                          | str \| null, int \| null | the coordinator run id and 1-based slot when this run is a worker run; null otherwise                                                               |
| `recut_pending`                                     | array                    | re-cut story keys (failed integration candidate) whose replacement worker run is not yet recorded, in re-cut order; `[]` when none                  |
| `tasks`                                             | array                    | one entry per story                                                                                                                                 |

Each task: `story_key`, `epic`, `phase`, `attempt`, `review_cycle`, `dev_usage_relaunches` and `review_usage_relaunches` (int: the uncharged usage-limit relaunches counted inside `attempt` and `review_cycle`, which is why either can exceed its cap), `tokens` (`input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `raw`, `weighted`), `worked_s`, `restart_worked_s` and `worked_since` (below), `commit_sha`, `defer_reason`, `preserve_ref`, `followup_review_recommended` (bool: the build session recommended a follow-up review), `recut_count` (int, present only on a unit the coordinator re-cut: how many times), `adapters_used` (`{role: {name, model}}`), `ticket` (object or null, below), `worker` (object or null, below).

`worked_s` and `restart_worked_s` (number or null) are the seconds the engine banked working the task: across every attempt, and since the work last started over. They leave out pauses, stops, usage-limit waits and parked permission prompts, and count wall time, so host sleep during a live session counts. `worked_since` (number or null) is the epoch seconds at which the stretch the engine is timing now began, null while none is open; a running stretch is not in the two totals until the engine banks it. All three are null for a task whose run recorded no worked time.

`tokens_by_model` (object, present only when some session of the task recorded a per-model split) maps each model id, and `<unattributed>`, to `{input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens}` summed over the task's sessions (see the [run directory](run-state.md#run-directory)). It sums to `tokens` when every session was split; it never changes `tokens`.

`adapters_used` reports each role's last session that stamped an adapter. Its `model` is the configured model (`""` for the CLI default). `models_used` lists the models that session was observed to run (see the [run directory](run-state.md#run-directory)) and is present only when some were observed, so a role whose latest session observed none shows no `models_used` even when an earlier one did.

`epic` is always an integer. A unit of a source with no integer epics (stories, sweep, tickets) reports `0`; a ticket's epic is in its `ticket` object.

`tickets` (run level): `initiative` and `initiative_folder` (the pinned initiative), `parent_initiative` (the parent initiative whose child the run builds, or null), `epic_filter` (the `--epic` slug, or null), `store_topology` (`{layout, placement, versioning, store_root, store_repo}`, or null when none was recorded), `epic_closures` (epic slug → recorded closure verdict) and `epic_closures_acked` (epic slugs whose closure pause was resumed past).

`repositories` (per task, only in a workspace run): code repository name to `base`, `target`, and once known `commit` and `landed`.

`ticket` (per task): `ref`, `id`, `epic_slug`, `epic_id`, `title`, `plan` (the absolute plan path recorded at the pick), `done_pending` (bool: a shared-store `done` mark is still owed), `park_pending` (the owed park's reason, or null) and `commit_pending` (bool: under `mark_done = "never"`, the store-repository commit of the `built` plan is still owed). It is null for a task with no ticket. A plan's live status is not part of the document, because it is not in `state.json`; the text board reads it.

`worker` (per task): the coordinator's record of the worker run building the unit, copied from the run's own `state.json`: `slot`, `run_id`, `dispatch_seq`, `dispatch_base` and `state` (`running`, `built`, `deferred`, `paused`, `faulted`, `dead`, `stopped`, `integrated`, or `recut`: re-cut and waiting in `recut_pending`, with no worker process). It is null for a task with no worker run, which is every task of a serial run. The worker run's own state is not read: run `status --json` on `worker.run_id` for it. On a `worker-drain` pause, `paused_story_key` names the drain's trigger unit, not every in-flight unit.

These objects and the parallel fields above are additive, so the schema version stays 1. Tickets pause stages (`ticket-hitl`, `ticket-refine`, `ticket-tree`) are values of `paused_stage`, an open string; tickets runs also pause at `plan-checkpoint`, `story-checkpoint`, `epic-boundary`, `escalation`, `story-gate` and, when run in parallel, `worker-drain`.

### `diagnose --json`

| Field          | Type   | Meaning                                                                                                  |
| -------------- | ------ | -------------------------------------------------------------------------------------------------------- |
| `generated_at` | str    | timestamp                                                                                                |
| `tool_version` | str    | bmad-loop version                                                                                        |
| `env`          | object | OS, Python, package, multiplexer, tmux and git versions                                                  |
| `runs`         | array  | per run: identity, flags, policy, phase histogram, token totals, `tasks`, `journal`, `files`, `warnings` |

### `cleanup --json`

The `--dry-run` plan and the outcome share this shape.

| Field         | Type   | Meaning                        |
| ------------- | ------ | ------------------------------ |
| `dry_run`     | bool   | plan (true) or outcome (false) |
| `sessions`    | object | agent sessions (below)         |
| `ctl_windows` | object | control windows (below)        |

`sessions`: `removed` (run ids whose session kill was attempted), `live` (left alone), `unverifiable_pid` (subset of `removed` whose engine liveness could not be proven), `legacy_leftovers` (sessions a legacy registry still holds), `superseded_ctl_sessions` (a pre-upgrade control session an earlier release named in this project's own registry; never in `legacy_leftovers`), `legacy_kill_commands` (each such session mapped to the command that ends it, `null` when the backend is not psmux; a session a run may own, or whose name cleanup could not confirm, is left out), `legacy_unverified`, `superseded_ctl_unverified` (a check on this project's own registry for such a session, or one that withholds its command, could not be made), and `scan_error` (present only when the scan failed).

`ctl_windows`: `removed` (verified gone, or would close under `--dry-run`), `survived`, `unverifiable` (kill outcome could not be checked), `undetermined` (kept because the window's state could not be read), `scan_error` (str or null; when set, the other lists mean "no answer").

### `clean --json`

The `--dry-run` plan and the outcome share this shape.

| Field                                         | Type        | Meaning                                                                    |
| --------------------------------------------- | ----------- | -------------------------------------------------------------------------- |
| `dry_run`                                     | bool        | plan (true) or outcome (false)                                             |
| `policy`                                      | object      | effective `retain`, plus `retention_days`, `archive_old`, `trim_artifacts` |
| `freed_bytes`                                 | int         | estimated bytes reclaimed                                                  |
| `worktrees`                                   | list[str]   | worktree paths torn down                                                   |
| `trimmed`, `archived`, `deleted`, `protected` | list[str]   | run ids                                                                    |
| `unverifiable_pid`                            | list[str]   | touched runs whose engine liveness could not be proven                     |
| `state_dirs_swept`                            | int         | orphaned out-of-tree state directories reclaimed                           |
| `listing_fault`, `state_dir_fault`            | str \| null | what could not be read                                                     |
| `worktree_faults`                             | list[str]   | `"<run id>: <fault>"` per run whose teardown was incomplete or skipped     |

## Exit codes

| Code | Name          | Meaning                                                                                                                                                                                                                                                                |
| ---- | ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | `OK`          | Success. On POSIX, Ctrl+C during a run's engine loop ends the run as a resumable `stopped` run and also exits 0.                                                                                                                                                       |
| 1    | `FAILURE`     | A command failed or refused, an unexpected error was caught (`error: …` on stderr), or a verdict command (`validate`, `probe-adapter`) reported a failing verdict.                                                                                                     |
| 2    | `USAGE`       | The invocation was malformed: rejected by argument parsing, or a flag combination a command refuses (`plugins <action> --json`, `resolve --abandon --resume`, `confirm` with no story key and no `--list` / `--json`, `run --spec` with `[scm] max_parallel` above 1). |
| 130  | `INTERRUPTED` | Ctrl+C outside a run's engine loop (config load, setup, a non-run command). Prints `interrupted` on stderr.                                                                                                                                                            |

Codes 3–129 and 131 and above are unallocated.

## validate checks

Every finding's `check` is one of these ids. Severity is `ok`, `warning` or `problem`; only `problem` fails `validate`.

| Check id                               | Severity               | What it checks                                                                                                                                                                                        |
| -------------------------------------- | ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `bmad-config`                          | ok / problem           | BMAD config loads and artifact paths resolve; on BMAD v7 the ok line names the era and the active initiative                                                                                          |
| `bmad-config.initiative-unset`         | warning                | BMAD v7 with no `[core] active_initiative`: artifacts resolve to the output folder                                                                                                                    |
| `bmad-config.v6-keys-ignored`          | warning                | a mixed install resolved as BMAD v7 for tickets mode, ignoring leftover v6 artifact keys                                                                                                              |
| `workspace.layout`                     | ok                     | in a workspace, the resolved BMAD and code repositories and the isolation mode                                                                                                                        |
| `workspace.targets`                    | warning                | workspace items with no valid `repos` assignment, or assignments that cannot be read                                                                                                                  |
| `workspace.verify`                     | warning                | a workspace code repository with no verification commands                                                                                                                                             |
| `policy`                               | ok / problem           | `.bmad-loop/policy.toml` loads                                                                                                                                                                        |
| `policy.deprecated`                    | warning                | a deprecated `policy.toml` key still loads (for example an empty-name `[engine]` block)                                                                                                               |
| `policy.isolation-repo-root`           | problem                | `isolation = "worktree"` with the project outside the code root                                                                                                                                       |
| `policy.isolation-shared-artifact-dir` | warning                | under worktree isolation, an artifact dir shared with the main checkout                                                                                                                               |
| `policy.model-qualified`               | warning                | an opencode-http role model that is not `provider/model`                                                                                                                                              |
| `policy.extra-args-unservable`         | warning                | an opencode-http role's `extra_args` repeats an adapter-owned serve flag                                                                                                                              |
| `policy.effort-unsupported`            | warning                | `effort` set on a profile whose adapter ignores it                                                                                                                                                    |
| `policy.bypass-dropped`                | warning                | an explicit `extra_args` drops the profile's `bypass_args`                                                                                                                                            |
| `adapter.permission-mode-unsupported`  | problem                | a role's profile cannot run its `permission_mode` on this platform                                                                                                                                    |
| `adapter.permission-mode`              | ok / warning           | each role's permission posture; a warning for sandboxed Codex under worktree isolation when no linked-worktree gitdir grant rides                                                                     |
| `adapter.launch-probe`                 | ok / warning / problem | `--probes`: each distinct `generic`-profile launch; a startup dialog is a problem, an unseen screen a warning; ok with nothing launched if no patterns                                                |
| `adapter.profile`                      | problem                | a role's adapter name does not resolve to a loadable profile                                                                                                                                          |
| `adapter.binary`                       | ok / problem           | the profile binary is on `PATH`                                                                                                                                                                       |
| `adapter.binary-unrunnable`            | warning                | a packaged profile's binary is on `PATH` but `--version` fails                                                                                                                                        |
| `adapter.httpx`                        | ok / problem           | `httpx` is importable for an opencode-http profile                                                                                                                                                    |
| `adapter.launch-args-unservable`       | warning                | an opencode-http profile's `launch_args` cannot form a valid serve command                                                                                                                            |
| `adapter.opencode-version`             | ok / warning           | the OpenCode server API an opencode-http binary's `--version` reports is supported                                                                                                                    |
| `adapter.codex-version`                | ok / warning           | a Codex binary accepts `--no-daemon` (>= 0.156) and the profile's `launch_args` pass it                                                                                                               |
| `adapter.hookless`                     | ok                     | the profile is hookless, so hook checks are skipped                                                                                                                                                   |
| `adapter.kind`                         | ok / problem           | the profile's `adapter` kind is registered                                                                                                                                                            |
| `adapter.external`                     | warning                | a third-party adapter entry point failed to load                                                                                                                                                      |
| `adapter.external-profile`             | warning                | a third-party profile entry point failed to load                                                                                                                                                      |
| `hooks.config-parse`                   | problem                | the hook config file is not valid JSON, is not a JSON object, or has malformed handlers                                                                                                               |
| `hooks.registered`                     | ok / problem           | relay hooks are registered for the profile's events in the project hook config, where `init` writes them; user- or local-scope settings are not read                                                  |
| `hooks.events-incomplete`              | ok / warning           | a mapped hook event besides Stop has no relay; the warning names `bmad-loop init --cli <profile>`, or the CLI version it needs                                                                        |
| `hooks.trust`                          | ok / problem           | Codex project hook trust is current                                                                                                                                                                   |
| `hooks.relay-path-unsafe`              | warning                | a registered relay path has shell metacharacters the host's quoting leaves unsafe                                                                                                                     |
| `hooks.relay-present`                  | ok / problem           | each registered relay executable exists and is usable                                                                                                                                                 |
| `hooks.relay-stale`                    | warning                | a registered relay path differs from this installation's relay                                                                                                                                        |
| `queue.sprint-status`                  | ok / problem           | sprint mode: `sprint-status.yaml` loads; counts actionable stories                                                                                                                                    |
| `queue.sprint-status-unknown-keys`     | warning                | sprint mode: unknown keys in `sprint-status.yaml` were ignored                                                                                                                                        |
| `queue.nested-specs`                   | warning                | sprint mode: spec-like files in artifact subdirectories, or unreadable subdirectories                                                                                                                 |
| `queue.stories-manifest`               | ok / problem           | stories mode: `stories.yaml` and `SPEC.md` are valid                                                                                                                                                  |
| `git.worktree-clean`                   | ok / problem           | the code root's worktree is clean                                                                                                                                                                     |
| `git.probe`                            | problem                | the git check itself failed (spawn, timeout, error)                                                                                                                                                   |
| `git.version`                          | ok / problem           | host git meets the supported floor                                                                                                                                                                    |
| `git.render-tracked`                   | warning                | the rendered-skill output dir is tracked by git                                                                                                                                                       |
| `deferred.ledger-unreadable`           | problem                | the deferred-work ledger cannot be read                                                                                                                                                               |
| `deferred.ledger-untracked`            | warning                | the ledger is neither committed nor gitignored                                                                                                                                                        |
| `deferred.ledger-ignored-isolated`     | warning                | the ledger is gitignored under worktree isolation, so session writes are lost                                                                                                                         |
| `deferred.hard-gate`                   | ok / problem           | an actionable story or ticket is gated by a not-`done` ledger entry; tickets mode also fails a v6 key no single ticket claims, or a tree fault                                                        |
| `deferred.hard-gate-unstructured`      | warning                | a not-done entry declares a gate `validate` cannot enforce (malformed, empty or misspelled `gate:`, or a prose-only `HARD GATE:`)                                                                     |
| `deferred.closes-malformed`            | warning                | a spec's `closes_deferred` has an unreadable shape                                                                                                                                                    |
| `deferred.closes-entry-unreadable`     | warning                | `closes_deferred` names entries that are neither open nor done                                                                                                                                        |
| `deferred.closes-unknown`              | warning                | `closes_deferred` names ids not in the ledger                                                                                                                                                         |
| `operator.actions-malformed`           | warning                | sprint mode: a parked story's `operator_actions` declares nothing readable                                                                                                                            |
| `operator.confirm-interrupted`         | warning                | sprint mode: a confirmation signed the spec but never advanced the board                                                                                                                              |
| `operator.registry-stale`              | warning                | sprint mode: a park record disagrees with the spec or board, so `confirm` will refuse it                                                                                                              |
| `operator.park-record-missing`         | warning                | sprint mode: the board parks a story that no park record claims                                                                                                                                       |
| `plugins.manifests`                    | ok / warning / problem | every `plugin.toml` parses (problem); unsupported manifests are skipped (warning)                                                                                                                     |
| `plugins.trust`                        | ok / problem           | project plugins are granted and unchanged, and the grant store is readable                                                                                                                            |
| `plugins.validate`                     | ok / warning / problem | enabled bundled plugins pass the self-check a run makes at start (problem); a plugin that fails to load is disabled by a run (warning)                                                                |
| `mux.backend`                          | ok / problem           | the selected multiplexer backend is available                                                                                                                                                         |
| `mux.preflight`                        | problem                | multiplexer selection or readiness raised an error                                                                                                                                                    |
| `mux.backends-detected`                | ok / warning           | inventory of detected backends when more than one is registered; detection failure (warning)                                                                                                          |
| `mux.backend-probe`                    | warning                | a registered backend's platform or availability probe raised an error                                                                                                                                 |
| `mux.selection`                        | ok / warning           | why the backend was selected; `fallback` is a warning                                                                                                                                                 |
| `mux.external-backend`                 | warning                | a third-party multiplexer backend entry point failed to load                                                                                                                                          |
| `host.process`                         | ok / problem           | the process host resolves; an unknown `BMAD_LOOP_PROCESS_HOST` is a problem                                                                                                                           |
| `host.win32-on-wsl-path`               | warning                | a Windows interpreter is working on a WSL UNC project path                                                                                                                                            |
| `notify.desktop-unavailable`           | warning                | `[notify] desktop` is on but the platform has no desktop notifier                                                                                                                                     |
| `environment.probes-not-run`           | ok                     | probes are configured but `--probes` was not passed                                                                                                                                                   |
| `environment.probes-none`              | ok                     | `--probes` was passed with no probes configured                                                                                                                                                       |
| `environment.probe`                    | ok / problem           | one per probe under `--probes`; `detail.status` is `pass`, `fail`, `timeout` or `interrupted`                                                                                                         |
| `skills.base`                          | ok                     | the dev primitive and review layers are present                                                                                                                                                       |
| `skills.base-missing`                  | problem                | the dev primitive or a review-layer skill is not installed                                                                                                                                            |
| `skills.base-incomplete`               | problem                | the dev primitive is missing marker files                                                                                                                                                             |
| `skills.base-shim`                     | problem                | the legacy dev primitive is unusable and the new one is absent                                                                                                                                        |
| `skills.dev-renderer`                  | problem                | a renderer-stub primitive lacks its renderer script                                                                                                                                                   |
| `skills.dev-renderer-sources`          | problem                | a renderer stub's render sources are unresolved                                                                                                                                                       |
| `skills.dev-renderer-config`           | problem                | a renderer stub's central config layer is missing                                                                                                                                                     |
| `skills.dev-render-probe`              | ok / problem           | `--render-probe` only: the stub's render command succeeds in a temp copy                                                                                                                              |
| `skills.customize-legacy`              | warning                | customize overrides named for the legacy dev primitive no longer apply                                                                                                                                |
| `skills.customize-unreadable`          | warning / problem      | a customize override is not valid TOML, or keys an array entry on an `id`/`code` that is not a non-empty string; a problem on a BMAD v7 tree                                                          |
| `skills.review-layers-empty`           | problem                | the dev primitive has no enabled review layer                                                                                                                                                         |
| `skills.review-layer-missing`          | problem                | a referenced review-layer skill is not installed                                                                                                                                                      |
| `skills.review-layer-unresolved`       | warning                | a conditionally referenced review-layer skill is not installed                                                                                                                                        |
| `skills.review-selection-invalid`      | problem                | BMAD v7: `workflow.review` is not `none`, `quick`, `thorough` or `auto`                                                                                                                               |
| `skills.stories-dispatch`              | ok                     | stories mode: the dev primitive supports folder+id dispatch                                                                                                                                           |
| `skills.stories-dispatch-missing`      | problem                | stories mode: the dispatch probe file is missing                                                                                                                                                      |
| `skills.stories-dispatch-stale`        | problem                | stories mode: the dev primitive lacks folder+id dispatch                                                                                                                                              |
| `skills.tickets-dispatch`              | ok                     | tickets mode: the dev primitive resolves a ticket from the ticket tree                                                                                                                                |
| `skills.tickets-dispatch-missing`      | problem                | tickets mode: the dispatch probe file is missing                                                                                                                                                      |
| `skills.tickets-dispatch-stale`        | problem                | tickets mode: the dev primitive predates the ticket tree                                                                                                                                              |
| `skills.sweep`                         | ok                     | the `bmad-loop-sweep` skill is present in the triage skill trees                                                                                                                                      |
| `skills.sweep-missing`                 | problem                | `bmad-loop-sweep` is not installed in a triage skill tree                                                                                                                                             |
| `skills.sweep-incomplete`              | problem                | `bmad-loop-sweep` is missing files                                                                                                                                                                    |
| `skills.root`                          | ok                     | where a driven skill was found: `detail` `{profile, tree, skill, root, origin}`, `origin` is `project` or `user` (validate only)                                                                      |
| `skills.tree-outside`                  | warning / problem      | a skill tree, or a required skill linked in it, resolves outside the project or repository; a problem under worktree isolation when the target is outside the repository (also refused at preflight)  |
| `skills.user-shadow`                   | warning                | a user-root copy competes with the project's: the CLI runs the user copy (`kind: overrides`) or loads both (`kind: competes`); `overrides` only with `[skills] user_roots` off, `competes` either way |
| `skills.user-root-unavailable`         | warning                | `[skills] user_roots`: a declared user root is skipped, disabled by a set variable (`env:<VAR>`), unreadable, or there is no home folder                                                              |
| `skills.user-root-version-skew`        | warning                | the BMAD method module in a user root and the project's report different versions                                                                                                                     |
| `skills.user-root-unsupported`         | warning                | `[skills] user_roots`: opencode-http 1.x cannot load the skills that resolve from a user root; its sessions refuse to start                                                                           |
| `skills.user-root-sandboxed`           | warning                | `[skills] user_roots`: a stage with `permission_mode = "sandboxed"` loads skills from a user root the sandbox may not let it read                                                                     |
| `tickets.era`                          | ok                     | tickets mode: names the ticket-tree script, the method module version and the active initiative                                                                                                       |
| `tickets.script-missing`               | problem                | tickets mode: `_bmad/method/scripts/tickets.py` is not installed                                                                                                                                      |
| `tickets.config-utils-missing`         | problem                | tickets mode: `_bmad/scripts/config_utils.py`, which `tickets.py` reads the config through, is missing                                                                                                |
| `tickets.uv-missing`                   | problem                | tickets mode: `uv` is not on PATH (`bmad-build-auto` runs `tickets.py` with `uv run`)                                                                                                                 |
| `tickets.initiative-unset`             | problem                | tickets mode: no `[core] active_initiative` is set                                                                                                                                                    |
| `tickets.initiative-missing`           | problem                | tickets mode: the active initiative's folder does not exist                                                                                                                                           |
| `tickets.initiative-parent`            | ok / problem           | tickets mode: the active initiative is a parent initiative; a problem unless worktree isolation runs without the auto retrospective                                                                   |
| `tickets.store-not-repo`               | problem                | tickets mode: the ticket store is a tracker, or its config cannot be read; bmad-loop drives repo stores only                                                                                          |
| `tickets.store-topology`               | ok / problem           | tickets mode: the classified ticket-store layout; a problem for a store git cannot classify, or one tracked outside `repo_root` (worktree: the project)                                               |
| `tickets.tree-untracked`               | problem                | tickets mode: the initiative folder is only partly tracked, or neither tracked nor gitignored inside the code checkout                                                                                |
| `tickets.own-repo-isolation`           | problem                | tickets mode, worktree isolation: the mount redirect (shared store, or a parent's child) needs `_bmad/custom/config.user.toml` untracked and ignored                                                  |
| `tickets.workspace-unsupported`        | problem                | tickets mode: the project is not a git repository (a BMAD workspace); not supported yet                                                                                                               |
| `tickets.store-sandbox`                | warning                | tickets mode: sessions write a shared store outside their cwd while a role's `extra_args` replace the profile's bypass flags or a role runs sandboxed                                                 |
| `tickets.branch-per-run`               | warning                | tickets mode: `[scm] branch_per = "run"` builds every ticket on one branch, which build-auto's branch-fit check may HALT                                                                              |
| `tickets.capability`                   | ok / problem           | `--probes` in tickets mode: `tickets.py --help` offers every command and `mark` status bmad-loop needs                                                                                                |
| `tickets.capability-not-run`           | ok                     | tickets mode without `--probes`: the capability probe did not run                                                                                                                                     |

The set is closed (`checks.VALIDATE_CHECKS`); plugins cannot add check ids.
