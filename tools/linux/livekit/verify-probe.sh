#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

printf 'Probe UID: %s\n' "$(id -u)"
test "$(id -u)" -ne 0
[[ ! -e /repo && ! -e /work && ! -e /cache ]]
[[ ! -v LD_LIBRARY_PATH && ! -v HTTP_PROXY && ! -v HTTPS_PROXY && ! -v http_proxy && ! -v https_proxy ]]

ldd_status=0
ldd_output=$(ldd -r /moved/probe 2>&1) || ldd_status=$?
printf '%s\nldd -r exit=%s\n' "$ldd_output" "$ldd_status"
[[ $ldd_status == 0 ]]
if grep -E 'not found|undefined symbol' <<< "$ldd_output"; then exit 1; fi
grep -Eq 'liblivekit\.so => /moved/lib/liblivekit\.so ' <<< "$ldd_output"
grep -Eq 'liblivekit_ffi\.so => /moved/lib/liblivekit_ffi\.so ' <<< "$ldd_output"

probe_status=0
probe_output=$({ time -p timeout --kill-after=1s 15s /moved/probe; } 2>&1) || probe_status=$?
printf '%s\nprobe exit=%s\n' "$probe_output" "$probe_status"
[[ $probe_status == 0 ]]
grep -Fxq 'Q2PRO-X Voice: LiveKit adapter initialized (real media).' <<< "$probe_output"
grep -Eq ' /moved/lib/liblivekit\.so$' <<< "$probe_output"
grep -Eq ' /moved/lib/liblivekit_ffi\.so$' <<< "$probe_output"
grep -Fxq 'PASS' <<< "$probe_output"
if grep -F 'skipping SDK dispose' <<< "$probe_output"; then exit 1; fi
