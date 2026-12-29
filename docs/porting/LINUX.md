# Q2PRO-X 1.6.2 HF3 on Linux x86-64

Run the commands from the root of the `linux` checkout. Sections 1 and 2
cover a native build for your machine. Section 3 describes the separate
portable build used for release checks. See
[Distribution formats](DISTRIBUTION.md) for packaging options.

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

The build produces binaries. The menus, presets and artwork come from
the source tree and two upstream resource packs listed in
[DEPENDENCIES.json](../../DEPENDENCIES.json). Use a fresh writable folder
so you keep existing settings intact. The following Bash example uses
`curl`, `sha256sum` and `unzip`. Set `pakdir` to your own Quake II data directory.

```bash
(
  set -eu
  pakdir=/path/to/QuakeII/baseq2
  game=$(mktemp -d "$HOME/q2prox.XXXXXXXX")
  echo "Game directory: $game"
  url=https://github.com/Quake-Journey/Q2PRO-X-Source/releases/download
  curl -fL "$url/resources-1.6-hf5/q2prox-1.6-hf5-runtime-resources.zip" -o "$game/hf5.zip"
  curl -fL "$url/resources-1.6-hf9/q2prox-1.6-hf9-menu-weather-and-hdr.zip" -o "$game/hf9.zip"
  (
    cd "$game"
    sha256sum -c <<'SUMS'
fb363457349cfe10e411213564f7e154ec4e0564df3f58c511089ab5b62dbce3  hf5.zip
9803ed2ad60d002d12265b875b15ed7d739c4e1414fac86929a60bd139016994  hf9.zip
SUMS
    unzip -q hf5.zip 'baseq2/*' third_party/runtime/alsoft.ini
    mv third_party/runtime/alsoft.ini .
    unzip -qo hf9.zip 'baseq2/zzzz-q2pro-x-menu-weather.pak'
  )
  cp -R baseq2 "$game/"
  client="$game/baseq2/q2pro-x"
  cp src/client/ui/q2pro-x.menu{,.ru,2} src/client/ui/q2pro-x-mp.menu2 \
    src/client/ui/q2pro.modhelp build-linux/gamex86_64.so "$client/"
  install -Dm644 assets/avfx_surface_coverings/manifest.json \
    "$client/avfx/surface_materials/coverings_manifest.json"
  cp build-linux/Q2PRO-X build-linux/q2proded "$game/"
  cp "$pakdir/pak0.pak" "$game/baseq2/"
)
```

For maps `q2dm1` through `q2dm8`, also copy `pak1.pak` into the new
`baseq2/` directory. Run `./Q2PRO-X` from the printed game directory.
The [portable archive guide](../../tools/linux/README.md) also covers
settings and troubleshooting. Its bundled libraries and voice chat are
specific to the portable profile. The Windows updater is unavailable on Linux.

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

Both modes require `--pak0`, `--ffmpeg-root` and `--livekit-sdk`. Use your
own stock `pak0.pak` (including `maps/base1.bsp` for packaging). The
portable build enables FFmpeg and LiveKit and disables local bots.
[media-inputs.json](../../tools/linux/media-inputs.json) pins the SHA-256
of each required SDK file. The recipes below describe the build paths.
Even with matching versions, rebuilding the SDKs can yield different hashes
and the script will reject those files.

- **FFmpeg 8.1.1.** Keep the unmodified [source archive](https://ffmpeg.org/releases/ffmpeg-8.1.1.tar.xz)
  beside the SDK directory. The [download helper](../../tools/linux/ffmpeg/build.sh)
  checks SHA-256 `b6863adde98898f42602017462871b5f6333e65aec803fdd7a6308639c52edf3`.
  Run `tools/linux/ffmpeg/build.sh download "$HOME/media"` on the host.
  In a build container, mount that directory at `/work` and the checkout at
  `/src`. From `/work`, run `/src/tools/linux/ffmpeg/build.sh build /work`.
  This embeds the required prefix `/work/build-ffmpeg` and leaves
  `build-ffmpeg/` next to `ffmpeg-8.1.1.tar.xz` on the host.
- **LiveKit.** The [SDK script](../../tools/linux/livekit/build.sh) lists
  Debian build dependencies with `packages`. As a regular user, run it
  with `fetch CACHE`, then `build CACHE WORK` using the same cache and
  an empty workspace. It applies the project patch and installs to
  `deps/lk-sdk-linux/` in the checkout. That destination must be absent
  before the SDK build.

With the pinned inputs in place, run this from the checkout on the host.

```sh
python3 -B tools/linux/release.py --checks-only \
  --pak0 /path/to/QuakeII/baseq2/pak0.pak \
  --ffmpeg-root "$HOME/media/build-ffmpeg" \
  --livekit-sdk "$PWD/deps/lk-sdk-linux"
```

`--checks-only` compiles the portable binaries, runs the project checks
with your PAK mounted read-only and leaves a log. Remove `--checks-only`
to also package the game, verify both archives, rebuild the client offline
using the archived prebuilt SDKs, and test the game package in six
distribution containers. Neither mode uploads anything.

A successful full run writes the game archive and `SHA256SUMS` to
`dist/linux-release/candidate/`. Keep `dist/linux-release/private/` local.
It contains the rebuild archive with prebuilt SDKs, its checksum and
the release log. Do not distribute that directory.
