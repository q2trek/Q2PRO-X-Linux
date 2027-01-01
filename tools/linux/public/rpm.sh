#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! -d $1 || -z $2 ]]; then
    echo "Usage: bash $0 RUNTIME OUT_DIR" >&2
    exit 1
fi
version=${Q2PROX_PACKAGE_VERSION:-1.6.2.3.1-2}
if [[ ! $version =~ ^1\.6\.2\.3\.[1-9][0-9]*-([1-9][0-9]*)$ ]]; then
    echo "Invalid package version: $version" >&2
    exit 1
fi
release=${BASH_REMATCH[1]}
runtime=$(cd "$1" && pwd -P)
mkdir -p "$2"
out=$(cd "$2" && pwd -P)
script_dir=$(cd "$(dirname "$0")" && pwd -P)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS,stage}
bash "$script_dir/install.sh" "$runtime" "$tmp/stage"
tar -C "$tmp/stage" -czf "$tmp/SOURCES/payload.tar.gz" .
cat > "$tmp/SPECS/q2prox.spec" <<'SPEC'
Name: q2prox
Version: %{package_version}
Release: %{package_release}
Summary: Q2PRO-X Linux client and dedicated server
License: GPL-2.0-or-later
URL: https://github.com/q2trek/Q2PRO-X-Linux
Source0: payload.tar.gz
BuildArch: x86_64
# Bundled libraries are private and resolved through the binaries' RUNPATH.
AutoReqProv: no
Requires: python3, glibc, libgcc, libstdc++, zlib, libpng, libcurl, sdl2-compat, openal-soft, mesa-libGL, mesa-libEGL, mesa-dri-drivers
%global debug_package %{nil}
%global __os_install_post %{nil}

%description
Q2PRO-X client and dedicated server for Linux. Game data must be supplied separately.

%install
mkdir -p %{buildroot}
tar -xzf %{SOURCE0} -C %{buildroot}

%files
/opt/q2prox
/usr/bin/q2prox
/usr/share/applications/io.github.q2trek.Q2PROX.desktop
/usr/share/icons/hicolor/32x32/apps/io.github.q2trek.Q2PROX.png
SPEC
rpmbuild -bb --define "_topdir $tmp" --define "package_version ${version%-*}" --define "package_release $release" "$tmp/SPECS/q2prox.spec"
cp "$tmp/RPMS/x86_64/q2prox-$version.x86_64.rpm" "$out/"
