#!/usr/bin/env bash
set -euo pipefail

bundle=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$bundle/.." && pwd)
workload=${1:?Usage: bash run_compare.sh tiny\|full OUTDIR [rr queue history hybrid]}
out=${2:?Specify an output directory}
shift 2
if [[ "$workload" != tiny && "$workload" != full ]]; then
    printf 'Choose tiny or full.\n' >&2
    exit 2
fi
if (( $# == 0 )); then
    set -- rr queue history hybrid
fi
for policy in "$@"; do
    case "$policy" in
        rr|queue|history|hybrid) ;;
        *) printf 'Unknown policy %s\n' "$policy" >&2; exit 2 ;;
    esac
done
if [[ "$workload" == full ]]; then
    tokens=(--lengths 16 --tokens "$root/results/gpt2_length_inputs/tokens_16.txt")
else
    tokens=()
fi
dry_args=()
if [[ ${REFSB_DRY_RUN:-0} == 1 ]]; then
    dry_args=(--dry-run)
else
    if [[ ! -x "$root/ddr5_energy/build/bin/ddr5_replay" ]]; then
        printf 'Build the existing DDR5 energy backend with bash %s/ddr5_energy/setup.sh\n' "$root" >&2
        exit 2
    fi
    mkdir -p -- "$out"
fi
for policy in "$@"; do
    bash "$root/gpt2_kv_traffic/run_kv_traffic.sh" \
        --workload "$workload" "${tokens[@]}" --decode-steps 1 --prefetch l1 \
        --refresh refsb --refsb-policy "$policy" --refsb-max-gap 5 --energy-trace \
        --outdir "$out/$policy" "${dry_args[@]}"
    if (( ${#dry_args[@]} == 0 )); then
        # The runner creates one tN directory for the one selected input length.
        result_dirs=("$out/$policy"/t[0-9]*)
        if (( ${#result_dirs[@]} != 1 )) || [[ ! -d "${result_dirs[0]}" ]]; then
            printf 'Expected one completed tN result directory for %s\n' "$policy" >&2
            exit 2
        fi
        python "$bundle/check_refresh.py" "${result_dirs[0]}"
        python "$root/ddr5_energy/analyze.py" "${result_dirs[0]}" --rho 0
    fi
done
