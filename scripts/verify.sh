#!/usr/bin/env bash
# Use the same verification stages as PowerShell and gates G6/G7.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if [ -x "./.venv/bin/python" ]; then
  exec ./.venv/bin/python -m aitorio.gates "$@"
fi
exec uv run python -m aitorio.gates "$@"