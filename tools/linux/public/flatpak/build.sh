#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! -d $1 || -z $2 ]]; then
    echo "Usage: bash $0 RUNTIME OUT_DIR" >&2
    exit 1
fi
version=${Q2PROX_PACKAGE_VERSION:-1.6.2.3.1-1}
if [[ ! $version =~ ^1\.6\.2\.3\.([1-9][0-9]*)-[1-9][0-9]*$ ]]; then
    echo "Invalid package version: $version" >&2
    exit 1
fi
linux_revision=${BASH_REMATCH[1]}

app=io.github.q2trek.Q2PROX
branch=26.08
name=q2prox-1.6.2-hf3-linux.${linux_revision}-x86_64.flatpak
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
build=$stage/build

# The binaries are already built, so only the Platform is needed locally.
flatpak build-init --arch=x86_64 "$build" "$app" org.freedesktop.Platform org.freedesktop.Platform "$branch"
bash "$(dirname "$0")/../install.sh" "$1" "$stage/root"
mv "$stage/root/opt" "$stage/root/usr/bin" "$stage/root/usr/share" "$build/files/"
ln -sfn ../opt/q2prox/q2prox "$build/files/bin/q2prox"
test -x "$build/files/bin/q2prox"

flatpak build-finish --command=q2prox --sdk="org.freedesktop.Sdk/x86_64/$branch" \
    --share=network --share=ipc --socket=wayland --socket=fallback-x11 \
    --socket=pulseaudio --device=dri "$build"
flatpak build-export --arch=x86_64 "$stage/repo" "$build" stable
flatpak build-bundle --arch=x86_64 "$stage/repo" "$stage/$name" "$app" stable
mkdir -p "$2"
mv "$stage/$name" "$2/"
