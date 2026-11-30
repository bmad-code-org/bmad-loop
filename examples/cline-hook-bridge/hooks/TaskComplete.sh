#!/usr/bin/env bash
# Relay Cline's agent_end to bmad-loop as Stop.
set -euo pipefail
payload=$(cat)
printf '%s' "$payload" \
  | jq '. + {sessionId: (.sessionId // .taskId // ""), cwd: (.cwd // .workspaceRoots[0] // "")}' \
  | bmad-loop relay Stop
