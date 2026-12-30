# Q2PRO-X 1.6.2 HF3 for Linux x86-64

[Русский](README_RU.md) · [Download and install](https://github.com/q2trek/Q2PRO-X-Linux/releases/tag/v1.6.2-hf3-linux.2)

Install the package for your distribution or extract the portable archive
into a new folder. The game data comes separately.

## First launch

Create `~/q2prox-import/` and put these files in it. Don’t rename or unpack the ZIPs.

- `pak0.pak` from the `baseq2` folder of your own copy of Quake II.
  For maps `q2dm1` through `q2dm8`, add `pak1.pak` from the same folder
  in the classic Steam version.
- For multiplayer and local bots, copy `baseq2/players/` from your Quake II
  folder beside `pak0.pak`. The importer accepts regular files for
  `male`, `female`, `cyborg` and `crakhor` with `.md2`, `.pcx` or `.wav`
  extensions. Symbolic links are not accepted.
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

## Voice chat and local bots

The packages support LiveKit voice chat, FFmpeg music and local OpenTDM-X
hosting. For voice, use **Sound & acoustics → Voice chat**. OpenAL is needed
for both listening and transmitting.

**Before you connect:** An existing profile keeps its voice settings. If
autojoin, microphone and VAD are enabled, joining a game server can start voice
transmission. Turn off autojoin or the microphone in the voice menu before
connecting. You can also enter `vc_autojoin 0` and `vc_mic_enable 0` in the
console.

In a new profile voice chat, autojoin and the microphone are off. Push-to-talk
(PTT) is selected by default. Enable voice chat and join the room, enable the
microphone and bind a talk key in the voice menu. Hold the key to speak. Voice
activation (VAD) sends sound at or above the configured threshold without
holding the key. `voice_mic_toggle` turns the microphone on or off. Use
`voice_leave` to leave the room. You may need to join again after changing game
servers.

When joining a voice room, the client sends an HTTP POST to `/voice/prepare`
on the configured voice service. It includes the API version, game server
address, player and display names, client version, room mode and, for a manual
room, its name. The service returns connection details and a room token.

Local bots need a separate compatible Linux OpenTDM-X package. **At release,
the standard source does not offer one.** If the selected source has no
compatible release, the client explains why. An already installed, working
package can be used offline. If installation fails, do not delete the installer
state manually.

## Portable archive requirements

You’ll need glibc 2.35 or later, Python 3, OpenGL drivers, SDL2, libcurl, libpng, zlib and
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
See `BUILD_INFO.txt` for the commit ID and GitHub for the [Linux source code](https://github.com/q2trek/Q2PRO-X-Linux/tree/v1.6.2-hf3-linux.2).

This software is based in part on the work of the Independent JPEG Group.
