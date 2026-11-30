#!/usr/bin/env bash
# Relay Cline's agent_start to bmad-loop as SessionStart.
# Cline sends taskId, not session_id; jq maps it for session attribution.
set -euo pipefail
payload=$(cat)
printf '%s' "$payload" \
  | jq '. + {sessionId: (.sessionId // .taskId // ""), cwd: (.cwd // .workspaceRoots[0] // "")}' \
  | bmad-loop relay SessionStart
