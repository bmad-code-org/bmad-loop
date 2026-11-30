# Cline hook bridge (experimental)

Cline can drive bmad-loop today, but it needs a small hook bridge because bmad-loop has no Cline hook dialect yet. Cline finds hooks as executable files in `.cline/hooks/`. bmad-loop validates relay registration in a JSON hook config. This example supplies both halves.

The profile declares `claude-settings-json` only as the registration shape bmad-loop checks. Cline does not read that JSON file. The executable files in `hooks/` are what Cline actually runs, and they pipe each payload into `bmad-loop relay` with the canonical event name.

## Requirements

- Cline CLI 3.0 or newer, authenticated with `cline auth` in the project.
- `jq` on PATH.
- `bmad-loop` on PATH, installed next to the project.
- A multiplexer backend available for the launches. The `herdr` backend works without tmux; `opencode-http` needs no multiplexer and can remain the default adapter.

## Install in a project

```bash
mkdir -p .bmad-loop/profiles .cline/hooks
cp cline.toml .bmad-loop/profiles/cline.toml
cp hooks/*.sh .cline/hooks/
chmod +x .cline/hooks/*.sh
bmad-loop init --project . --cli cline
bmad-loop validate --project .
```

`init` writes `.cline/hooks.json`. That file is only for bmad-loop's registration check; the `.cline/hooks/*.sh` scripts are the live path.

## Point a stage at Cline

`--cli` registers hooks. `[adapter] name` in `.bmad-loop/policy.toml` selects the CLI that runs each stage. Use `[adapter.dev]`, `[adapter.review]`, or `[adapter.triage]` to mix CLIs per stage. Any CLI named there must also be registered with `--cli`.

Cline disables hooks in yolo mode, so the profile uses `--auto-approve false` instead of `--yolo`.

## What was verified

On Cline 3.0.74 and bmad-loop 0.13.2, a live Cline turn fired `agent_start` and `agent_end`. The hooks wrote `SessionStart` and `Stop` event files with the same `sessionId` and the correct `cwd`. `bmad-loop validate` passed with `adapter dev=cline` and the Herdr backend, and `bmad-loop run --dry-run` accepted the ticket-tree plan.

## Limits

- This is a bridge, not a first-class Cline dialect. A future dialect could write Cline's file hooks directly and make the JSON shim unnecessary.
- Token usage is not parsed. The profile sets `usage_parser = "none"` because the hook payload carries no transcript path.
- Map events are `TaskStart`, `TaskComplete`, `SessionShutdown`, and `TaskError`. Other Cline hooks are ignored.
