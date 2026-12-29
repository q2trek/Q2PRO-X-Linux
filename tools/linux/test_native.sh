#!/usr/bin/env bash
# Run from the repository root after meson setup.
set -euo pipefail

if (( $# > 1 )); then
    echo "Usage: $0 [build-directory]" >&2
    exit 2
fi
build=${1:-build-linux}
ninja -C "$build" -j6 gamex86_64.so
scratch=$(mktemp -d -- "$build/native-tests.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT

common=(-UNDEBUG -Iinc)
strict=("${common[@]}" -Wall -Wextra -Werror)
sections=(-ffunction-sections -fdata-sections)
sdl_flags=$(pkg-config --cflags --libs sdl2)
read -r -a sdl <<< "$sdl_flags"
cc -std=c11 "${common[@]}" "${sections[@]}" -DHAVE_CONFIG_H -D_GNU_SOURCE \
    -DUSE_CLIENT=1 -DUSE_REF=1 -I"$build" -Isrc/unix/video tests/test_sdl_keypad.c \
    -Wl,--gc-sections "${sdl[@]}" -o "$scratch/keypad"
"$scratch/keypad"
echo "SDL keypad: PASS"

cc -std=c11 "${strict[@]}" -D_GNU_SOURCE -Wl,--wrap=fopen,--wrap=sched_getaffinity \
    tests/test_unix_cpu_topology.c src/common/q2prox_cpu_topology.c -o "$scratch/cpu"
"$scratch/cpu"

system=(-std=gnu11 -DUSE_CLIENT=1 -DUSE_LITTLE_ENDIAN=1)
cc "${system[@]}" "${common[@]}" "${sections[@]}" -D_GNU_SOURCE -Dmain=q2prox_main \
    -DDATADIR='"."' -DHOMEDIR='""' -DLIBDIR='"."' -c src/unix/system.c -o "$scratch/system.o"
for test in locale elf_probe; do
    cc "${system[@]}" "${strict[@]}" "tests/test_unix_$test.c" "$scratch/system.o" \
        -Wl,--gc-sections -o "$scratch/$test"
done
"$scratch/locale"
"$scratch/elf_probe" "$build/gamex86_64.so" "$scratch"

test_features() {
    echo "Testing $*"
    cc -std=c11 "${strict[@]}" -DQ2PROX_FEATURE_TEST "$@" tests/test_q2prox_feature.c \
        src/client/q2prox_feature.c -o "$scratch/features"
    "$scratch/features"
}
test_features -DUSE_VOICECHAT=0 -DUSE_OTX_LOCAL=0 -DUSE_AVCODEC=0
test_features -D_WIN32 -DUSE_VOICECHAT=1 -DUSE_OTX_LOCAL=1 -DUSE_AVCODEC=1
test_features -DUSE_VOICECHAT=1
test_features -DUSE_OTX_LOCAL=1
test_features -DUSE_AVCODEC=1
