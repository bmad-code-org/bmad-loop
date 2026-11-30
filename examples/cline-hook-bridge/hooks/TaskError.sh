#!/usr/bin/env bash
# Relay Cline's agent_error to bmad-loop as StopFailure.
set -euo pipefail
payload=$(cat)
printf '%s' "$payload" \
  | jq '. + {sessionId: (.sessionId // .taskId // ""), cwd: (.cwd // .workspaceRoots[0] // "")}' \
  | bmad-loop relay StopFailure
