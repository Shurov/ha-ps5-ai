#!/usr/bin/env bash
# Run a CI command normally, with a bounded failure excerpt in the job summary.
set -uo pipefail
label=$1
shift
log=$(mktemp)
trap 'rm -f "$log"' EXIT
"$@" 2>&1 | tee "$log"
status=${PIPESTATUS[0]}
if (( status != 0 )); then
  {
    printf '### %s failed (exit %s)\n\n' "$label" "$status"
    printf 'Python: `%s`  \n' "$(python --version 2>&1 || echo unavailable)"
    printf 'Home Assistant: `%s`\n\n' "$(python -c 'from importlib.metadata import version; print(version("homeassistant"))' 2>/dev/null || echo unavailable)"
    printf 'Last 40 lines of output; see the job log for full details:\n\n```text\n'
    tail -n 40 "$log"
    printf '\n```\n'
  } >> "$GITHUB_STEP_SUMMARY"
fi
exit "$status"
