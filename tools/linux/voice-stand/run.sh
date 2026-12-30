#!/usr/bin/env bash
set -euo pipefail

stand=$(cd -- "$(dirname -- "$0")" && pwd)
usage() {
    echo "Usage: $0 smoke IMAGE EMPTY_OUTPUT" >&2
    echo "       $0 {suite|failures|cancel|devices|fixture} IMAGE EMPTY_OUTPUT RESOURCES PAK0 STAGE1_BINARIES VOICE_LAYOUT" >&2
    echo "       $0 availability IMAGE EMPTY_OUTPUT RESOURCES PAK0 STAGE1_BINARIES VOICE_LAYOUT NO_VOICE_LAYOUT" >&2
    exit 2
}

case ${1:-}:$# in
    smoke:3|suite:7|failures:7|cancel:7|devices:7|fixture:7|availability:8) ;;
    *) usage ;;
esac
mode=$1 image=$2 output=$(realpath -- "$3")
test "$(id -u)" -ne 0
test -d "$output" && test -z "$(ls -A -- "$output")"
mounts=()
if [[ $mode != smoke ]]; then
    mounts=(
        -v "$(realpath -- "$4"):/resources:ro"
        -v "$(realpath -- "$5"):/assets/pak0.pak:ro"
        -v "$(realpath -- "$7"):/candidate:ro"
    )
    for file in Q2PRO-X q2proded gamex86_64.so; do
        artifact=$(realpath -e -- "$6/$file")
        test -f "$artifact"
        mounts+=(-v "$artifact:/stage1/$file:ro")
    done
    if [[ -d $6/lib ]]; then
        mounts+=(-v "$(realpath -e -- "$6/lib"):/stage1/lib:ro")
    fi
fi
if [[ $mode == availability ]]; then
    mounts+=(-v "$(realpath -- "$8"):/no-voice:ro")
fi
if [[ $mode == fixture && -n ${VOICE_STAND_X11_SOCKET:-} ]]; then
    x11=$(realpath -- "$VOICE_STAND_X11_SOCKET")
    test -S "$x11"
    [[ ${x11##*/} =~ ^X[0-9]+$ ]]
    mounts+=(
        -v "$x11:/tmp/.X11-unix/${x11##*/}:ro"
        -v "$(realpath -- "${VOICE_STAND_X11_AUTH:?}"):/xauth:ro"
        -e "DISPLAY=:${x11##*X}" -e XAUTHORITY=/xauth -e SDL_VIDEODRIVER=x11
    )
fi

name="q2px-voice-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
network=none
server=
cleanup() {
    podman rm -f "$name" >/dev/null 2>&1 || true
    if [[ -n $server ]]; then
        podman rm -f "$server" >/dev/null 2>&1 || true
        podman network rm "$network" >/dev/null
    fi
}
trap cleanup EXIT

container=(--rm --http-proxy=false --pull=never --userns=keep-id --user "$(id -u):$(id -g)")
if [[ $mode == suite || $mode == failures || $mode == cancel || $mode == devices || $mode == availability ]]; then
    podman network create --internal --disable-dns "$name" >/dev/null
    network=$name
    server="$name-livekit"
    podman run "${container[@]}" --detach --name "$server" --network="$network" \
        -v "$stand:/stand:ro" -v "$output:/work" "$image" bash -ec '
            cat /proc/net/route > /work/livekit.routes
            set -- $(hostname -I)
            test "$#" -eq 1
            exec livekit-server --config /stand/livekit.yaml --bind "$1" --node-ip "$1" >/work/livekit.log 2>&1
        ' >"$output/livekit.id"
    relay=$(podman inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$server")
    mounts+=(-e "VOICE_STAND_RELAY_IP=${relay:?LiveKit container has no IP address}")
    podman network inspect "$network" >"$output/network.inspect"
fi

podman create "${container[@]}" --name "$name" --network="$network" \
    -v "$stand:/stand:ro" -v "$stand/../tone_check.py:/tone_check.py:ro" -e PYTHONPATH=/ \
    -v "$output:/work" "${mounts[@]}" -w /work "$image" \
    python3 -B /stand/stand.py "$mode" >"$output/container.id"
podman inspect --format 'network={{.HostConfig.NetworkMode}} mounts={{json .Mounts}}' "$name" \
    >"$output/container.inspect"
podman start --attach "$name"
