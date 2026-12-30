#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! -d $1 || -z $2 ]]; then
    echo "Usage: bash $0 RUNTIME OUT_DIR" >&2
    exit 1
fi
script_dir=$(cd "$(dirname "$0")" && pwd -P)
mkdir -p "$2"
out=$(cd "$2" && pwd -P)
version=${Q2PROX_PACKAGE_VERSION:-1.6.2.3.1-1}
if [[ ! $version =~ ^[0-9]+(\.[0-9]+)*-[0-9]+$ ]]; then
    echo "Invalid package version: $version" >&2
    exit 1
fi
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
bash "$script_dir/install.sh" "$1" "$stage"
install -d "$stage/DEBIAN"
cat > "$stage/DEBIAN/control" <<CONTROL
Package: q2prox
Version: $version
Architecture: amd64
Maintainer: Q2PRO-X Linux contributors
Depends: python3, libcurl4, libpng16-16, libsdl2-2.0-0, libopenal1, libgl1, libegl1, libgl1-mesa-dri
Section: games
Priority: optional
Description: Q2PRO-X Quake II client and dedicated server
 Q2PRO-X requires separately supplied game data.
CONTROL
podman run --rm --network=none -v "$stage:/stage:ro" -v "$out:/out:rw" \
    docker.io/library/debian:12 dpkg-deb --root-owner-group --build /stage "/out/q2prox_${version}_amd64.deb"
