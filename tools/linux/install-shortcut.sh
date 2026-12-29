#!/bin/sh
set -eu

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

[ "$(id -u)" != 0 ] || fail 'Run this script as a regular user, without sudo.'

case $#:${1-} in
    0:|1:--remove) ;;
    *) fail 'Usage: install-shortcut.sh [--remove]' ;;
esac

case ${XDG_DATA_HOME-} in
    /*) applications=$XDG_DATA_HOME/applications ;;
    *) applications=$HOME/.local/share/applications ;;
esac

launcher=$applications/Q2PRO-X.desktop
check_launcher() {
    if [ ! -e "$launcher" ] && [ ! -L "$launcher" ]; then
        return 0
    fi
    if [ -L "$launcher" ] || [ ! -f "$launcher" ] ||
        ! grep -Fxq -- 'X-Q2PRO-X-Installed=true' "$launcher"; then
        fail "Refusing to change $launcher: it is not a shortcut installed by this script."
    fi
}

if [ "${1-}" = --remove ]; then
    check_launcher
    rm -f -- "$launcher"
    exit
fi

script=$(readlink -f -- "$0") || script=
game_dir=${script%/*}
if [ ! -f "$script" ] || [ ! -f "$game_dir/Q2PRO-X.desktop" ]; then
    fail 'Run this script from the game folder: ./install-shortcut.sh'
fi

# glibc's UTF-8 to UTF-8 conversion accepts values above U+10FFFF.
printf '%s' "$game_dir" | iconv -f UTF-8 -t UTF-32 >/dev/null 2>&1 ||
    fail 'The game folder path is not valid UTF-8.'
if printf '%s' "$game_dir" | LC_ALL=C.UTF-8 grep -qz '[[:cntrl:]]'; then
    fail 'The game folder path contains a newline or another control character.'
fi
case $game_dir in
    *=*) fail 'The game folder path contains "=".' ;;
    *%*) fail 'The game folder path contains "%".' ;;
esac

mkdir -p -- "$applications"
temp=$(mktemp -- "$applications/.Q2PRO-X.XXXXXXXX")
trap 'rm -f -- "$temp"' 0
trap 'exit 1' HUP INT TERM

GAME_DIR=$game_dir LC_ALL=C awk '
    function escape_path(path, is_exec,    result, i, c) {
        for (i = 1; i <= length(path); i++) {
            c = substr(path, i, 1)
            # An Exec quoting backslash is doubled at the desktop string layer.
            if (is_exec && index("\\\"`$", c))
                result = result "\\\\"
            if (c == "\\")
                c = "\\\\"
            result = result c
        }
        return result
    }

    /^Exec=/ {
        printf "Exec=\"%s\"\n", escape_path(ENVIRON["GAME_DIR"] "/Q2PRO-X", 1)
        next
    }
    /^Icon=/ {
        printf "Icon=%s\n", escape_path(ENVIRON["GAME_DIR"] "/q2pro-x.png", 0)
        next
    }
    { print }
' "$game_dir/Q2PRO-X.desktop" > "$temp"

check_launcher
mv -fT -- "$temp" "$launcher"
trap - 0 HUP INT TERM

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$applications" ||
        printf '%s\n' 'Warning: update-desktop-database failed.' >&2
fi
