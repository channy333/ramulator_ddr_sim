#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
root=${RAMULATOR_ROOT:-$(dirname -- "$PWD")}
flags=(-O2 -std=c11 -Wall -Wextra -Wpedantic -static -march=x86-64 -mtune=generic
       -fno-tree-vectorize -ffp-contract=off)
mkdir -p bin
"${CC:-gcc}" "${flags[@]}" gpt2_cpu.c -lm -o bin/gpt2_kv
if [[ ${1:-} == --native-only ]]; then exit 0; fi
gem5=${GEM5_ROOT:-"$root/tools/gem5"}
m5lib="$gem5/util/m5/build/x86/out/libm5.a"
if [[ ! -f $m5lib ]]; then
    printf 'Missing %s\nBuild it with: (cd "%s/util/m5" && scons build/x86/out/libm5.a)\n' "$m5lib" "$gem5" >&2
    exit 1
fi
"${CC:-gcc}" "${flags[@]}" -DGPT2_USE_M5 -I"$gem5/include" \
    gpt2_cpu.c "$m5lib" -lm -o bin/gpt2_kv_m5
