#!/usr/bin/env python3
"""Run with a Linux debug Q2PRO-X binary and GDB. No game assets required."""
import os
from pathlib import Path
from struct import pack
import subprocess
import sys
import tempfile


def packet(data):
    return pack('<H', len(data)) + data


def player(slot, pm_type, stats):
    bits = sum(1 << stat for stat in stats)
    return pack('<BHBI', slot, 0x4001, pm_type, bits) + b''.join(
        pack('<h', stats[stat]) for stat in sorted(stats))


def recording():
    # MVD 2010, no dummy, old configstring limits.
    header = pack('<BIHI', 4, 37, 2010, 1) + b'opentdm\0\xff\xff'
    header += pack('<H', 30) + b'5\0' + pack('<H', 33) + b'maps/base1.bsp\0'
    header += pack('<H', 545) + b'a_rockets\0' + pack('<H', 546) + b'w_blaster\0'
    header += pack('<H', 547) + b'w_shotgun\0' + pack('<H', 548) + b'a_shells\0'
    header += pack('<H', 549) + b'w_rlauncher\0' + pack('<H', 1057) + b'Shells\0'
    header += pack('<H', 1574) + b'Warmup\0'
    header += pack('<H', 1312) + b'Alice\\male/grunt\0' + pack('<H', 2080)
    # Legacy OpenTDM reports ammo in stat 17 and the clock in 31.
    shells = {17: 1, 26: 1574, 31: 1572}
    players = (player(0, 0, {**shells, 1: 100, 2: 1, 3: 50, 6: 3, 11: 5, 18: 10, 21: 50}) +
               player(1, 1, shells) +                        # PM_SPECTATOR
               player(2, 0, {**shells, 16: 1824}) +          # chase spectator
               player(3, 2, shells) +                        # PM_DEAD
               player(4, 0, {17: 1, 22: 1572, 26: 1574}))   # spectator with newer stats
    data = b'MVD2' + packet(header + b'\0' + players + b'\xff\0\0')
    for frame in range(2, 45):
        msg = b'\x06\0'  # mvd_frame, no portals
        if frame == 4:
            msg += player(0, 0, {17: 4, 19: 5})  # no pickup messages, launcher still active
        if frame == 5:
            msg = pack('<BH', 5, 1574) + b'Countdown\0' + msg
            msg += player(0, 0, {19: 0})
        if frame == 6:
            msg += player(0, 0, {8: 1057})  # unchanged weapon HUD must not undo the pickup
        if frame == 7:
            msg += player(0, 0, {2: 4, 3: 13, 8: 0, 11: 3, 17: 14})  # direct ammo wins
        if frame == 8:
            msg += player(0, 0, {2: 1, 3: 50, 11: 5})  # old shells value is now stale
        if frame == 12:
            msg = pack('<BH', 5, 1574) + b'Match\0' + msg
            msg += player(0, 0, {2: 0, 3: 0, 6: 0, 11: 2, 14: 1, 17: 0})  # fresh spawn
        if frame == 22:
            msg += player(0, 0, {14: 2})
        msg += b'\xff\0\0'
        if frame in (5, 21):
            layout = b'\x04string "Alice %d"\0' % (0 if frame == 5 else 2)
            msg += bytes([8, len(layout), 0]) + layout  # mvd_unicast, svc_layout
        data += packet(msg)
    return data + b'\0\0'


# demo_update sees the last completed frame both before a linear read and after a seek.
PROBE = r'''
set disable-randomization off
break demo_update
commands
silent
set $m = gtv->mvd
if $m->framenum == 1
    set $i = 0
    while $i < $m->maxclients
        printf "FOLLOW %d %d\n", $i, (int)MVD_CanFollow($m, $m->players + $i)
        set $i = $i + 1
    end
end
@LOADOUT@
printf "MVD %d %d %d [%s]\n", $m->demoseeking, $m->framenum, $m->players[0].ps.stats[14], $m->layout
continue
end
run
'''

with tempfile.TemporaryDirectory() as home:
    demos = Path(home, 'baseq2/demos')
    demos.mkdir(parents=True)
    (demos / 'seek.mvd2').write_bytes(recording())
    probe = Path(home, 'probe.gdb')
    dedicated = Path(sys.argv[1]).name == 'q2proded'
    ammo = r'''
set $k = &$m->players[0].loadout
printf "AMMO %d %d %d %d %d\n", $m->demoseeking, $m->framenum, $k->owned[1], $k->ammo[0], $k->ammo[3]
printf "HAND %d %d %d %d %d\n", $m->framenum, $k->ammo[2], $k->owned[5], $k->acquired[5] != 0, $k->ammo[1]
'''
    probe.write_text(PROBE.replace('@LOADOUT@', '' if dedicated else ammo))
    command = ['gdb', '-nx', '-batch', '-x', probe, '--args', Path(sys.argv[1]).resolve(),
               '+set', 'dedicated', '1', '+set', 'basedir', home, '+set', 'homedir', home,
               '+set', 'libdir', home, '+set', 'net_ip', '127.0.0.1', '+set', 'net_enable_ipv6', '0',
               '+set', 'net_port', '0', '+set', 'sv_public', '0', '+set', 'mvd_snaps', '1', '+mvdplay', 'seek',
               '+wait', '30', '+mvdseek', '2.2', '+mvdseek', '1.2', '+quit']
    log = subprocess.check_output(command, cwd=home, env={'HOME': home, 'PATH': os.defpath},
                                  text=True, timeout=20)
    print(log)
    assert 'exited normally' in log
    for slot, follow in enumerate((1, 0, 0, 1, 0)):
        expected = f'FOLLOW {slot} {follow}'
        assert expected in log.splitlines(), expected
    rows = [line for line in log.splitlines() if line.startswith('MVD ')]
    # At frame 12 the old layout must yield to STAT_FRAGS. At 22 it preceded the frag by one frame.
    for state in ('12 1 []', '22 2 [string "Alice 2"]'):
        for seek in (0, 1):
            expected = f'MVD {seek} {state}'
            assert expected in rows, expected
    if not dedicated:
        # Linear/seek, frame, shotgun ownership, shells, rockets.
        for state in ('0 1 1 -1 50', '0 4 1 4 50', '0 6 1 14 50', '0 7 1 13 50',
                      '0 11 1 13 50', '0 12 0 0 0', '1 12 0 0 0'):
            assert 'AMMO ' + state in log.splitlines(), state
        # Frame, grenades, hand grenade slot, acquisition, unchanged bullets in the same HUD update.
        for state in ('1 -1 0 0 -1', '4 5 1 1 10', '5 0 0 0 10'):
            assert 'HAND ' + state in log.splitlines(), state
