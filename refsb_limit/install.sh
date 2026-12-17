#!/usr/bin/env bash
set -euo pipefail

bundle=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=${1:-/workspace}
patch_file="$bundle/refsb_limit.patch"

if git -C "$root" apply --reverse --check "$patch_file" 2>/dev/null; then
    printf 'REFsb scheduling experiment is already installed in %s\n' "$root"
else
    git -C "$root" apply --check "$patch_file"
    git -C "$root" apply "$patch_file"
    printf 'REFsb scheduling experiment installed in %s\n' "$root"
fi
