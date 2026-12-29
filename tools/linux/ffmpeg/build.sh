#!/bin/sh
set -eu

version=8.1.1
sha256=b6863adde98898f42602017462871b5f6333e65aec803fdd7a6308639c52edf3
archive_name=ffmpeg-$version.tar.xz

case "$#:${1-}" in
    2:download|2:build) ;;
    *)
        echo "Usage: $0 {download|build} CACHE_DIR" >&2
        exit 2
        ;;
esac

verify_archive() {
    (cd "$2" && printf '%s  %s\n' "$sha256" "$1" | sha256sum --check --strict)
}

case "$1" in
    download)
        mkdir -p -- "$2"
        cache=$(cd -- "$2" && pwd -P)
        if [ -f "$cache/$archive_name" ]; then
            verify_archive "$archive_name" "$cache"
            exit
        fi

        part=$(mktemp "$cache/$archive_name.XXXXXXXX")
        trap 'rm -f -- "$part"' EXIT
        curl --fail --location --silent --show-error \
            --output "$part" "https://ffmpeg.org/releases/$archive_name"
        verify_archive "${part##*/}" "$cache"
        mv -- "$part" "$cache/$archive_name"
        ;;
    build)
        cache=$(cd -- "$2" && pwd -P)
        verify_archive "$archive_name" "$cache"

        mkdir build-ffmpeg
        prefix=$(cd build-ffmpeg && pwd -P)
        mkdir "$prefix/tmp"
        export TMPDIR="$prefix/tmp"
        tar --no-same-owner -xJf "$cache/$archive_name" -C "$prefix"
        cd "$prefix/ffmpeg-$version"

        id -u
        # FFmpeg expands the linker flags twice in make before passing them to the shell.
        # shellcheck disable=SC2016
        LDSOFLAGS='-Wl,--enable-new-dtags,-rpath,\$$$$ORIGIN' \
            ./configure --prefix="$prefix" \
            --enable-shared --disable-static --disable-programs --disable-doc \
            --disable-autodetect --disable-avdevice --disable-avfilter
        make -j6
        make install
        ;;
esac
