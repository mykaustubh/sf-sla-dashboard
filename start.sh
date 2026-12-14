#!/bin/sh
# Start the SF Case SLA Dashboard: http://127.0.0.1:8767/sf-sla
cd "$(dirname "$0")"
exec python3 server.py "$@"
