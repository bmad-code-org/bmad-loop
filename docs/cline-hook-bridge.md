# Cline CLI

Cline is a built-in adapter profile. `bmad-loop init --cli cline` writes a JSON registration shim and four executable hook scripts in `.cline/hooks/`, then Cline relays `TaskStart`, `TaskComplete`, `SessionShutdown`, and `TaskError` into bmad-loop.

Cline discovers hooks as files, not as a JSON settings file. The shim exists so `validate` can check registration; the scripts are the live hook path. `init` writes them with the relay command for this installation.

## Setup

Run `cline auth` once in the project, then `bmad-loop init --project . --cli cline` and `bmad-loop validate --project .`. The profile reads skills from `.agents/skills` and seeds the four hook scripts into worktrees.

Unattended stages use `--auto-approve true` rather than `--yolo`, because yolo mode disables Cline's hook forwarding. Token usage is not parsed; the profile sets `usage_parser = "none"`.
