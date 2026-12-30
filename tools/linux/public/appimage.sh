#!/usr/bin/env bash
# Build from stage.py output with curl, tar, desktop-file-utils and squashfs-tools.
set -euo pipefail
umask 022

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
mkdir -p "$2"
out=$(cd "$2" && pwd -P)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
bash "$(dirname "$0")/install.sh" "$1" "$work/AppDir"
cd "$work"
id=io.github.q2trek.Q2PROX
desktop-file-validate "AppDir/usr/share/applications/$id.desktop"
ln -sfn ../../opt/q2prox/q2prox AppDir/usr/bin/q2prox
ln -s opt/q2prox/q2prox AppDir/AppRun
ln -s "usr/share/applications/$id.desktop" "AppDir/$id.desktop"
ln -s "usr/share/icons/hicolor/32x32/apps/$id.png" "AppDir/$id.png"
ln -s "$id.png" AppDir/.DirIcon

fetch() {
    curl -fsSL --retry 3 --proto '=https' "$2" -o "$1"
    echo "$3  $1" | sha256sum -c -
}

# Official x86-64 type 2 runtime, release 20251108 (dd6cebe).
fetch runtime https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64 \
    2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d
docs=AppDir/usr/share/doc/appimage-runtime
mkdir -p "$docs"
(
    cd "$docs"
    # Include the static runtime sources, build scripts and libfuse patch.
    fetch type2-runtime-20251108.tar.gz https://codeload.github.com/AppImage/type2-runtime/tar.gz/refs/tags/20251108 \
        4c4f6df4647c9f01f871d7edd3716d8aeeffda9d22ffbebe3fccd95a6ab52c95
    fetch fuse-3.15.0.tar.xz https://github.com/libfuse/libfuse/releases/download/fuse-3.15.0/fuse-3.15.0.tar.xz \
        70589cfd5e1cff7ccd6ac91c86c01be340b227285c5e200baa284e401eea2ca0
    fetch squashfuse-0.5.2.tar.gz https://codeload.github.com/vasi/squashfuse/tar.gz/refs/tags/0.5.2 \
        db0238c5981dabbd80ee09ae15387f390091668ca060a7bc38047912491443d3
    tar xOf type2-runtime-20251108.tar.gz type2-runtime-20251108/LICENSE > LICENSE
    tar xOf fuse-3.15.0.tar.xz fuse-3.15.0/LGPL2.txt > LGPL2.txt
    tar xOf squashfuse-0.5.2.tar.gz squashfuse-0.5.2/LICENSE > squashfuse.LICENSE
    fetch mimalloc.LICENSE https://raw.githubusercontent.com/microsoft/mimalloc/v2.1.7/LICENSE \
        19c99805e7a44a34b297a75d1edea9985e300066dfc024d5c99d4236d4573b5d
    fetch zstd.LICENSE https://raw.githubusercontent.com/facebook/zstd/v1.5.6/LICENSE \
        7055266497633c9025b777c78eb7235af13922117480ed5c674677adc381c9d8
    fetch zlib.LICENSE https://raw.githubusercontent.com/madler/zlib/v1.3.1/LICENSE \
        845efc77857d485d91fb3e0b884aaa929368c717ae8186b66fe1ed2495753243
)
fetch musl.tar.gz https://musl.libc.org/releases/musl-1.2.5.tar.gz \
    a9a118bbe84d8764da0ea0d28b3ab3fae8477fc7e4085d90102b8596fc7c75e4
tar xOf musl.tar.gz musl-1.2.5/COPYRIGHT > "$docs/musl.COPYRIGHT"

epoch=${SOURCE_DATE_EPOCH:-0}
unset SOURCE_DATE_EPOCH
mksquashfs AppDir payload -noappend -no-xattrs -all-root -comp zstd \
    -no-progress -mkfs-time "$epoch" -all-time "$epoch"
cat runtime payload > image
chmod 755 image
mv image "$out/q2prox-1.6.2-hf3-linux.${linux_revision}-x86_64.AppImage"
