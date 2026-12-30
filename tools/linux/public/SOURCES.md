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

## LiveKit, SoXR and WebRTC

The voice build uses the C++ SDK at `e69c646d355ce41de59c2aade09a70863699d3d2`,
the Rust SDK at `5b1561be28f669a63ded36d8e3bab24b73471ba4`, and the patch
`third_party/livekit/client-sdk-cpp-q2prox.patch`. The Rust SDK includes
SoXR 0.1.3 in `soxr-sys/src`; `soxr-sys/build.rs` builds it as a static library.
Its LGPL-2.1-or-later notice and other component notices are in
`licenses/livekit/COMPONENTS.tsv` and `licenses/livekit/LICENSES.txt` in the
runtime. `tools/linux/livekit/build.sh` records the SDK revisions, dependencies,
toolchain and build commands. Its `fetch CACHE` and `build CACHE WORK` modes
rebuild the SDK using the pinned prebuilt WebRTC archive. For a modified SoXR,
see the working-copy and verification procedure in `WEBRTC-SOURCES.md`.

WebRTC is linked statically into `liblivekit_ffi.so` from the LiveKit
`webrtc-7af9351` Linux x64 archive, SHA-256
`8bf389f03fd8203486eb0a39ad9b36dcd86fd4487fb65640f8a8b903294b617f`.
The provider's notices, including FFmpeg, are in
`licenses/livekit/WEBRTC-LICENSE.md`. This FFmpeg is separate from the five
shared FFmpeg 8.1.1 libraries described above. The provider's
[build recipe](https://github.com/livekit/rust-sdks/tree/webrtc-7af9351/webrtc-sys/libwebrtc)
uses the moving `webrtc-sdk/webrtc` branch `m144_release`. The source snapshot
at `770e5461892d7d1aaff7ff886ab1fc7c5cd77bd1` is supported by the branch
history, an audio-device string present in the prebuilt library and the final
FFI library, and matching headers. Its DEPS pins Chromium FFmpeg at
`583a135878d38065ef1e3d08cd80b7fbe76e0a7b`; all 1,349 FFmpeg headers in
the prebuilt archive match that source snapshot byte for byte. The provider's
`args.gn` enables Chrome FFmpeg branding and H.264. The build log identifying
the exact WebRTC checkout was not available. See `WEBRTC-SOURCES.md` for the
inputs, evidence limits and a recipe for rebuilding with modified FFmpeg;
that rebuild has not been tested for this release.
