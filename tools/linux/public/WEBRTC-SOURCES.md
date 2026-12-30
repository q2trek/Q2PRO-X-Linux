# WebRTC and Chromium FFmpeg sources

The LiveKit FFI library statically includes the provider's WebRTC build. Its
`webrtc-7af9351` Linux x64 ZIP has SHA-256
`8bf389f03fd8203486eb0a39ad9b36dcd86fd4487fb65640f8a8b903294b617f`.
The provider's `LICENSE.md` in that ZIP is identical to
`licenses/livekit/WEBRTC-LICENSE.md` in the game. The archive's `args.gn` and
`webrtc.ninja` record Chrome FFmpeg branding, H.264 and FFmpeg build targets.
The final FFI library contains FFmpeg code and has no FFmpeg DT_NEEDED entry.

The provider's tag points to Rust SDK commit
`e4707255c3c4f7b22031d64c1ed8e0364b5048bd`; its build script checks out the
moving WebRTC branch `m144_release`. WebRTC commit
`770e5461892d7d1aaff7ff886ab1fc7c5cd77bd1` was the branch head in the
observed tag-to-asset-upload window. A string introduced there appears in both
`libwebrtc.a` and the final `liblivekit_ffi.so`. All 2,530 comparable
WebRTC headers match after applying the provider patch to one of them. Its DEPS pins Chromium FFmpeg at
`583a135878d38065ef1e3d08cd80b7fbe76e0a7b`: all 1,349 FFmpeg headers in
the provider's ZIP match this source snapshot. These observations do not
replace the unavailable provider checkout/build log or prove a bit-identical
rebuild. WebRTC and its other dependencies are described by that DEPS file;
the Chromium FFmpeg source includes its own license and build files.

Source snapshots are available at:

- https://github.com/webrtc-sdk/webrtc/archive/770e5461892d7d1aaff7ff886ab1fc7c5cd77bd1.tar.gz
- https://chromium.googlesource.com/chromium/third_party/ffmpeg/+archive/583a135878d38065ef1e3d08cd80b7fbe76e0a7b.tar.gz
- https://github.com/livekit/rust-sdks/tree/webrtc-7af9351/webrtc-sys/libwebrtc

## Rebuild with modified Chromium FFmpeg

The following is a source rebuild route, not a tested or bit-reproducible
procedure for this release. It downloads the WebRTC dependency graph and
build tools, requires substantial disk space and a Linux build environment,
and executes upstream build tooling. Read the provider script first. It uses
unpinned `depot_tools` and system packages, so retain the resulting toolchain
and logs when assessing a build.

1. In a separate checkout of the provider's Rust SDK at commit
   `e4707255c3c4f7b22031d64c1ed8e0364b5048bd`, enter
   `webrtc-sys/libwebrtc`. Change the URL in `.gclient` from
   `@m144_release` to `@770e5461892d7d1aaff7ff886ab1fc7c5cd77bd1`.
2. Install Chromium `depot_tools` in that directory, put it on `PATH`, and run
   `gclient sync -D --no-history`. Verify `git -C src rev-parse HEAD` and
   `git -C src/third_party/ffmpeg rev-parse HEAD` match the two commits above.
   Apply the desired FFmpeg changes inside `src/third_party/ffmpeg`.
3. Run `./build_linux.sh --arch x64 --profile release` from that directory.
   Because `src` already exists, the script keeps this checkout, applies the
   provider patches, builds the full object graph, assembles `libwebrtc.a` and
   prefixes BoringSSL symbols. Do not select archive members by basename:
   the supplied `libwebrtc.a` contains duplicate object names. A full rebuild
   avoids deleting unrelated objects with the same name.
4. Use a new, empty cache directory with an absolute path. The next steps replace
   its WebRTC ZIP. Run `tools/linux/livekit/build.sh fetch "$CACHE"` in a
   disposable Q2PRO-X checkout first. From the provider's `webrtc-sys/libwebrtc`
   directory, replace the ZIP in that cache:

   ```sh
   rm "$CACHE/webrtc-linux-x64-release.zip"
   zip -qr "$CACHE/webrtc-linux-x64-release.zip" linux-x64-release
   sha256sum "$CACHE/webrtc-linux-x64-release.zip"
   ```

   In the disposable checkout, change only `webrtc_sha` in
   `tools/linux/livekit/build.sh` to this new hash. Run
   `tools/linux/livekit/build.sh build "$CACHE" "$WORK"` with an absolute,
   empty WORK and no existing `deps/lk-sdk-linux`. The script unpacks
   `$CACHE/webrtc-linux-x64-release.zip` into `$WORK/webrtc` and points
   `LK_CUSTOM_WEBRTC` at `$WORK/webrtc/linux-x64-release`. Check that the
   SHA-256 of `$WORK/webrtc/linux-x64-release/lib/libwebrtc.a` equals the
   `linux-x64-release/lib/libwebrtc.a` just built. The SDK script links that
   archive; use its result to rebuild the client. Keep modified sources,
   build inputs, logs and resulting binaries together.

The complete dependency fetch, modified FFmpeg rebuild and subsequent SDK
relink were not performed here. The exact provider environment and output
reproducibility remain to be verified.

## Build and check a modified SoXR

Start with a disposable Q2PRO-X checkout, an absolute empty `CACHE` and an
absolute empty `WORK`. Run `tools/linux/livekit/build.sh fetch "$CACHE"`.
The script verifies `$CACHE/sdk` is clean before copying it to `$WORK/sdk`;
editing `$CACHE/sdk/client-sdk-rust/soxr-sys` directly makes this check fail.
Create a separate copy of the complete `$CACHE/sdk`, modify its
`client-sdk-rust/soxr-sys` files, and save a patch from its Rust SDK checkout:

```sh
git -C /path/to/sdk-copy/client-sdk-rust add -N -- soxr-sys
git -C /path/to/sdk-copy/client-sdk-rust diff --binary -- soxr-sys > /absolute/path/soxr.patch
export SOXR_PATCH=/absolute/path/soxr.patch
test -s "$SOXR_PATCH"
```

The `add -N` step makes newly added files visible to `git diff`; keep the
changes unstaged in this copy. In the disposable Q2PRO-X checkout, insert
these two lines immediately after
`cp -a -- "$cache/sdk" "$sdk"` in `tools/linux/livekit/build.sh`:

```sh
git -C "$sdk/client-sdk-rust" apply --check "$SOXR_PATCH"
git -C "$sdk/client-sdk-rust" apply "$SOXR_PATCH"
```

Run `tools/linux/livekit/build.sh build "$CACHE" "$WORK"`. This applies the
patch to the Rust SDK in WORK after the clean-cache check and before Cargo
builds `soxr-sys`; the unchanged C++ SDK patch is applied by the script. Cargo
builds `soxr-sys/src` into `libsoxr.a`, which is linked into the FFI library.
Check the build log and `$WORK/sdk/client-sdk-rust/soxr-sys` to confirm that
the patch was applied, and test the modified behavior with the resulting
`deps/lk-sdk-linux/lib/liblivekit_ffi.so`. If also replacing WebRTC, set the
ZIP and `webrtc_sha` as described above before the build. Do not edit the
extracted `$WORK/webrtc` as a substitute: every fresh build unpacks the ZIP
again. Preserve the patch, build log and resulting binaries for comparison.
