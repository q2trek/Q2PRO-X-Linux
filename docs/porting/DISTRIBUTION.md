# Linux distribution

Use a full Git clone for development and the portable build pipeline. A
source snapshot lets packagers build without Git history. Players need the
portable runtime or a tested package, plus their own Quake II data.

## Export a source snapshot

Run this Bash block from the root of a clean, full clone with Git supporting
`archive --add-file`. It pins one commit and uses its Git attributes, including
the line endings of factory presets. It stops if the tree already supplies
`VERSION` or `COMMIT`. Review those files before changing the recipe.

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
  existing=$(git ls-tree --name-only "$sha" -- VERSION COMMIT)
  test -z "$existing"
  count=$(git rev-list --count "$sha")
  version="r${count}~${sha:0:7}"
  name="q2prox-$version"
  out=$(mktemp -d "$HOME/q2prox-source.XXXXXXXX")
  printf '%s\n' "$version" > "$out/VERSION"
  printf '%s\n' "$sha" > "$out/COMMIT"
  git -c core.attributesFile=/dev/null archive --format=tar.gz \
    --prefix="$name/" --add-file="$out/VERSION" --add-file="$out/COMMIT" \
    --output="$out/$name.tar.gz" "$sha"
  cd "$out"
  rm VERSION COMMIT
  sha256sum "$name.tar.gz" > SHA256SUMS
  sha256sum -c SHA256SUMS
  printf 'Source export in %s\n' "$out"
)
```

Only the archive and its checksum list belong in this new directory.
The archive contains the committed files, the version used by
[`release.py`](../../tools/linux/release.py) and the full commit ID.
It omits the checkout's Git database, caches, downloaded SDKs and game PAKs.
Unpack outside any checkout and compare `python3 version.py` and `cat COMMIT`
with the intended revision. Build and test that exact export in a clean
environment using [Linux build instructions, section 1](LINUX.md).

## Portable runtime and user data

[Section 3](LINUX.md#3-portable-builds-for-maintainers) checks a portable
build. Omit `--checks-only` for local packaging and distribution tests.
Inspect the runtime archive and checksums under `dist/linux-release/candidate/`.
Keep the rest of `dist/` local. Work directories and `private/` can contain
logs, machine paths and a separate `-src.tar.gz` with prebuilt dependencies.
Review the source materials for each binary separately. The snapshot above
does not include everything needed to reproduce the portable build offline.

For a read-only installation, verify the runtime checksum and unpack into a
fresh directory before making it read-only. Keep the bundled libraries and
`baseq2/` layout together. Set the example paths below and create a fresh
profile once as the user who will play. If the profile exists, stop and
reuse it without copying over its files.

```bash
(
  set -eu
  profile="$HOME/q2prox-profile"
  mkdir -m 700 "$profile"
  mkdir "$profile/baseq2"
  cp "/path/to/QuakeII/baseq2/pak0.pak" "$profile/baseq2/"
)
```

Use one of these commands each time. Both programs need the absolute profile
path. Skip `install-shortcut.sh` for this layout because its shortcut omits
`+set homedir`.

```sh
"/opt/q2prox/Q2PRO-X" +set homedir "$HOME/q2prox-profile"
"/opt/q2prox/q2proded" +set homedir "$HOME/q2prox-profile" +map base1
```

Keep personal PAKs and settings across upgrades. Never copy old `.so` files
into the profile. Test each update with a backup of an existing profile.

## Checks before distribution

Check [third-party components and assets](../THIRD_PARTY.md), including
font atlases, sounds and textures with incomplete provenance. Resolve
redistribution questions and prepare the matching notices, sources and
build instructions for each artifact before sharing it. Exclude personal
Quake II data from every format.

| Format | Checks for a candidate |
| --- | --- |
| Git / source | Pin the full commit. Verify checksums, version, executable bits and a clean build from the extracted archive. |
| Portable `.tar.gz` | Check runtime libraries on each target distribution. Load `base1` on the server and save client settings with the program directory read-only. |
| [AppImage](https://docs.appimage.org/reference/best-practices.html) | Have `AppRun` pass the persistent profile path. Test the mounted image on the oldest supported system and replace it without losing settings. |
| [Flatpak](https://docs.flatpak.org/en/latest/sandbox-permissions.html) | Import the user's PAK into writable app data. Test access after restart, graphics, audio and networking with minimal sandbox permissions. |
| `.deb`, `.rpm`, Arch | Build in clean target environments. Check declared dependencies, installed paths, package ownership and install, upgrade and removal without changing user data. |

For desktop packages, check that the installed `.desktop` file resolves
`Exec` to a launcher that sets the profile and `Icon` to the installed icon.
Launch from the applications menu after an upgrade and verify access to the
same PAK and saved settings. These are acceptance checks for future packages.
