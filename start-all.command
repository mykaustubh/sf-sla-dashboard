#!/bin/bash
# Double-click to start all three dashboards, each in its own Terminal window:
#   L3 local  http://127.0.0.1:8765/local/
#   L3 token  http://127.0.0.1:8766/token/
#   SF SLA    http://127.0.0.1:8767/sf-sla
HERE="$(cd "$(dirname "$0")" && pwd)"
L3="$HERE/../l3-sla-dashboard"
for f in "$L3/local/start.command" "$L3/token/start.command" "$HERE/start.command"; do
  if [ -f "$f" ]; then open -a Terminal "$f"; else echo "Not found: $f"; fi
done
