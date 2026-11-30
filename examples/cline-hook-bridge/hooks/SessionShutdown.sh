#!/usr/bin/env bash
# Relay Cline's session_shutdown to bmad-loop as SessionEnd.
set -euo pipefail
payload=$(cat)
printf '%s' "$payload" \
  | jq '. + {sessionId: (.sessionId // .taskId // ""), cwd: (.cwd // .workspaceRoots[0] // "")}' \
  | bmad-loop relay SessionEnd
