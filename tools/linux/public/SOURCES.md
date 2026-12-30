# Third-party sources for the Linux release

## JPEG

The client links libjpeg-turbo 3.1.0 statically. The release asset ending in
`-third-party-sources.tar.gz` contains the library sources used by Meson and
the WrapDB 3.1.0-1 build files already applied. Run `sha256sum -c SHA256SUMS`
in the extracted directory. Copy `subprojects/libjpeg-turbo-3.1.0` into
`subprojects/` in a fresh checkout of the matching Q2PRO-X tag. Pass
`--wrap-mode=nodownload --force-fallback-for=libjpeg -Dlibjpeg=enabled`
to `meson setup`.

To use the original archives instead, put the [source tarball](https://github.com/libjpeg-turbo/libjpeg-turbo/releases/download/3.1.0/libjpeg-turbo-3.1.0.tar.gz)
and [WrapDB patch](https://wrapdb.mesonbuild.com/v2/libjpeg-turbo_3.1.0-1/get_patch)
in `subprojects/packagecache/`. Use the filenames and SHA-256 values in
`subprojects/libjpeg-turbo.wrap`. See `LICENSE.md`, `README.ijg` and
`LICENSE.build` in the extracted library directory.

This software is based in part on the work of the Independent JPEG Group.

## FFmpeg

The five shared libraries in `lib/` use unmodified [FFmpeg 8.1.1](https://ffmpeg.org/releases/ffmpeg-8.1.1.tar.xz).
The runtime includes `third-party-sources/ffmpeg-8.1.1.tar.xz` and
`licenses/ffmpeg/BUILD.txt`. Install a C toolchain,
Make, xz and NASM. Run this from a fresh Q2PRO-X source checkout.

```sh
tools/linux/ffmpeg/build.sh build /path/to/third-party-sources
```

The script verifies the archive and installs into `build-ffmpeg/` under
the current directory. Use its absolute path for `-Dffmpeg-root`.
