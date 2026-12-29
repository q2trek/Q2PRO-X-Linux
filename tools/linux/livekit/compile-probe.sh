#!/usr/bin/env bash
set -euo pipefail

printf 'Probe build UID: %s\n' "$(id -u)"
test "$(id -u)" -ne 0
cd /repo
sdk=deps/lk-sdk-linux
test ! -e /test/relocated
mkdir /test/before-move
mkdir /test/before-move/lib
cc -std=c17 -O2 -Wall -Wextra -Werror -Isrc/client \
    -c tools/linux/livekit/probe.c -o /test/probe.o
c++ -std=c++17 -O2 -pthread -I"$sdk/include" \
    -c src/client/voicechat_lk.cpp -o /test/voicechat_lk.o
c++ -pthread /test/probe.o /test/voicechat_lk.o -L"$sdk/lib" \
    -Wl,-rpath,'$ORIGIN/lib' -Wl,-rpath-link,"$sdk/lib" \
    -llivekit -o /test/before-move/probe
cp "$sdk/lib/liblivekit.so" "$sdk/lib/liblivekit_ffi.so" /test/before-move/lib/
mv /test/before-move /test/relocated
readelf -dW /test/relocated/probe
