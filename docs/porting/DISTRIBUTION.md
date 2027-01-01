# Packaging Q2PRO-X for Linux x86-64

For installation and data import, see the player guides in
[English](../../tools/linux/public/README.md) and
[Russian](../../tools/linux/public/README_RU.md).

Build from one clean, full Git clone. The tag `1.6.2-hf3-linux.1`, source
archive and binaries must identify the same commit. Native packages use
`1.6.2.3.1-2` for 1.6.2, hotfix 3, Linux.1, packaging revision 2.
This packaging revision upgrades `1.6.2.3.1-1` without changing Linux.1.

## Export a source snapshot

Run this from the checkout root with Bash and Git supporting
`archive --add-file`. It preserves the factory presets’ line endings and
adds the engine version, full commit ID and a dated list of changes
since upstream HF3. The export stops if the tree already contains any
of these three files.

```bash
(
  set -euo pipefail
  export GIT_NO_REPLACE_OBJECTS=1 GIT_ATTR_NOSYSTEM=1
  test -z "$(git rev-parse --show-prefix)"
  test "$(git rev-parse --is-shallow-repository)" = false
  dirty=$(git status --porcelain)
  test -z "$dirty"
  test ! -s "$(git rev-parse --git-path info/attributes)"
  test ! -s "$(git rev-parse --git-path info/grafts)"
  sha=$(git rev-parse --verify 'HEAD^{commit}')
  base=6a092cfa23564ec7fe992f41552bf107c73f1940
  git merge-base --is-ancestor "$base" "$sha"
  existing=$(git ls-tree --name-only "$sha" -- VERSION COMMIT CHANGES-linux-port.txt)
  test -z "$existing"
  count=$(git rev-list --count "$sha")
  version="r${count}~${sha:0:7}"
  name=q2prox-1.6.2-hf3-linux.1-source
  out=$(mktemp -d "$HOME/q2prox-source.XXXXXXXX")
  printf '%s\n' "$version" > "$out/VERSION"
  printf '%s\n' "$sha" > "$out/COMMIT"
  git log --reverse --date=short --format='%ad %h' --name-status \
    "$base..$sha" > "$out/CHANGES-linux-port.txt"
  git -c core.attributesFile=/dev/null -c tar.umask=0022 archive --format=tar.gz \
    --prefix="$name/" --add-file="$out/VERSION" --add-file="$out/COMMIT" \
    --add-file="$out/CHANGES-linux-port.txt" --output="$out/$name.tar.gz" "$sha"
  cd "$out"
  rm VERSION COMMIT CHANGES-linux-port.txt
  sha256sum "$name.tar.gz" > SHA256SUMS
  sha256sum -c SHA256SUMS
  printf 'Source export in %s\n' "$out"
)
```

Extract the verified archive outside any checkout. Compare `cat COMMIT` and `python3 version.py`
with the intended commit and engine version, then [build and test](LINUX.md#1-build-with-system-libraries)
the extracted source. It omits Git history, caches, downloaded SDKs and
game PAKs. A portable rebuild also needs the inputs in [section 3](LINUX.md#3-portable-builds-for-maintainers).

## Stage the public runtime

Run [the portable build](LINUX.md#3-portable-builds-for-maintainers) with
`--livekit-sdk` and omit `--checks-only`. **Never publish files from
`dist/`.** The local candidate contains upstream resources. The private
archive includes prebuilt SDKs, and the work folders can contain logs and
local paths.

Use the same checkout and keep `HEAD` unchanged. The command
`python3 tools/linux/public/stage.py FULL_DIR EMPTY_NEW_DIR --archive PATH --archive-sha256 HEX` takes the
extracted game directory and creates a new directory outside it. The
destination must not exist. You need `readelf` from binutils. Staging
verifies the archive digest and matches the executables against the archive.

Run these commands in Bash from the checkout root. The example uses the
default local archive name. If you passed `--revision` to `release.py`,
use the corresponding archive filename.

```bash
work=$(mktemp -d "$HOME/q2prox-stage.XXXXXXXX")
out="$work/packages"
full=q2prox-1.6.2-hf3-linux-x86_64
name=q2prox-1.6.2-hf3-linux.1-x86_64
runtime="$work/$name"
mkdir "$out" &&
  (cd dist/linux-release/candidate && sha256sum -c SHA256SUMS &&
   tar -xzf "$full.tar.gz" -C "$work") &&
  archive="$PWD/dist/linux-release/candidate/$full.tar.gz" &&
  archive_sha256=$(sha256sum "$archive" | cut -d' ' -f1) &&
  python3 tools/linux/public/stage.py "$work/$full" "$runtime" \
    --archive "$archive" --archive-sha256 "$archive_sha256" > "$work/runtime.sha256" &&
  (cd "$runtime" && sha256sum -c "$work/runtime.sha256") &&
  tar --owner=0 --group=0 -C "$work" -czf "$out/q2prox-1.6.2-hf3-linux.1-portable-x86_64.tar.gz" "$name"
```

The staged tree includes the Python 3 launcher, licenses, LiveKit libraries and FFmpeg source.
It excludes both upstream resource packs and personal game data. Test
imports in a separate profile. Keep the staged tree unchanged.

## Build packages

Use the same shell and choose the command for your target. Each script
takes the staged runtime and an output directory outside it. Set `export Q2PROX_PACKAGE_VERSION=1.6.2.3.1-2` before packaging.

| Format | Command | Build tools |
| --- | --- | --- |
| Debian / Ubuntu | `bash tools/linux/public/deb.sh "$runtime" "$out"` | Podman with a Debian 12 image |
| Fedora | `bash tools/linux/public/rpm.sh "$runtime" "$out"` | `rpmbuild` |
| Arch Linux | `bash tools/linux/public/arch/build.sh "$runtime" "$out"` | `makepkg` as a regular user |
| AppImage | `bash tools/linux/public/appimage.sh "$runtime" "$out"` | curl, tar, desktop-file-utils and squashfs-tools |
| Flatpak | `bash tools/linux/public/flatpak/build.sh "$runtime" "$out"` | Flatpak with `org.freedesktop.Platform` 26.08 for x86-64 |

## Check the release files

Review [third-party components and assets](../THIRD_PARTY.md) and
[matching sources](../../tools/linux/public/SOURCES.md). Resolve any
questions about redistribution, including the origin of fonts, sounds
and textures. Check licenses, notices, build instructions and source
archives against the binaries. Include only reviewed files in a fresh
release directory. Generate a new checksum list there.

```sh
test ! -e SHA256SUMS && sha256sum -- * > SHA256SUMS && sha256sum -c SHA256SUMS
```

Test each format on its target system before sharing it.

- Check installed paths, package ownership, libraries and desktop icon.
  Launch from the menu and verify that the shortcut starts `q2prox`.
- Import the data and load `base1` on the server. With the installation
  read-only, save client settings and check them after restart.
- Test a mounted AppImage on the oldest supported system. For Flatpak,
  check file access after restart, graphics, audio and network permissions.
- Test upgrade and removal with a copy of an existing profile. Verify
  that settings and PAKs survive. Keep old `.so` files out of the profile.
