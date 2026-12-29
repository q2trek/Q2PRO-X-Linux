#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/../../.." && pwd)
cpp_rev=e69c646d355ce41de59c2aade09a70863699d3d2
rust_rev=5b1561be28f669a63ded36d8e3bab24b73471ba4
webrtc_tag=webrtc-7af9351
webrtc_zip=webrtc-linux-x64-release.zip
webrtc_sha=8bf389f03fd8203486eb0a39ad9b36dcd86fd4487fb65640f8a8b903294b617f
rustup_version=1.28.2
rust_version=1.94.1
cmake_version=3.31.5
target=x86_64-unknown-linux-gnu
cmake_dist=cmake-$cmake_version-linux-x86_64
abseil='abseil-cpp-20240116.2'
protobuf='protobuf-25.3'
spdlog='spdlog-1.15.1'

if [[ ${1:-} == packages && $# == 1 ]]; then
    printf '%s\n' \
        'binutils=2.40-2' 'build-essential=12.9' \
        'ca-certificates=20250419~deb12u2' 'clang=1:14.0-55.7~deb12u1' \
        'clang-14=1:14.0.6-12' 'curl=7.88.1-10+deb12u15' \
        'gcc-12=12.2.0-14+deb12u1' 'g++-12=12.2.0-14+deb12u1' \
        'git=1:2.39.5-0+deb12u3' 'libasound2-dev=1.2.8-1+b1' \
        'libclang-dev=1:14.0-55.7~deb12u1' 'libclang-14-dev=1:14.0.6-12' \
        'libdrm-dev=2.4.114-1+b1' 'libgbm-dev=22.3.6-1+deb12u2' \
        'libglib2.0-dev=2.74.6-2+deb12u9' 'libssl-dev=3.0.22-1~deb12u2' \
        'libva-dev=2.17.0-1' 'libx11-dev=2:1.8.4-2+deb12u2' \
        'libxcomposite-dev=1:0.4.5-1' 'libxdamage-dev=1:1.1.6-1' \
        'libxext-dev=2:1.3.4-1+b1' 'libxfixes-dev=1:6.0.0-2' \
        'libxrandr-dev=2:1.5.2-2+b1' 'make=4.3-4.1' \
        'ninja-build=1.11.1-2~deb12u1' 'pkg-config=1.8.1-1' \
        'pkgconf=1.8.1-1' 'pkgconf-bin=1.8.1-1' \
        'protobuf-compiler=3.21.12-3+deb12u1' 'unzip=6.0-28+deb12u1' \
        'xz-utils=5.4.1-1+deb12u2'
    exit
fi

if [[ ${1:-} == fetch && $# == 2 || ${1:-} == build && $# == 3 ]]; then
    mode=$1
else
    printf 'Usage: %s packages | fetch CACHE | build CACHE WORK\n' "$0" >&2
    exit 2
fi

mkdir -p -- "$2"
cache=$(cd -- "$2" && pwd)
export CARGO_HOME="$cache/cargo" RUSTUP_HOME="$cache/rustup"
export RUSTUP_TOOLCHAIN="$rust_version"
export PATH="$CARGO_HOME/bin:$PATH"
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0

download() {
    local file=$1 url=$2
    if [[ ! -f $file ]]; then
        curl --fail --silent --show-error --location --retry 2 -o "$file.part" "$url"
        mv -- "$file.part" "$file"
    fi
}

verify_webrtc() {
    (cd -- "$cache" && printf '%s  %s\n' "$webrtc_sha" "$webrtc_zip" | sha256sum --check)
}

verify_downloads() {
    (cd -- "$cache" && sha256sum --check --strict <<EOF
2984e70515ff60c5e4a41922b5d715a8168a696a89721e3b114e36f453244f72  $cmake_dist.tar.gz
733726b8c3a6d39a4120d7e45ea8b41a434cdacde401cba500f14236c49b39dc  $abseil.tar.gz
d19643d265b978383352b3143f04c0641eea75a75235c111cc01a1350173180e  $protobuf.tar.gz
25c843860f039a1600f232c6eb9e01e6627f7d030a2ae5e232bdd3c9205d26cc  $spdlog.tar.gz
20a06e644b0d9bd2fbdbfd52d42540bdde820ea7df86e92e533c073da0cdd43c  rustup-init
EOF
    )
}

verify_sources() {
    local sdk=$1 cpp_head rust_head submodule tree status
    cpp_head=$(git -C "$sdk" rev-parse HEAD)
    rust_head=$(git -C "$sdk/client-sdk-rust" rev-parse HEAD)
    printf 'C++ SDK %s\nRust SDK %s\n' "$cpp_head" "$rust_head"
    if [[ $cpp_head != "$cpp_rev" || $rust_head != "$rust_rev" ]]; then
        printf 'SDK checkout does not match the pinned revisions.\n' >&2
        return 1
    fi
    for submodule in livekit-protocol/protocol yuv-sys/libyuv; do
        if [[ $(git -C "$sdk/client-sdk-rust/$submodule" rev-parse HEAD) != \
              "$(git -C "$sdk/client-sdk-rust" rev-parse "HEAD:$submodule")" ]]; then
            printf 'Unexpected Rust submodule revision: %s\n' "$submodule" >&2
            return 1
        fi
    done
    for tree in . client-sdk-rust client-sdk-rust/livekit-protocol/protocol \
                client-sdk-rust/yuv-sys/libyuv; do
        status=$(git --no-optional-locks -C "$sdk/$tree" status --porcelain=v1 \
            --ignore-submodules=none --untracked-files=all --ignored=matching)
        if [[ -n $status ]]; then
            printf 'Dirty SDK checkout: %s\n%s\n' "$tree" "$status" >&2
            return 1
        fi
    done
}

if [[ $mode == fetch ]]; then
    cd -- "$cache"
    download "$webrtc_zip" "https://github.com/livekit/rust-sdks/releases/download/$webrtc_tag/$webrtc_zip"
    verify_webrtc

    if [[ ! -d sdk/.git ]]; then
        git init -q sdk
    fi
    if ! git -C sdk cat-file -e "$cpp_rev^{commit}" 2>/dev/null; then
        git -C sdk fetch --depth 1 --no-tags https://github.com/livekit/client-sdk-cpp.git "$cpp_rev"
    fi
    git -C sdk checkout --detach "$cpp_rev"
    git -C sdk submodule update --init --depth 1 -- client-sdk-rust
    git -C sdk/client-sdk-rust submodule update --init --depth 1 -- livekit-protocol/protocol
    # The mirror serves the same gitlink when chromium.googlesource.com fails through the proxy.
    git -C sdk/client-sdk-rust \
        -c url.https://github.com/lemenkov/libyuv.insteadOf=https://chromium.googlesource.com/libyuv/libyuv \
        submodule update --init --depth 1 -- yuv-sys/libyuv
    verify_sources "$cache/sdk"

    download "$cmake_dist.tar.gz" "https://github.com/Kitware/CMake/releases/download/v$cmake_version/$cmake_dist.tar.gz"
    download "$abseil.tar.gz" https://codeload.github.com/abseil/abseil-cpp/tar.gz/refs/tags/20240116.2
    download "$protobuf.tar.gz" https://github.com/protocolbuffers/protobuf/releases/download/v25.3/protobuf-25.3.tar.gz
    download "$spdlog.tar.gz" https://codeload.github.com/gabime/spdlog/tar.gz/refs/tags/v1.15.1
    download rustup-init "https://static.rust-lang.org/rustup/archive/$rustup_version/$target/rustup-init"
    verify_downloads
    chmod +x rustup-init
    ./rustup-init -y --no-modify-path --profile minimal --default-toolchain "$rust_version"
    cargo fetch --manifest-path sdk/client-sdk-rust/Cargo.toml --locked --target "$target"
    exit
fi

build_uid=$(id -u)
printf 'Build UID: %s\n' "$build_uid"
if [[ $build_uid == 0 ]]; then
    printf 'Run the SDK build as a regular user.\n' >&2
    exit 1
fi

verify_webrtc
verify_sources "$cache/sdk"
verify_downloads
[[ $(rustc --version) == "rustc $rust_version "* ]]
mkdir -p -- "$3"
work=$(cd -- "$3" && pwd)
sdk="$work/sdk"
prefix="$repo/deps/lk-sdk-linux"
if [[ -e $sdk || -e $prefix ]]; then
    printf 'Use an empty SDK workspace and install destination.\n' >&2
    exit 1
fi

dependencies="$work/dependencies"
mkdir -- "$dependencies"
for package in "$cmake_dist" "$abseil" "$protobuf" "$spdlog"; do
    tar -xzf "$cache/$package.tar.gz" -C "$dependencies"
done
export PATH="$dependencies/$cmake_dist/bin:$PATH"
[[ $(cmake --version) == "cmake version $cmake_version"$'\n'* ]]

cp -a -- "$cache/sdk" "$sdk"
patch="$repo/third_party/livekit/client-sdk-cpp-q2prox.patch"
git -C "$sdk" apply --check "$patch"
git -C "$sdk" apply "$patch"
git -C "$sdk" apply --reverse --check "$patch"
printf 'Applied %s\n' "${patch#"$repo/"}"
cp -- "$sdk/client-sdk-rust/Cargo.lock" "$work/Cargo.lock"
dpkg-query -W -f='${binary:Package}\t${Version}\n' >"$work/packages.tsv"
{
    rustc --version
    cargo --version
    cmake --version
    gcc --version
    g++ --version
    clang --version
    ninja --version
    pkg-config --version
    protoc --version
    pkg-config --modversion glib-2.0 gobject-2.0 gio-2.0
} | tee "$work/tools.txt"

mkdir -- "$work/webrtc"
unzip -q "$cache/$webrtc_zip" -d "$work/webrtc"
export LK_CUSTOM_WEBRTC="$work/webrtc/linux-x64-release"
test -f "$LK_CUSTOM_WEBRTC/lib/libwebrtc.a"
printf 'Cargo WebRTC: %s %s -> %s\n' "$webrtc_sha" "$webrtc_zip" "$LK_CUSTOM_WEBRTC"
export CARGO_NET_OFFLINE=true CARGO_BUILD_JOBS=6 RAYON_NUM_THREADS=6

# The upstream CMake calls plain cargo build, which would build unrelated workspace members.
cat >"$work/cargo-ffi" <<'EOF'
#!/usr/bin/env bash
exec cargo "$@" --locked --package livekit-ffi -vv
EOF
chmod +x "$work/cargo-ffi"

set -x
cmake -S "$sdk" -B "$work/build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_LIBDIR=lib \
    -DCMAKE_INSTALL_PREFIX="$prefix" -DCARGO_EXECUTABLE="$work/cargo-ffi" \
    -DFETCHCONTENT_FULLY_DISCONNECTED=ON \
    -DFETCHCONTENT_SOURCE_DIR_LIVEKIT_ABSEIL="$dependencies/$abseil" \
    -DFETCHCONTENT_SOURCE_DIR_LIVEKIT_PROTOBUF="$dependencies/$protobuf" \
    -DFETCHCONTENT_SOURCE_DIR_LIVEKIT_SPDLOG="$dependencies/$spdlog"
cmake --build "$work/build" --target livekit --parallel 6
cmake --install "$work/build"
cmp -- "$work/Cargo.lock" "$sdk/client-sdk-rust/Cargo.lock"
test -f "$prefix/lib/liblivekit.so"
test -f "$prefix/lib/liblivekit_ffi.so"
