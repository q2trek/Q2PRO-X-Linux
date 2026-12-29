#!/bin/bash
set -euo pipefail

if [[ $# != 5 ]]; then
    echo "Usage: $0 DEBIAN_RUNTIME_IMAGE STAGE1_LAYOUT PAK0 FFMPEG_ROOT WORK_DIR" >&2
    exit 2
fi
if [[ $(id -u) == 0 ]]; then
    echo "Run the music stand as a regular user." >&2
    exit 2
fi
repo=$(cd -- "$(dirname -- "$0")/../../.." && pwd -P)
image=$1 stage1=$(realpath -e -- "$2") pak0=$(realpath -e -- "$3")
if [[ ! -d $stage1/baseq2 || -L $stage1/baseq2 ]]; then
    echo 'STAGE1_LAYOUT/baseq2 must be a directory without a symlink.' >&2
    exit 2
fi
if [[ ! -f $stage1/Q2PRO-X || -L $stage1/Q2PRO-X ]]; then
    echo 'STAGE1_LAYOUT/Q2PRO-X must be a regular file without a symlink.' >&2
    exit 2
fi
if [[ -f $stage1/baseq2/pak0.pak && ! -L $stage1/baseq2/pak0.pak ]]; then
    echo 'STAGE1_LAYOUT must omit pak0.pak or reference it by symlink.' >&2
    exit 2
fi
ffmpeg=$(realpath -e -- "$4")
work=$(mktemp -d "$(realpath -e -- "$5")/music.XXXXXXXX")
music=$repo/build-music
release=$repo/build-release
libs=(libavcodec.so.62 libavformat.so.62 libavutil.so.60 libswresample.so.6 libswscale.so.9)
printf 'Evidence: %s\n' "$work"

needed() {
    readelf -dW "$1" | awk '/\(NEEDED\)/ {gsub(/[][]/, "", $NF); print $NF}' | sort
}
search_path() {
    readelf -dW "$1" | awk '/\((RPATH|RUNPATH)\)/ {print $2, $NF}'
}

# Verify the configured linker inputs as well as the resulting ELF metadata.
check_build() {
    grep -F 'online music: using portable FFmpeg root /ffmpeg (libavcodec major 62)' \
        "$music/meson-logs/meson-log.txt" &&
    ninja -C "$music" -t commands Q2PRO-X | tail -1 > "$work/link-command.txt" &&
    grep -Fq -- '-L/ffmpeg/lib' "$work/link-command.txt" &&
    [[ $(search_path "$music/Q2PRO-X") == "(RUNPATH) [\$ORIGIN/lib]" ]] &&
    [[ -z $(search_path "$release/Q2PRO-X") ]] &&
    needed "$stage1/Q2PRO-X" > "$work/stage1-needed.txt" &&
    needed "$release/Q2PRO-X" > "$work/release-needed.txt" &&
    diff -u "$work/stage1-needed.txt" "$work/release-needed.txt" || return 1
    needed "$music/Q2PRO-X" > "$work/music-needed.txt" || return 1
    needed "$music/q2proded" > "$work/dedicated-needed.txt" || return 1
    needed "$music/gamex86_64.so" > "$work/game-needed.txt" || return 1
    for lib in "${libs[@]}"; do
        local name=${lib#lib}
        grep -Fwq -- "-l${name%%.so.*}" "$work/link-command.txt" || return 1
        grep -Fx "$lib" "$work/music-needed.txt" || return 1
        if grep -Fqx "$lib" "$work/dedicated-needed.txt" || grep -Fqx "$lib" "$work/game-needed.txt"; then
            return 1
        fi
    done
}
if ! check_build; then
    echo '4.1 FAIL: see ELF and linker evidence' >&2
    exit 1
fi
echo '4.1 PASS'

# The runtime receives only private layouts and the fixture, never build trees.
cp -a --reflink=auto "$stage1" "$work/control"
chmod -R u+w "$work/control"
ln -sfn /pak0.pak "$work/control/baseq2/pak0.pak"
cp -a --reflink=auto "$work/control" "$work/incoming"
mv "$work/incoming" "$work/relocated"
cp "$music/Q2PRO-X" "$work/relocated/Q2PRO-X"
cp "$release/Q2PRO-X" "$work/Q2PRO-X-release"
mkdir "$work/relocated/lib"
for lib in "${libs[@]}"; do
    cp -L "$ffmpeg/lib/$lib" "$work/relocated/lib/$lib"
done
(cd "$work/relocated/lib" && sha256sum "${libs[@]}") | tee "$work/library-sha256.txt"

run_stand() {
    podman run --rm --pull=never --timeout 180 --network none --http-proxy=false \
        --add-host promodj.com:127.0.0.1 --userns=keep-id --user "$(id -u):$(id -g)" \
        -v "$work:/work" -v "$pak0:/pak0.pak:ro" \
        -v "$repo/tools/linux/ffmpeg/test_music.py:/test_music.py:ro" \
        -v "$repo/tools/linux/tone_check.py:/tone_check.py:ro" \
        --workdir /work "$1" env -i PATH=/usr/bin:/bin LANG=C.UTF-8 \
        SDL_VIDEODRIVER=offscreen SDL_AUDIODRIVER=dummy ALSOFT_DRIVERS=null \
        LIBGL_ALWAYS_SOFTWARE=1 LP_NUM_THREADS=2 \
        python3 -u /test_music.py "$2"
}

# Keep the clean loader test distinct from the test with a system copy in ld.so.cache.
mkdir "$work/collision-image"
cp "$work/relocated/lib/libavutil.so.60" "$work/collision-image/"
podman build --rm --pull=never --network none --http-proxy=false --build-arg "BASE=$image" \
    --iidfile "$work/collision.iid" -f - "$work/collision-image" > "$work/collision-build.log" 2>&1 <<'EOF'
ARG BASE
FROM ${BASE}
COPY libavutil.so.60 /usr/local/lib/
RUN ldconfig
EOF
collision=$(cat "$work/collision.iid")

status=0
run_stand "$image" clean 2>&1 | tee "$work/clean.log" || status=1
run_stand "$collision" collision 2>&1 | tee "$work/collision.log" || status=1
if grep -Fxq '4.2 clean PASS' "$work/clean.log" && grep -Fxq '4.2 collision PASS' "$work/collision.log"; then
    echo '4.2 PASS (clean and collision)'
else
    echo '4.2 FAIL'
fi
exit "$status"
