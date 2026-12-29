#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

if [[ $# != 1 || ! $1 =~ ^[1-9][0-9]*$ || ! ${DISPLAY:-} ]]; then
    printf 'Укажите PID клиента Q2PRO-X в текущем сеансе X11.\n' >&2
    exit 2
fi

windows=$(xdotool search --all --pid "$1" --name '^Q2PRO-X') || {
    printf 'Окно Q2PRO-X для PID %s не найдено.\n' "$1" >&2
    exit 1
}
if [[ ! $windows =~ ^[0-9]+$ ]]; then
    printf 'Для PID %s найдено несколько окон Q2PRO-X.\n' "$1" >&2
    exit 1
fi

printf '\n%s  PID=%s DISPLAY=%s\n' "$(date -Is)" "$1" "$DISPLAY"
xwininfo -id "$windows" -stats
xprop -id "$windows" WM_STATE _NET_WM_STATE
xrandr --listmonitors
