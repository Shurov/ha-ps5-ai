#!/usr/bin/env bash
# Run a CI command normally, with a bounded failure excerpt in the job summary.
set -uo pipefail
label=$1
shift
log_dir="${RUNNER_TEMP:?RUNNER_TEMP must be set}/ci-logs"
mkdir -p "$log_dir"
log_name=$(printf '%s' "$label" | tr '[:upper:] ' '[:lower:]-' | tr -cd '[:alnum:]-_')
log="$log_dir/$log_name.log"
"$@" 2>&1 | tee "$log"
status=${PIPESTATUS[0]}
if (( status != 0 )); then
  {
    printf '### %s failed (exit %s)\n\n' "$label" "$status"
    printf 'Python: `%s`  \n' "$(python --version 2>&1 || echo unavailable)"
    printf 'Home Assistant: `%s`\n\n' "$(python -c 'from importlib.metadata import version; print(version("homeassistant"))' 2>/dev/null || echo unavailable)"
    printf '[Full logs and artifacts](%s/%s/actions/runs/%s)\n\n' "$GITHUB_SERVER_URL" "$GITHUB_REPOSITORY" "$GITHUB_RUN_ID"
    printf 'Failed tests (up to 20):\n\n```text\n'
    grep -E '^(FAILED|ERROR) ' "$log" | head -n 20 | cut -c 1-300 || true
    printf '\n```\n\nLast 40 lines of output (each limited to 300 characters):\n\n```text\n'
    tail -n 40 "$log" | cut -c 1-300
    printf '\n```\n'
  } >> "$GITHUB_STEP_SUMMARY"
fi
exit "$status"
