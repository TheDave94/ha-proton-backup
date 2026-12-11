#!/usr/bin/env bash
# Supervisor entrypoint when the image is used without a CMD override.
set -euo pipefail
exec python3 /app/app/server.py
