#!/usr/bin/env bash
set -euo pipefail

# The accepted KWin harness appends three engine cvar arguments to its child.
podman_home=$1 podman_runtime=$2
shift 2
runner=("${@:1:$#-9}")
[[ $DISPLAY =~ ^unix/:([0-9]+)$ && -f $XAUTHORITY ]]
number=${BASH_REMATCH[1]}
socket=$XDG_RUNTIME_DIR/X$number
authority=$XDG_RUNTIME_DIR/container.xauth
touch "$authority"
chmod 600 "$authority"
# The X11 client has a different hostname inside Podman.
xauth -f "$XAUTHORITY" nlist | sed 's/^..../ffff/' | xauth -f "$authority" nmerge -
socat "UNIX-LISTEN:$socket,mode=0600,fork" "ABSTRACT-CONNECT:/tmp/.X11-unix/X$number" &
relay_pid=$!
cleanup() {
    kill "$relay_pid" 2>/dev/null || true
    wait "$relay_pid" 2>/dev/null || true
}
trap cleanup EXIT
for ((poll=0; poll<100; poll++)); do
    [[ -S $socket ]] && break
    kill -0 "$relay_pid"
    sleep 0.02
done
test -S "$socket"
env -u XDG_DATA_HOME -u XDG_CONFIG_HOME -u XDG_CACHE_HOME -u XDG_STATE_HOME \
    HOME="$podman_home" XDG_RUNTIME_DIR="$podman_runtime" \
    VOICE_STAND_X11_SOCKET="$socket" VOICE_STAND_X11_AUTH="$authority" "${runner[@]}"
