# The Test Architect (TEA) plugin

The bundled **`tea`** plugin wires the BMAD **Test Architect Enterprise (TEA)**
module into every
bmad-loop run and sweep as **advisory-by-default quality steps**. It injects
six TEA sessions across the pipeline (test-design, ATDD, automate after dev;
trace, NFR, test-review just before commit), and an operator can flip any of the
three gate steps to **blocking** so a failing quality gate escalates the unit for
human review instead of committing.

Like the [game-engine layer](game-engine-plugin-guide.md), TEA is **just a
plugin** on the general [plugin system](plugin-authoring-guide.md) — same
`plugin.toml` manifest, same [lifecycle hooks](plugin-authoring-guide.md#stage-reference),
same trust model. It ships bundled (`src/bmad_loop/data/plugins/tea/`) but is
**inert until enabled**: a project that doesn't list `tea` in `[plugins] enabled`
behaves exactly as before (the zero-plugin "byte-identical" guarantee holds).
**Read the [plugin authoring guide](plugin-authoring-guide.md) first** for the
manifest, settings, hook, and trust fundamentals — this guide covers only the
TEA-specific slice.

## Prerequisite: install TEA in your project

The plugin **orchestrates** TEA; it does not bundle it. Install TEA once per
project, as [TEA's README](https://github.com/bmad-code-org/bmad-method-test-architecture-enterprise#install)
describes. TEA 4.x needs BMAD v7 core (the `bmad` and `bmod-core-tools` skills):

```bash
npx skills add bmad-code-org/BMAD-METHOD --skill bmad bmod-core-tools
npx skills add bmad-code-org/bmad-method-test-architecture-enterprise
```

Then type `bmad setup tea` in your coding assistant. Setup writes TEA's settings
to the `[modules.tea]` table in `_bmad/config.toml`.

- Keep the **`bmod-tea`** skill beside the `bmad-tea-*` workflow skills. It holds
  TEA's knowledge base and contracts, and every workflow skill reads it from
  `{skill-root}/../bmod-tea/knowledge`.
- **Classic installs** still work: a project with `_bmad/tea/config.yaml` and the
  `bmad-testarch-*` skills, or one with `[modules.tea]` that still runs the
  `bmad-testarch-*` skills. The prompts name both skill families, and blocking
  gates read the flat reports the classic skills write.

The plugin's **readiness gate** checks the setup at startup and **fails the run
fast** with a remediation message if TEA is missing (see
[Readiness gate](#readiness-gate) below), so an operator who enables `tea` without
installing TEA learns immediately instead of watching six sessions flail.

## Enabling the plugin

In `.bmad-loop/policy.toml`:

```toml
[plugins]
enabled = ["tea"]            # the [python] readiness gate loads only when enabled

[plugins.tea]
# every step ships on + advisory; flip only what you need:
nfr_blocking = true          # escalate (don't commit) when the NFR gate fails
atdd_enabled = false         # skip the ATDD generation step entirely
```

All settings are also editable from the TUI settings screen (`g`) once the plugin
is toggled on — see the [TUI guide](tui-guide.md).

## The six steps and where they run

TEA work injects at **two** lifecycle stages that have a live worktree
(`post_dev_phase` and `pre_commit_gate`; see the
[stage reference](plugin-authoring-guide.md#stage-reference)).
Each step runs as an extra agent session through the `dev` or `review` adapter,
with `workflow-start` / `workflow-end` journal entries.

| Step       | TEA workflow                   | Classic skill               | Stage             | Adapter | What it does                                                           |
| ---------- | ------------------------------ | --------------------------- | ----------------- | ------- | ---------------------------------------------------------------------- |
| `td`       | `bmad-tea-test-design`         | `bmad-testarch-test-design` | `post_dev_phase`  | dev     | Risk assessment + risk-based coverage strategy for the change.         |
| `atdd`     | `bmad-tea-automate` (red mode) | `bmad-testarch-atdd`        | `post_dev_phase`  | dev     | Failing acceptance tests + an implementation checklist.                |
| `automate` | `bmad-tea-automate`            | `bmad-testarch-automate`    | `post_dev_phase`  | dev     | Prioritized API/E2E tests, fixtures, and a Definition-of-Done summary. |
| `trace`    | `bmad-tea-trace`               | `bmad-testarch-trace`       | `pre_commit_gate` | review  | Map requirements → tests and record the quality-gate decision.         |
| `nfr`      | `bmad-tea-nfr`                 | `bmad-testarch-nfr`         | `pre_commit_gate` | review  | Assess non-functional requirements and record the gate decision.       |
| `review`   | `bmad-tea-test-review`         | `bmad-testarch-test-review` | `pre_commit_gate` | review  | Quality-check the written tests against TEA's knowledge base.          |

Each prompt names the TEA skill and its classic name ("or legacy … if
installed"), so the session runs whichever the project has.

The three `post_dev_phase` steps run **after** the dev phase, in the order above;
the three `pre_commit_gate` steps run **just before the commit**. That stage fires
on **every** path into a commit — the review-converged path, the skip path
(`review.trigger = "recommended"` with no follow-up recommended, where
`post_review_result` never fires because the review loop never runs), and the
review-budget rescue — so the gates always evaluate the exact tree about to
commit, and the `*_blocking` flags enforce even on stories that skip the review
loop.

All six prompts name the unit with the same `{unit_ref}` token — a story's spec
path, a ticket's ref, or a sweep bundle's key — so every TEA workflow of one unit
writes its reports under one TEA run key.

### Runs and sweeps, no extra wiring

Sweep bundles run through the **same inherited** dev/review pipeline as a normal
story, so all six TEA steps fire for **sweep bundles too** with no sweep-specific
code. A bundle is not a story TEA can identify, so TEA files its reports under the
`system` run key, and a blocking gate on a bundle is enforced through a `system`
report written during the bundle's gate stage (see below).

## The enable / blocking settings

The per-step settings use the generic **workflow-overlay convention** (see
[Making a workflow configurable](plugin-authoring-guide.md#making-a-workflow-configurable)).
Two key families, both keyed on the step name:

- **`<step>_enabled`** (bool) — every step ships `true`. Set one `false` to drop
  just that step; no session runs. If you disable every step at a stage, the
  stage drops out entirely (zero injection overhead).
- **`<step>_blocking`** (bool) — exposed only for the three **gate** steps
  (`trace`, `nfr`, `review`), shipping `false` (advisory). Flip one `true` to make
  a failing gate escalate at commit (see below). The generation steps
  (`td`/`atdd`/`automate`) are advisory by design and expose no blocking flag.

`<gate>_enabled = false` wins over `<gate>_blocking = true`: a disabled gate runs
no session, so the plugin reads no report for it and never blocks on it.

| Setting                                               | Default | Effect                                                                                          |
| ----------------------------------------------------- | ------- | ----------------------------------------------------------------------------------------------- |
| `require_tea`                                         | `true`  | Fail fast at startup if TEA isn't installed. `false` = run the steps advisory-only without TEA. |
| `td_enabled` / `atdd_enabled` / `automate_enabled`    | `true`  | Enable each `post_dev_phase` generation step.                                                   |
| `trace_enabled` / `nfr_enabled` / `review_enabled`    | `true`  | Enable each `pre_commit_gate` gate step.                                                        |
| `trace_blocking` / `nfr_blocking` / `review_blocking` | `false` | When `true` (and the gate is enabled), a FAIL/CONCERNS verdict escalates the unit at commit.    |

## Escalate-on-gate: how blocking works

A workflow's manifest `blocking` flag only checks session **completion**, not test
pass/fail — so true quality gating lives in the plugin's in-process
`on_pre_commit` hook, the first vetoable stage **after** the `pre_commit_gate`
sessions have written their artifacts. Both fire unconditionally before every
commit, so enforcement holds even when `review.trigger = "recommended"` skips
the orchestrator review loop entirely.

When you mark a gate blocking (e.g. `nfr_blocking = true`), at commit time the
plugin:

1. **Locates TEA's `test_artifacts` directory.** With a `[modules.tea]` table, it
   reads `test_artifacts` from BMAD's central config (`_bmad/config.toml`, then
   the team and user overrides in `_bmad/custom/`, the layers v7 reads; a v6
   install also reads `_bmad/config.user.toml`); an unset key means TEA's
   default, `{project-root}/_bmad-output/test-artifacts`. Without one, it reads
   `test_artifacts` from the classic `_bmad/tea/config.yaml`, with the same
   default. The config format picks only the directory, never which reports
   count.
2. **Picks the report written during this gate visit.** The engine records when
   the unit's `pre_commit_gate` stage began. A report counts only when its
   modification time is on or after that moment, less two seconds of slack for
   filesystems with coarse timestamps. An older report — from an earlier attempt
   of the same unit, or one committed to the repository — is stale and ignored.
   The candidates are tried in this order, and the first fresh report that yields
   a verdict wins:
   1. the unit's **scoped** reports, named for its TEA run key;
   2. the **`system`** scoped reports (a sweep bundle's own key, and a story's
      fallback when TEA could not resolve the story);
   3. the **flat** reports the classic skills write in the `test_artifacts`
      directory itself.
3. **Parses the verdict** — from the trace gate's JSON (`gate_status`), or the
   `Gate Decision` / `Gate Status` / `Overall Status` / `Recommendation` line of
   the markdown reports.
4. **On a FAIL or CONCERNS verdict, vetoes the commit with `pause`** — the unit
   **escalates for human review** instead of landing. (`pre_commit` honors only a
   `pause` veto, which is the right "blocking gate failed" semantic.) `PASS` and
   `WAIVED` never block.

**Enforcement is fail-open by design.** A gate with no blocking flag, no fresh
report, or a report that can't be parsed into a known verdict **never** blocks
the commit — an unknown or missing result must never wrongly stop a commit. Only
a confidently-read FAIL/CONCERNS from a fresh report, on a gate that is both
enabled and marked blocking, escalates. Every outcome is recorded (see
[What gets recorded](#what-gets-recorded)), so a gate that failed open is
visible in the run journal.

The one exception is a **config fault**: when the TEA configuration cannot be
read while a gate is blocking (an unreadable config layer, a `[modules.tea]`
that is not a table, a `test_artifacts` that is not a non-blank string), the
reports cannot be located at all. The unit then pauses with
`TEA config unreadable: <error>`; fix the configuration and resume the run. The
plugin stays enabled for the rest of the run.

### Report names and run keys

Reports live under the gate's folder in `test_artifacts`, named with the unit's
TEA run key:

| Gate     | Scoped reports, in probe order                                                                               | Flat reports                                                             |
| -------- | ------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------ |
| `trace`  | `trace/gate-decision-<key>.json`, `trace/e2e-trace-summary-<key>.json`, `trace/traceability-matrix-<key>.md` | `gate-decision.json`, `e2e-trace-summary.json`, `traceability-matrix.md` |
| `nfr`    | `nfr/nfr-assessment-<key>.md`                                                                                | `nfr-assessment.md`                                                      |
| `review` | `test-review/test-review-<key>.md`                                                                           | `test-review.md`                                                         |

The run key follows TEA's story-identity contract:

| Unit                                    | Run key                                                                                                                              |
| --------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Story with a spec file                  | `story-<spec file name without .md>`                                                                                                 |
| Story without a spec                    | `story-<story key, dots replaced by dashes>`                                                                                         |
| Ticket in an epic folder (`epic-*`)     | `story-<initiative minus initiative->--e<epic id>-s<id>` (the epic folder name in place of `e<epic id>` when the epic is unnumbered) |
| Ticket directly in an initiative folder | `story-<folder minus initiative->--s<id>`                                                                                            |
| Backlog ticket                          | `story-backlog--<ticket file name without .md>`                                                                                      |
| Sweep bundle                            | `system`                                                                                                                             |

A unit with no run key (a ticket with no id, or in any other folder) can still be enforced
through a fresh `system` or flat report.

A NOT_EVALUATED verdict (the run was not gate-eligible) ends the search for that
gate and never blocks.

### What gets recorded

Each blocking gate's evaluation ends in one **outcome**:

| Outcome         | Meaning                                                                                                      | Blocks?             |
| --------------- | ------------------------------------------------------------------------------------------------------------ | ------------------- |
| `read`          | A fresh report gave PASS, CONCERNS, FAIL or WAIVED.                                                          | On FAIL or CONCERNS |
| `unstamped`     | The unit has no recorded gate start (resumed at commit from a state file without one), so any report counts. | On FAIL or CONCERNS |
| `not_evaluated` | A fresh report says NOT_EVALUATED.                                                                           | Never               |
| `unparseable`   | Fresh reports exist, but none yields a verdict.                                                              | Never               |
| `stale`         | Reports exist, but none was written during this gate visit.                                                  | Never               |
| `no_scope`      | The unit has no run key, and no fresh `system` or flat report exists.                                        | Never               |
| `missing`       | No candidate report exists.                                                                                  | Never               |

The plugin records the outcomes in two places:

- **The run journal.** Each blocking gate adds one `plugin-note` entry (see
  [Notes](plugin-authoring-guide.md#the-hookcontext)) with code
  `tea.<gate>.<outcome>` (for example `tea.trace.stale`) and detail
  `verdict=<verdict> report=<path>` (`-` when there is none). A config fault adds
  `tea.config.unreadable` with the error, alongside its pause.
- **The shared context.** `ctx.shared["tea_gates"][<story key>][<gate>]` holds
  `{"verdict", "outcome", "report"}` for each blocking gate of that unit, where
  `report` is the path of the report read, relative to the project (absolute when
  `test_artifacts` lies outside it), or `null`. Units never merge: each unit's
  entry is replaced on its own gate visit. The engine persists `ctx.shared` in the
  run state, so it survives pause and resume.

## Worktree seeding

TEA's runtime (`_bmad/`) and its compiled per-CLI skills are commonly gitignored
or not guaranteed in a fresh checkout, so the plugin declares `seed_globs` to
**prime them into an isolated per-worktree checkout**:

```toml
seed_globs = [
    "_bmad/**",               # TEA runtime: config, scripts, and knowledge base
    ".claude/skills/bmad-t*", # compiled TEA skills for claude-code
    ".agents/skills/bmad-t*", # codex / cursor compiled skill home
    ".gemini/skills/bmad-t*", # gemini compiled skill home
    ".agent/skills/bmad-t*",  # generic agent compiled skill home
    # TEA's knowledge + contracts skill: TeA workflow skills read
    # `{skill-root}/../bmod-tea/knowledge`, so it must sit beside them.
    ".claude/skills/bmod-tea",
    ".agents/skills/bmod-tea",
    ".gemini/skills/bmod-tea",
    ".agent/skills/bmod-tea",
]
```

The `bmad-t*` globs cover both the `bmad-tea-*` skills and the classic
`bmad-testarch-*` ones.

Under the default in-place mode (`[scm] isolation = "none"`) seeding is a no-op —
the sessions run in the project tree TEA is already installed in. It matters once
you switch to `[scm] isolation = "worktree"`, where each unit gets its own
checkout that wouldn't otherwise carry TEA's runtime. Blocking gates then read the
reports in the unit's worktree, where its gate sessions wrote them.

## Reference: the bundled plugin

The canonical source lives at `src/bmad_loop/data/plugins/tea/`:

- `plugin.toml` — the `[python]` module, the `require_tea` + per-step
  enable/blocking `[[settings]]`, the six `[workflows.*]` (CLI-agnostic prompts),
  and `seed_globs`.
- `tea_plugin.py` — the in-process brain: the readiness gate (`validate_project`)
  and the blocking-gate enforcement (`on_pre_commit`), including the run-key
  mapping, the freshness rule, and the fail-open parsing of each gate's verdict
  format.

### Readiness gate

With `require_tea` on (the default), Loop checks the selected project's TEA setup
before the run starts. TEA counts as installed when either:

- BMAD's central config has a `[modules.tea]` table (in `_bmad/config.toml` or an
  override in `_bmad/custom/`), and its `test_artifacts`, when set, is a non-blank
  string that resolves to a path; or
- the classic `_bmad/tea/config.yaml` exists.

Otherwise the run fails at startup with:

```text
plugin 'tea': the Test Architect Enterprise (TEA) module is not installed in this
project (missing [modules.tea] in <project>/_bmad/config.toml and legacy
<project>/_bmad/tea/config.yaml). Install the TEA skills and run `bmad setup tea`,
or set require_tea = false under [plugins.tea] in .bmad-loop/policy.toml.
```

A `[modules.tea]` that is present but unreadable or malformed fails the run with
`plugin 'tea': <the config error>` instead. `bmad-loop validate` reports the same
rejection as a `plugins.validate` problem, so you can catch it before a run. Set
`require_tea = false` to skip the startup check; the steps then run advisory-only,
and a blocking gate that finds no report fails open as described above.
