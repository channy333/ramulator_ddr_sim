#!/usr/bin/env bash
set -euo pipefail
kit_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python_bin=${PYTHON_BIN:-python3}
cmake_bin=${CMAKE_BIN:-cmake}
jobs=${JOBS:-2}
"$python_bin" "$kit_dir/verify_sources.py"
"$cmake_bin" -S "$kit_dir" -B "$kit_dir/build" -DCMAKE_BUILD_TYPE=Release
"$cmake_bin" --build "$kit_dir/build" --parallel "$jobs"
"$python_bin" "$kit_dir/verify.py"
printf '\nReady: %s\n' "$kit_dir/build/bin/ddr5_replay"
