#!/usr/bin/env python3
"""Exercise voice-mode selection using the qualification UI on an isolated client."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

p = argparse.ArgumentParser()
p.add_argument('--client', type=Path, required=True)
p.add_argument('--base', type=Path, required=True)
p.add_argument('--pak', type=Path, required=True)
p.add_argument('--profile', choices=('full', 'multiplayer'), default='full')
args = p.parse_args()

with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    (home / 'baseq2').mkdir()
    (home / 'baseq2/pak0.pak').symlink_to(args.pak.resolve(strict=True))
    env = dict(os.environ, HOME=tmp, XDG_RUNTIME_DIR=tmp, XDG_CONFIG_HOME=tmp + '/config',
               XDG_CACHE_HOME=tmp + '/cache', XDG_DATA_HOME=tmp + '/data', XDG_STATE_HOME=tmp + '/state',
               SDL_VIDEODRIVER='offscreen', SDL_AUDIODRIVER='dummy', ALSOFT_DRIVERS='null',
               LIBGL_ALWAYS_SOFTWARE='1', LP_NUM_THREADS='2')
    for key in ('DISPLAY', 'WAYLAND_DISPLAY', 'PULSE_SERVER'):
        env.pop(key, None)
    opts = dict(basedir=args.base, homedir=home, sys_console=1, vid_driver='sdl', vid_geometry='1200x900',
                vid_fullscreen=0, s_enable=0, snd_qualification=1, cl_otx_update_mode=0, vc_enable=0,
                cl_q2prox_menu_profile=args.profile)
    argv = ['stdbuf', '-oL', str(args.client)]
    for key, value in opts.items():
        argv.extend(('+set', key, str(value)))
    log = home / 'client.log'
    with log.open('wb') as output:
        proc = subprocess.Popen([*argv, '+echo', 'MENU_READY'], cwd=home, env=env,
                                stdin=subprocess.PIPE, stdout=output, stderr=output, text=True)
    def text():
        output = log.read_text(errors='replace')
        if proc.poll() is not None:
            raise RuntimeError(f'client exited {proc.returncode}: {output[-2000:]}')
        return output
    def wait_for(predicate):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            if predicate(): return
            time.sleep(.05)
        raise TimeoutError(text()[-2000:])
    count = 0
    def command(cmd):
        global count
        count += 1
        marker = f'MENU_TEST_REPLY_{count}'
        offset = len(text())
        print(f'{cmd}; echo {marker}', file=proc.stdin, flush=True)
        wait_for(lambda: marker in text()[offset:])
        return text()[offset:].split(marker, 1)[0]
    def layout():
        time.sleep(.25)
        return command('_ui_layout_info')
    def click(x, y, scale):
        command(f'_ui_test_click {round(x / scale)} {round(y / scale)}')
        time.sleep(.08)
    errors = []
    try:
        wait_for(lambda: 'MENU_READY' in text())
        assert 'Using SDL video driver: offscreen' in text()
        menu_file = 'q2pro-x-mp.menu2' if args.profile == 'multiplayer' else 'q2pro-x.menu2'
        wait_for(lambda: f'loading standalone menu: q2pro-x/{menu_file}' in text())
        print(f'profile={args.profile} menu={menu_file}', flush=True)
        for invalid, index, expected in (('0x0g', 0, -1), ('invalid', 0, -1), ('1bad', 1, -1),
                                         ('0.5', 0, -1), ('2', 1, -1),
                                         ('0', 0, 0), ('1', 1, 1), ('0', 1, 0), ('1', 0, 1)):
            command(f'set vc_ptt_mode {invalid}; pushmenu q2prox_voice')
            info = layout()
            scale = float(re.search(r'scale=([\d.]+)', info)[1])
            row = re.search(r'rect=(-?\d+),(-?\d+),(\d+),(\d+) name=Transmit mode$', info, re.M)
            if not row: raise AssertionError(info)
            x, y, w, h = map(int, row.groups())
            click(x + w / 2, y + h / 2, scale)
            click(x + w / 2, y + h / 2, scale)
            info = layout()
            choice = re.search(r'UI_CHOICE rect=(-?\d+),(-?\d+),(\d+),(\d+) step=(\d+) rows=(\d+) first=(\d+) selected=(-?\d+) value=(-?\d+) count=(\d+)', info)
            if not choice: raise AssertionError(info)
            bx, by, bw, bh, step, rows, first, selected, current, total = map(int, choice.groups())
            print(f'{invalid}: displayed selection={current}; choose={index}', flush=True)
            if current != expected: errors.append(f'{invalid}: expected selection {expected}, got {current}')
            assert first <= index < first + rows and total == 2
            click(bx + bw / 2, by + 1 + (index - first + 1.5) * step, scale)
            result = command('echo MODE_TEST $vc_ptt_mode')
            print(result.strip(), flush=True)
            if f'MODE_TEST {index}\n' not in result: errors.append(f'{invalid}: selection did not write {index}')
            command('popmenu')
        if errors: raise AssertionError('\n'.join(errors))
        print('VOICE MENU MODE PASS', flush=True)
    finally:
        if proc.poll() is None:
            print('quit', file=proc.stdin, flush=True)
            try: proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdin.close()
