# Q2PRO-X 1.6.2 HF3 for Linux x86-64

[Русский](README_RU.md) · [Download and install](https://github.com/q2trek/Q2PRO-X-Linux/releases/tag/v1.6.2-hf3-linux.1)

Install the package for your distribution or extract the portable archive
into a new folder. The game data comes separately.

## First launch

Create `~/q2prox-import/` and put these files in it. Don’t rename or unpack the ZIPs.

- `pak0.pak` from the `baseq2` folder of your own copy of Quake II.
  For maps `q2dm1` through `q2dm8`, add `pak1.pak` from the same folder.
- [HF5](https://github.com/Quake-Journey/Q2PRO-X-Source/releases/tag/resources-1.6-hf5) · `q2prox-1.6-hf5-runtime-resources.zip`
- [HF9](https://github.com/Quake-Journey/Q2PRO-X-Source/releases/tag/resources-1.6-hf9) · `q2prox-1.6-hf9-menu-weather-and-hdr.zip`

For a system package, run these commands without `sudo`.

```sh
q2prox --import "$HOME/q2prox-import"
q2prox
```

For the portable archive, run these commands from the extracted folder.

```sh
./q2prox --import "$HOME/q2prox-import"
./q2prox
```

The launcher checks both ZIPs and copies the files into your profile.
It skips the intro music. Keep your Quake II files private.

Next time, run just the second command. To start a dedicated server,
append `--server +map base1`.

The client and server share a profile in `~/.local/share/q2prox/`.
If `XDG_DATA_HOME` is an absolute path, the profile is in `$XDG_DATA_HOME/q2prox/`.
Game data goes in `baseq2/` inside the profile. Back up the profile before updating.

This build supports music playback through FFmpeg. LiveKit voice chat and
local bots are disabled.

## Portable archive requirements

You’ll need Python 3, OpenGL drivers, SDL2, libcurl, libpng, zlib and
OpenAL for sound. If a library is missing, run the command for your distribution.

### Debian and Ubuntu

```sh
sudo apt-get install python3 libcurl4 libpng16-16 libsdl2-2.0-0 libopenal1
```

### Fedora

```sh
sudo dnf install python3 libpng sdl2-compat openal-soft
```

### Arch Linux

This also upgrades installed packages. Check the list before confirming.

```sh
sudo pacman -Syu --needed python curl libpng sdl2-compat openal
```

## Source and licenses

See `LICENSE` for the GPL-2.0 text, `licenses/` for third-party notices
and `licenses/ffmpeg/BUILD.txt` for the FFmpeg build settings.
The package includes the FFmpeg source in `third-party-sources/ffmpeg-8.1.1.tar.xz`.
See `BUILD_INFO.txt` for the commit ID and GitHub for the [Linux source code](https://github.com/q2trek/Q2PRO-X-Linux/tree/v1.6.2-hf3-linux.1).

This software is based in part on the work of the Independent JPEG Group.
