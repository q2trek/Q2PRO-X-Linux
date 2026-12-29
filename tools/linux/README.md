# Q2PRO-X for Linux — portable `.tar.gz`

## System libraries

Choose the command for your distribution.

### Ubuntu 22.04 and 24.04, Debian 12 and 13 (apt)

If needed, refresh the package lists first with `sudo apt-get update`.

```sh
sudo apt-get install -y --no-install-recommends libcurl4 libpng16-16 libsdl2-2.0-0 libopenal1
```

### Fedora (dnf)

```sh
sudo dnf install -y --setopt=install_weak_deps=False libpng sdl2-compat openal-soft
```

### Arch Linux (pacman)

On Arch, this command also updates installed packages. Review the transaction
before confirming.

```sh
sudo pacman -Syu --needed libpng sdl2-compat openal
```

## Quake II files

Before extraction, verify the archive beside its `SHA256SUMS` file with
`sha256sum -c SHA256SUMS` from that directory.

Extract the archive to a folder you can write to. Copy `pak0.pak` from your
own copy of Quake II into the `baseq2` folder next to `Q2PRO-X`. For maps
`q2dm1`–`q2dm8`, copy `pak1.pak` there as well.

## Launch and shortcut

Open a terminal in the extracted folder and launch the game:

```sh
./Q2PRO-X
```

To launch from another folder, use the full path, for example
`~/Games/q2prox/Q2PRO-X`. The game switches to its own folder automatically.

To add Q2PRO-X to the Games section of your applications menu, run this as
a regular user, without sudo:

```sh
./install-shortcut.sh
```

The full path to the game folder must be valid UTF-8 and contain no `=`,
`%`, or control characters (including newlines). If installation is refused,
rename or move the folder. Whenever the path changes, run the command again
from the game folder. To remove the shortcut regardless of the path, run
`./install-shortcut.sh --remove`.
Both commands leave an existing `Q2PRO-X.desktop` without the installer marker unchanged.

## Updating the portable build

Back up your settings and unpack the new archive into a fresh folder.
Copy only your own Quake II PAKs (such as `pak0.pak` and `pak1.pak`) from
the old game’s `baseq2/` to the new one, even if you keep settings separately.
Leave any PAKs already in your separate profile’s `baseq2/` there.

Copy your personal config files if you kept them in the game folder.
For a separate profile, pass its existing absolute path to `+set homedir`
as shown below. A relative path would point inside the new game folder.

Do not copy old `.so` files or the old `lib/` folder. If you use the shortcut,
run `./install-shortcut.sh` from the new game folder.

## Settings

By default, the game keeps its settings in the game folder. To store settings
(config files), demos, screenshots, the console log, and downloaded files in
a separate folder, substitute its absolute path in this example.

```sh
./Q2PRO-X +set homedir "$HOME/Games/my-settings"
```

The shortcut created by `install-shortcut.sh` does not save `+set homedir`.
To use a separate profile, include that argument on the command line
each time you start the game.

The OpenAL settings file `alsoft.ini` goes in the settings folder itself.
`sv writeip` saves `listip.cfg` under the active game directory (`baseq2` or
the mod), alongside the `q2pro-x/` directory used for the SP debug log.
With an empty `homedir`, these files go under `basedir`. Relative paths in
`+set homedir` and `+set basedir` are resolved from the game folder, even when
you launch from another folder. You can also use an absolute path.

## If the game fails to start

If clicking the shortcut does nothing, run `./Q2PRO-X` from a terminal in
the game folder. If a library required at startup, such as SDL2, is missing,
the system loader prints an error in the terminal before the game starts.
In this case, no error dialog appears. The game can start without OpenAL and
try the SDL audio driver instead.

If the game reaches the fatal error handler (`Sys_Error`), it writes the
message to standard error (stderr). When launched from the applications
menu, the game may also show an error dialog. This depends on the SDL version
and the value of `SDL_VIDEODRIVER`. In scripts, add `+set sys_exitonerror 1`
to the game's command line to make it exit without a dialog. The help text
for `sys_exitonerror` says “(Windows)”. The setting works on Linux as well.

## Game crashes (CRASH)

When a signal causes a crash, the game may write a `Crash:` line to stderr
with the signal, the fault address and, when available, the instruction
address. Keep the executable from the crashed build at its original path
and open a terminal in the game folder. Look for a core dump and get a
backtrace even if the line is missing, for example after a worker thread
stack overflow.

If your system uses `systemd-coredump`, find the crash by time and signal.
For a server crash, use `q2proded` in place of `Q2PRO-X`.

```sh
coredumpctl list Q2PRO-X
```

Replace `12345` with the number from the `PID` column.

```sh
pid=12345
coredumpctl info "$pid"
file ./Q2PRO-X
readelf -n ./Q2PRO-X
```

Check the crash time, signal, and executable path in `coredumpctl info`.
If the PID appears more than once, first narrow the time range as shown below.
Compare the game's build ID there with the `Build ID` in
`readelf -n`. If they differ, find the executable from the crashed build.
If the journal omits the game's build ID, use `eu-unstrip` from elfutils
to read it from the saved core dump. If `Storage` lists a file you can
read, substitute its path.

```sh
eu-unstrip -n --core="/path/from/Storage"
```

If direct reading fails, use `coredumpctl dump` to make a temporary copy.

```sh
core_dir=$(mktemp -d) &&
coredumpctl -o "$core_dir/q2prox.core" dump "$pid" &&
eu-unstrip -n --core="$core_dir/q2prox.core"
```

The build ID for `Q2PRO-X` appears in the second column before `@`.
If it is missing there as well, mention that in the report. You can
delete the temporary copy after checking. For the next step, install GDB
if it is missing.

```sh
coredumpctl gdb "$pid"
```

Enter these three commands at the GDB prompt.

```gdb
bt
thread apply all bt
quit
```

If `coredumpctl gdb` is unavailable, use `coredumpctl debug "$pid"`.

If the PID appears more than once, use the same narrow interval around
the chosen crash for `info`, `dump`, and `gdb` (or `debug`). Replace the
example times with your own from the list. Check the time, signal, and
path in the `info` output before continuing. Run `dump` only if you need
a temporary copy.

```sh
since='2025-01-15 18:20:00'
until='2025-01-15 18:20:10'
coredumpctl --since="$since" --until="$until" info "$pid"
core_dir=$(mktemp -d) &&
coredumpctl --since="$since" --until="$until" -o "$core_dir/q2prox.core" dump "$pid"
coredumpctl --since="$since" --until="$until" gdb "$pid"
```

If the core fails to open, check the `Storage` field in `coredumpctl info`, your
access permissions, and `coredump.conf`. Without `systemd-coredump`, check
`ulimit -Sc` and `cat /proc/sys/kernel/core_pattern`. A pattern starting with `|` names
the handler to check. If the kernel writes a file, check write permissions
and raise the terminal's limit before relaunching the game if needed
(`ulimit -Sc unlimited` if the hard limit allows it). Open the file with
`gdb ./Q2PRO-X /path/to/core` and enter the same GDB commands.

If the crash is reproducible, launch `gdb --args ./Q2PRO-X` from the game
folder and append your usual game arguments to the command. Enter `run`
in GDB and reproduce the crash. When GDB stops on the signal, enter
`bt` and `thread apply all bt`.

If Ubuntu Apport saved a report you can read in `/var/crash`, substitute
the path to your own `.crash` file.

```sh
apport_dir=$(mktemp -d) &&
apport-unpack /var/crash/report-name.crash "$apport_dir"
```

If unpacking produces `CoreDump`, open it with
`gdb ./Q2PRO-X "$apport_dir/CoreDump"` and enter the same GDB commands.
You can use either method as a regular user.

Include the `Crash:` line if it appeared and the backtrace if available.
Add the game version and build ID, Linux distribution and kernel version,
video driver and OpenGL lines, and the last lines of the game log. Remove
personal details from the text. The core contains process memory. Keep
the file locally and send only the text.

## Differences from Windows

The release is checked with software OpenGL using EGL offscreen or Xvfb
inside a container.

- Graphics use system OpenGL. Internal HDR rendering and ordinary screenshots
  work. HDR display output, HDR, JPEG XL and JPEG XR captures, and Windows
  video driver choices are hidden. With SDL, Alt+Enter toggles fullscreen.
  Use `vid_geometry` to set the window size. The game checks tessellation
  support through the driver.
- Local mods require Linux game libraries (`.so`). The 32-bit DLL bridge
  and the Windows OpenAL bridge are unavailable. OpenAL uses the system
  library, and you can choose the audio device from the menu.
- Voice chat, microphone selection, online music search, and playback are
  available. Remote OpenTDM-X bot management is available. Local bots and
  their update menu are hidden.
- See the [LiveKit notices](licenses/livekit/NOTICE) and [FFmpeg build
  details](licenses/ffmpeg/BUILD.txt). The archive includes the FFmpeg
  source in `third-party-sources/ffmpeg-8.1.1.tar.xz`.
- Client updates are hidden on Linux. OpenTDM-X package updates are separate
  and available when local bots are enabled; demo information updates are separate too.
- Font menus offer the classic font and the built-in font for each surface.
  Saved Windows and TTF/OTF options use the built-in font. The game selects
  Russian based on the system locale. To enable Russian manually, enter
  `cl_console_utf8_ru 1` in the game console.
- Network God collects route information, including traffic on the
  interface the game uses to reach the server. For example, a connection
  through a VPN shows the VPN interface counters. The
  `q2prox_network_god_traffic` page, the 30-second `network_god_traffic_check`,
  and the monitor settings are available. The settings are `cl_network_god_traffic_monitor`,
  `cl_network_god_traffic_rx_kbps` and `cl_network_god_traffic_tx_kbps`
  (thresholds in KiB/s), and `cl_network_god_traffic_sustain_sec`.
  Application scanning and its `cl_network_god_traffic_app_scan` setting
  remain hidden.
- The AVFX worker pool uses the CPUs available to the process. Thread
  affinity and E-core settings are hidden.
- Windows crash dumps and Windows service mode are unavailable.

Run `q2prox_feature_info` in the game console to check feature availability.

## License and source code

Q2PRO-X is distributed under the GPL-2.0. See `LICENSE` for the license text
and the `licenses` folder for library licenses.

The `Commit` line in `BUILD_INFO.txt` identifies the Linux source revision.
In a clone of the Linux fork, replace `HASH` with that value and run
`git show --no-patch HASH` to check the revision. If it is missing, ask
the distributor for the matching source and include the commit ID.

This software is based in part on the work of the Independent JPEG Group.
