# Cline hook bridge

A verified recipe for driving bmad-loop with the Cline CLI before a first-class Cline hook dialect exists.

Cline discovers hooks as executable files in `.cline/hooks/`. bmad-loop checks relay registration in a JSON hook config. The recipe in [examples/cline-hook-bridge](../examples/cline-hook-bridge/README.md) supplies both halves: an experimental profile and four executable hook scripts.

## When to use it

Use it when Cline is the chosen adapter for a stage and the project has a multiplexer backend available. The Herdr backend works without tmux. OpenCode over HTTP/SSE needs no multiplexer and stays the default adapter for other stages.

## Setup

Install the profile into `.bmad-loop/profiles/`, copy the scripts into `.cline/hooks/`, make them executable, then run `bmad-loop init --project . --cli cline` and `bmad-loop validate --project .`.

The profile uses the `claude-settings-json` registration shape. The JSON file is not read by Cline; the executable scripts are the live path.

## Limits

Token usage is not parsed because the Cline hook payload carries no transcript path. Cline hooks are disabled in yolo mode, so the profile uses `--auto-approve false` instead of `--yolo`. Only `TaskStart`, `TaskComplete`, `SessionShutdown`, and `TaskError` are mapped.
