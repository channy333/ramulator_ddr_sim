#!/usr/bin/env bash
# Thin wrapper: all Python options, paths and quoting are preserved.
set -euo pipefail
probe_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec "${PYTHON:-python3}" "$probe_dir/analyze.py" "$@"
