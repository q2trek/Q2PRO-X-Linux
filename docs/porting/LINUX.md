# Q2PRO-X 1.6.2 HF3 on Linux x86-64

To play a downloaded build, follow the [installation guide](../../tools/linux/public/README.md)
([по-русски](../../tools/linux/public/README_RU.md)).

For a native build, run sections 1 and 2 from the root of the Linux
source archive or checkout. Maintainers need a full clone for section 3
and [packaging](DISTRIBUTION.md).

This fork also fixes shared engine code for item timers in DM2 demos,
seeking in MVD recordings with legacy OpenTDM weapon data, restoring
OpenGL state after drawing rain, and handling out-of-range values in
saved statistics layouts. The checks below cover Linux.

## 1. Build with system libraries

On Debian 12, install the build tools and development headers with

```sh
sudo apt-get install build-essential git meson ninja-build pkg-config python3 \
  libsdl2-dev libcurl4-openssl-dev libpng-dev libjpeg-dev zlib1g-dev libopenal-dev
```

On other distributions, use the equivalent C and C++ toolchain, Meson
(0.59 or later), Ninja, pkg-config, Python 3 and development packages.

```sh
meson setup build-linux -Dwrap_mode=nodownload -Dmapgen=false \
  -Dbuildtype=release -Dsystem-wide=false -Dotx-local=disabled
ninja -j6 -C build-linux
```

This builds `Q2PRO-X`, `q2proded` and `gamex86_64.so` in `build-linux/`.
Meson uses installed dependencies without downloading subprojects.
The external map generator and local OpenTDM-X bots are disabled.
SDL2 provides video. Meson also detects native X11 and Wayland support
and system FFmpeg for online music. Use `-Davcodec=disabled` to omit music.
LiveKit voice chat is off by default on Linux.

Run five standalone C tests for keypad input, locale, CPU topology, ELF
detection and feature combinations without starting the game.

```sh
tools/linux/test_native.sh build-linux
```

To list the 77 project checks and run one against this build, use

```sh
python3 -B tools/run_checks.py --list
python3 -B tools/run_checks.py --build build-linux check_portable_data_formats.py
```

Some other checks require runtime resources or a stock Quake II PAK.
The portable build in section 3 prepares these inputs for the full suite.

Additional checks outside the release suite include the following.

- Run `python3 -B tools/q2prox_faq/test_faq_sources.py` to check Git detection
  for packaged source trees.
- Run [check_mvd_seek.py](../../tools/check_mvd_seek.py) manually with GDB
  installed. Pass the path to a debug build of `Q2PRO-X` as its argument.
  The script generates its own recording.
- The [music](../../tools/linux/ffmpeg/test_music.sh) and
  [voice chat](../../tools/linux/voice-stand/run.sh) comparisons require
  an earlier set of binaries without these features as a baseline.

## 2. Prepare a playable directory

Put your Quake II PAKs and both original ZIPs in `~/q2prox-import/`
as shown in the [first launch guide](../../tools/linux/public/README.md#first-launch).
The launcher checks the ZIPs against the SHA-256 values in
[DEPENDENCIES.json](../../DEPENDENCIES.json). It imports resources into
the same profile as the public packages. Back up an existing profile first.

Run this Bash block to assemble the binaries, presets and menus in a new
folder. Keep the path it prints.

```bash
(
  set -eu
  game=$(mktemp -d "$HOME/q2prox.XXXXXXXX")
  echo "Game directory: $game"
  cp -R baseq2 "$game/"
  client="$game/baseq2/q2pro-x"
  cp src/client/ui/q2pro-x.menu{,.ru,2} src/client/ui/q2pro-x-mp.menu2 \
    src/client/ui/q2pro.modhelp build-linux/gamex86_64.so "$client/"
  install -Dm644 assets/avfx_surface_coverings/manifest.json \
    "$client/avfx/surface_materials/coverings_manifest.json"
  cp build-linux/Q2PRO-X build-linux/q2proded tools/linux/public/q2prox "$game/"
  "$game/q2prox" --import "$HOME/q2prox-import"
)
```

From the printed directory, run `./q2prox` to play or
`./q2prox --server +map base1` to start the dedicated server.
The [troubleshooting guide](../../tools/linux/README.md#if-the-game-fails-to-start)
also covers core dumps. Linux has no Windows client updater.

## 3. Portable builds for maintainers

[release.py](../../tools/linux/release.py) builds from committed files in a
full Git clone with clean tracked files. It requires the upstream resource
tag even if the resource ZIPs are cached. If the tag is missing, fetch it with

```sh
git fetch https://github.com/Quake-Journey/Q2PRO-X-Source.git tag resources-1.6-hf11
```

Use Python 3.11+, Git with `git archive --add-file`, rootless Podman and
GitHub CLI (`gh`). Allow network access for container images, packages and
the libjpeg-turbo wrap. Unless both resource ZIPs are cached under their
original names in `.deps-cache/`, `gh` also needs read access to upstream
releases. The script fetches and verifies the resources itself.

Supply a stock Quake II `pak0.pak` with `maps/base1.bsp` and a matching
FFmpeg build. [media-inputs.json](../../tools/linux/media-inputs.json)
pins the SHA-256 of each SDK file. The script rejects mismatches even
if the versions agree. Both builds disable local bots.

- **FFmpeg 8.1.1.** Keep the unmodified [source archive](https://ffmpeg.org/releases/ffmpeg-8.1.1.tar.xz)
  beside the SDK directory. The [download helper](../../tools/linux/ffmpeg/build.sh)
  checks SHA-256 `b6863adde98898f42602017462871b5f6333e65aec803fdd7a6308639c52edf3`.
  Run `tools/linux/ffmpeg/build.sh download "$HOME/media"` on the host.
  In a build container, mount that directory at `/work` and the checkout at
  `/src`. From `/work`, run `/src/tools/linux/ffmpeg/build.sh build /work`.
  This embeds the required prefix `/work/build-ffmpeg` and leaves
  `build-ffmpeg/` next to `ffmpeg-8.1.1.tar.xz` on the host.
- **LiveKit (optional, local tests only).** The [SDK script](../../tools/linux/livekit/build.sh) lists
  Debian build dependencies with `packages`. As a regular user, run it
  with `fetch CACHE`, then `build CACHE WORK` using the same cache and
  an empty workspace. It applies the project patch and installs to
  `deps/lk-sdk-linux/` in the checkout. That destination must be absent
  before the SDK build.

To prepare a build for public packaging, run this from the checkout.

```sh
python3 -B tools/linux/release.py --without-voice \
  --pak0 /path/to/QuakeII/baseq2/pak0.pak \
  --ffmpeg-root "$HOME/media/build-ffmpeg"
```

For local voice chat tests, replace `--without-voice` with
`--livekit-sdk "$PWD/deps/lk-sdk-linux"`. Public staging rejects
voice-enabled builds.

Both modes compile the game and run the project checks with your PAK
mounted read-only. Add `--checks-only` to stop there and keep the log.
Otherwise the script verifies the two local archives, rebuilds the client
offline with the archived SDKs and tests the game archive in six Linux
containers. It uploads nothing.

**Keep all of `dist/` local.** Even the archive in
`dist/linux-release/candidate/` contains the upstream resource packs.
See the [local test guide](../../tools/linux/README.md) to use it.
The `private/` directory holds a rebuild archive, checksum and log.
For distribution, [stage a separate runtime](DISTRIBUTION.md#stage-the-public-runtime)
from the verified candidate built without voice chat.
