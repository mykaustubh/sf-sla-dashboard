#!/bin/bash
# Double-click to start the SF Case SLA Dashboard: http://127.0.0.1:8767/sf-sla
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 not found. Install it with:  xcode-select --install"; read -n 1; exit 1
fi
python3 server.py
