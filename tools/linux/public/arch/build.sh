#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! -d $1 || -z $2 ]]; then
    echo "Usage: bash $0 RUNTIME OUT_DIR" >&2
    exit 1
fi
runtime=$(cd "$1" && pwd -P)
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
out_dir=$(realpath -m -- "$2")
if [[ $out_dir == "$runtime" || $out_dir == "$runtime/"* ]]; then
    echo "OUT_DIR must be outside RUNTIME" >&2
    exit 1
fi
mkdir -p "$out_dir"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cp "$script_dir/PKGBUILD" "$work/PKGBUILD"
cp "$script_dir/../install.sh" "$work/install.sh"
mkdir "$work/runtime"
cp -a "$runtime/." "$work/runtime/"
tar -C "$work" -czf "$work/runtime.tar.gz" runtime
rm -rf -- "$work/runtime"
(cd "$work" && PKGDEST="$out_dir" makepkg --nodeps --noconfirm)
