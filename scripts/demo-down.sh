#!/usr/bin/env bash
# Stop the processes started by scripts/demo-up.sh (does not delete data).
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_FILE="$REPO_ROOT/.scratch/demo-local/state.json"
if [[ ! -f "$STATE_FILE" ]]; then
  echo "No demo state found at $STATE_FILE (nothing to stop)."
  exit 0
fi
for key in frontend_pid worker_pid backend_pid stub_pid; do
  pid="$(python3 - "$STATE_FILE" "$key" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    data = json.load(fh)
value = data.get(sys.argv[2])
print(value if value else "")
PY
)"
  if [[ -n "$pid" ]]; then
    if kill "$pid" 2>/dev/null; then
      echo "Stopped $key ($pid)"
    else
      echo "$key ($pid) was already stopped"
    fi
  fi
done
echo "Demo processes stopped. Containers keep running (docker compose stop/down as needed)."
