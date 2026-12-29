#!/usr/bin/env python3
"""Run the isolated Debian 12 music checks from test_music.sh."""

import contextlib
import ctypes
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import wave


ROOT = Path('/work')
GAME = ROOT / 'relocated'
LIBS = {p.name: str(p) for p in (GAME / 'lib').glob('*.so.*')}
VERSIONS = {
    'libavcodec.so.62': (62, 28, 101),
    'libavformat.so.62': (62, 12, 101),
    'libavutil.so.60': (60, 26, 101),
    'libswresample.so.6': (6, 3, 101),
    'libswscale.so.9': (9, 5, 101),
}
FFMPEG = re.compile(r'^lib(?:avcodec|avformat|avutil|swresample|swscale)\.so\.')
STATUS = re.compile(r'(?m)^stream=(\w+)\nposition_ms=(\d+) duration_ms=-?\d+  refused batches (\d+)$')


def command(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT, timeout=15)


def until(condition, deadline, description):
    while time.monotonic() < deadline:
        value = condition()
        if value and time.monotonic() <= deadline:
            return value
        time.sleep(0.03)
    raise TimeoutError(description)


class Client:
    def __init__(self, process, log, inbox):
        self.process = process
        self.log = log
        self.inbox = inbox
        self.sequence = 0

    def text(self):
        return self.log.read_text(errors='replace')

    def send(self, cmds):
        assert self.process.poll() is None, (self.log.name, self.process.returncode)
        slot = self.inbox / f'b4-{self.sequence}.cfg'
        self.sequence += 1
        next_slot = self.inbox / f'b4-{self.sequence}.cfg'
        next_slot.write_text('// waiting\n')
        pending = slot.with_suffix('.tmp')
        pending.write_text(f'alias b4_pull "exec {next_slot.name}"\n{cmds}\n')
        pending.replace(slot)

    def query(self, cmds, deadline=None):
        marker = f'B4_REPLY_{self.sequence + 1}'
        offset = len(self.text())
        self.send(f'{cmds}\necho {marker}')
        if deadline is None:
            deadline = time.monotonic() + 10
        def reply():
            output, separator, _ = ('\n' + self.text()[offset:]).partition(f'\n{marker}\n')
            return (output,) if separator else None

        return until(reply, deadline, f'console response to {cmds!r}')[0]

    def states(self, expected, deadline, previous=()):
        seen = list(previous)
        while time.monotonic() < deadline:
            output = self.query('music_online_info', deadline)
            match = STATUS.search(output)
            assert match, output
            state, position, refused = match.groups()
            seen.append(state)
            if state == expected:
                print(f'{self.log.stem}: stream={state} position_ms={position} refused batches {refused}')
                return int(position), int(refused), seen
            assert state != 'error', (self.log.name, expected, seen)
            time.sleep(0.08)
        raise TimeoutError(f'{self.log.name}: expected {expected}, observed {seen}')

    def quit(self):
        started = time.monotonic()
        self.send('quit')
        assert self.process.wait(timeout=10) == 0, self.log.name
        elapsed = time.monotonic() - started
        assert elapsed <= 10, elapsed
        print(f'{self.log.stem}: quit=0 ({elapsed:.3f}s)')


@contextlib.contextmanager
def client(name, layout=GAME, sound='null', fixture=None, binary='Q2PRO-X', control=False):
    run = ROOT / name
    run.mkdir(mode=0o700)
    for subdir in ('home', 'settings', 'runtime'):
        (run / subdir).mkdir(mode=0o700)
    env = dict(os.environ, HOME=str(run / 'home'), XDG_RUNTIME_DIR=str(run / 'runtime'),
               ALSOFT_DRIVERS='null' if sound == 'off' else sound)
    if sound == 'wave':
        config = run / 'wave.ini'
        config.write_text(f'[wave]\nfile = {run / "recording.wav"}\n')
        env['ALSOFT_CONF'] = str(config)
    args = [str(layout / binary), '+set', 'sys_console', '1',
            '+set', 'vid_driver', 'sdl', '+set', 'vid_fullscreen', '0',
            '+set', 'vid_geometry', '640x480', '+set', 'sys_exitonerror', '1',
            '+set', 's_enable', '0' if sound == 'off' else '2',
            '+set', 'homedir', str(run / 'settings'), '+set', 'q2prox_config_readonly', '1',
            '+set', 'cl_q2prox_startup_intro', '0',
            '+set', 'cl_music_online_console_status', '1', '+set', 'cl_music_online_debug', '1']
    if fixture:
        args += ['+set', 'snd_qualification', '1', '+set', 'snd_hf1_online_file', str(fixture)]
    inbox = run / 'settings' / 'baseq2'
    if control:
        args += ['+echo', 'B4_STAGE1_CONTROL', '+quit']
    else:
        # Stage 1's NetAutoPort_Init can close stdin during initialization.
        inbox.mkdir()
        (inbox / 'b4-0.cfg').write_text('// waiting\n')
        (inbox / 'b4-pump.cfg').write_text('alias b4_pull "exec b4-0.cfg"\n'
                                          'alias b4_pump "b4_pull; wait 4; b4_pump"\n'
                                          'b4_pump\n')
        args += ['+echo', 'B4_READY', '+exec', 'b4-pump.cfg']
    log = ROOT / f'{name}.log'
    with log.open('wb') as output, subprocess.Popen(args, cwd=layout, env=env,
                                                    stdin=subprocess.DEVNULL, stdout=output,
                                                    stderr=subprocess.STDOUT) as process:
        try:
            game = Client(process, log, inbox)
            if control:
                assert process.wait(timeout=30) == 0, (name, process.returncode)
                assert 'B4_STAGE1_CONTROL' in game.text().splitlines(), name
                print(f'{name}: +echo B4_STAGE1_CONTROL +quit exited 0')
            else:
                until(lambda: process.poll() is not None or '\nB4_READY\n' in game.text(),
                      time.monotonic() + 30, f'{name}: startup marker missing')
                assert process.poll() is None, (name, process.returncode)
            assert 'Using SDL video driver: offscreen' in game.text(), name
            print(f'{name}: SDL video driver=offscreen')
            if sound != 'off':
                assert 'OpenAL initialized.' in game.text(), name
            yield game
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def control(mode):
    with client(f'control-{mode}', ROOT / 'control', sound='off', control=True):
        pass


def loader(mode):
    packages = command('dpkg-query', '-W', '-f', '${Package}\n')
    assert not re.search(r'(?m)^(?:ffmpeg|lib(?:avcodec|avformat|avutil|swresample|swscale)\d*)$', packages)
    if mode == 'collision':
        cache = command('/sbin/ldconfig', '-p')
        assert '/usr/local/lib/libavutil.so.60' in cache, cache
        with client('collision-runtime', sound='off') as game:
            maps = Path(f'/proc/{game.process.pid}/maps').read_text()
            (ROOT / 'collision-maps.txt').write_text(maps)
            paths = {parts[-1] for line in maps.splitlines() if (parts := line.split())
                     and FFMPEG.match(Path(parts[-1]).name)}
            assert paths == set(LIBS.values()), paths
            game.quit()
        return
    cache = command('/sbin/ldconfig', '-p')
    assert not re.search(r'(?m)^\s+lib(?:avcodec|avformat|avutil|swresample|swscale)\.so\.', cache)
    assert LIBS.keys() == VERSIONS.keys(), LIBS
    for elf in [GAME / 'Q2PRO-X', *LIBS.values()]:
        output = command('ldd', '-r', str(elf))
        (ROOT / f'ldd-{Path(elf).name}.log').write_text(output)
        assert 'not found' not in output and 'undefined symbol' not in output, output
        resolved = {}
        for line in output.splitlines():
            fields = line.split()
            if fields and FFMPEG.match(fields[0]):
                resolved[fields[0]] = fields[2]
        assert all(LIBS.get(soname) == path for soname, path in resolved.items()), resolved
        if elf == GAME / 'Q2PRO-X':
            assert resolved == LIBS, resolved
    for soname, expected in VERSIONS.items():
        version = getattr(ctypes.CDLL(LIBS[soname]), soname[3:].split('.')[0] + '_version')
        version.argtypes = ()
        version.restype = ctypes.c_uint
        packed = version()
        observed = (packed >> 16, (packed >> 8) & 255, packed & 255)
        assert observed == expected, (soname, observed, expected)
        print(f'{soname} {".".join(map(str, observed))} => {LIBS[soname]}')


def pcm(path, seconds, amplitude=16000, tail_ms=0):
    rate = 48000
    frame = b''.join(struct.pack('<h', round(amplitude * math.sin(2 * math.pi * i / 48)))
                     for i in range(48))
    with wave.open(str(path), 'wb') as wav:
        wav.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        wav.writeframes(frame * (1000 * seconds - tail_ms))
        if tail_ms:
            marker = b''.join(struct.pack('<h', round(amplitude * math.sin(2 * math.pi * i / 16)))
                              for i in range(48))
            wav.writeframes(marker * tail_ms)


def mp3(seconds):
    wav = ROOT / f'tone-{seconds}.wav'
    path = wav.with_suffix('.mp3')
    pcm(wav, seconds)
    command('lame', '--silent', '-b', '128', str(wav), str(path))
    return path


class TrackServer(HTTPServer):
    def __init__(self, full, short):
        super().__init__(('127.0.0.1', 0), TrackHandler)
        self.origin = f'http://promodj.com:{self.server_port}'
        self.requests = []
        self.responses = []
        self.tracks = {
            '1': (200, len(full), full),
            '2': (200, len(full), full),
            '3': (200, 65536, os.urandom(65536)),
            '4': (200, len(full), full[:len(full) // 2]),
            '5': (200, len(short), short),
            '6': (404, 0, b''),
        }

    @staticmethod
    def audio(track):
        return f'/download/{track}/tone.mp3'

    @staticmethod
    def page(track):
        return f'/test/tracks/{track}/tone'

    def receipt(self, path, start):
        return until(lambda: next((record for record in self.responses[start:]
                                  if record['path'] == path), None),
                     time.monotonic() + 10, f'no completed response for {path}')


class TrackHandler(BaseHTTPRequestHandler):
    def parse_request(self):
        if not super().parse_request():
            return False
        record = dict(method=self.command, path=self.path)
        self.server.requests.append(record)
        with (ROOT / 'http-requests.jsonl').open('a') as log:
            print(json.dumps(record), file=log)
        return True

    def do_GET(self):
        parts = self.path.split('/')
        if len(parts) not in (4, 5):
            self.send_error(404)
            return
        track = parts[-2]
        if track in self.server.tracks and self.path == self.server.page(track):
            body = (f'<meta property="og:title" content="Fixture - Tone">'
                    f'<a href="{self.server.origin}{self.server.audio(track)}">download</a>').encode()
            code, length, content_type = 200, len(body), 'text/html'
        elif track in self.server.tracks and self.path == self.server.audio(track):
            code, length, body = self.server.tracks[track]
            content_type = 'audio/mpeg'
        else:
            self.send_error(404)
            return
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(length))
        self.end_headers()
        sent = self.wfile.write(body)
        self.wfile.flush()
        self.connection.shutdown(socket.SHUT_WR)
        record = dict(path=self.path, status=code, bytes=sent, content_length=length,
                      finished=time.monotonic())
        with (ROOT / 'http.jsonl').open('a') as log:
            print(json.dumps(record), file=log)
        self.server.responses.append(record)

    def log_message(self, *_):
        # The completed response receipt includes bytes sent and monotonic time.
        pass


def playing_pair(game):
    first, refused, _ = game.states('playing', time.monotonic() + 10)
    assert '[online_music] decode opened' in game.text(), game.log.name
    time.sleep(2)
    assert (match := STATUS.search(game.query('music_online_info'))), game.log.name
    state, second, later_refused = match.groups()
    print(f'{game.log.stem}: stream={state} position_ms={second} refused batches {later_refused}')
    assert state == 'playing' and int(second) > first and int(later_refused) == refused, match.group()


def local_track(full):
    with client('local', fixture=full) as game:
        game.query('set cl_music_online_enable 1\nmusic_online_lucky')
        playing_pair(game)
        assert 'HF1 fixture: playing the local file' in game.text()
        game.quit()


def check_tail(recording):
    from tone_check import peak_band_rms, wav_window

    rate, _, stride, _, _, data = wav_window(recording, 0, 30)
    seconds = len(data) / (rate * stride)
    body = peak_band_rms(recording, 1000, 0, seconds)
    marker = peak_band_rms(recording, 3000, seconds - 1, 1)
    print(f'{recording}: {seconds:.3f}s, 1000 Hz RMS={body:.5f}, final 3000 Hz RMS={marker:.5f}')
    assert body > 0.001 and marker > 0.5 * body, 'missing final 40 ms marker'


def natural_end():
    track = ROOT / 'marked.wav'
    pcm(track, 3, tail_ms=40)
    with client('natural-end', sound='wave', fixture=track) as game:
        config = ROOT / 'natural-end' / 'wave.ini'
        before = config.read_bytes()
        game.query('set cl_music_online_enable 1\nset cl_music_online_lucky_continuous 0\nmusic_online_lucky')
        deadline = time.monotonic() + 10
        _, _, seen = game.states('playing', deadline)
        game.states('ended', deadline, seen)
        assert game.text().count(f'HF1 fixture: playing the local file {track}') == 1
        game.quit()
    assert config.read_bytes() == before, 'ALSOFT_CONF overwritten'
    check_tail(config.with_name('recording.wav'))


def play(game, server, track):
    environ = Path(f'/proc/{game.process.pid}/environ').read_bytes().split(b'\0')
    keys = [item.split(b'=', 1)[0].lower() for item in environ]
    assert not any(key.endswith(b'_proxy') for key in keys), keys
    start = len(server.responses)
    game.query(f'set cl_music_online_enable 1\nmusic_online_play {server.origin}{server.page(track)}')
    page = server.receipt(server.page(track), start)
    receipt = server.receipt(server.audio(track), start)
    code, length, body = server.tracks[track]
    assert page['status'] == 200 and 0 < page['bytes'] == page['content_length'], page
    assert (receipt['status'], receipt['content_length'], receipt['bytes']) == (code, length, len(body)), receipt
    assert page['finished'] <= receipt['finished'], (page, receipt)
    print(json.dumps(receipt))
    return receipt['finished']


def network_track(server, track, sound):
    with client(f'http-{sound}', sound=sound) as game:
        play(game, server, track)
        playing_pair(game)
        if sound == 'wave':
            time.sleep(1)  # Keep a complete 2–3 s analysis window in the recording.
        game.quit()
    if sound == 'wave':
        recording = ROOT / 'http-wave' / 'recording.wav'
        print(command('python3', '/tone_check.py', str(recording), '1000',
                      '--start', '2', '--duration', '1').strip())
        silence = ROOT / 'silence.wav'
        pcm(silence, 1, amplitude=0)
        rejected = subprocess.run(['python3', '/tone_check.py', str(silence), '1000'], timeout=5)
        assert rejected.returncode == 1, rejected.returncode


def bad_track(server, track, name):
    with client(name) as game:
        info = game.query('music_online_info')
        assert 'console_status=1 debug=1' in info.splitlines(), info
        finished = play(game, server, track)
        deadline = finished + 10
        if name == 'short':
            _, _, seen = game.states('playing', deadline)
            game.states('ended', deadline, seen)
            assert '[online_music] decode opened' in game.text(), game.log.name
        else:
            _, _, seen = game.states('error', deadline)
            log = game.text()
            assert 'playing' not in seen and 'stream=playing' not in log, (game.log.name, seen)
            assert '[online_music] decode opened' not in log, game.log.name
        print(f'{name}: final stream state at +{time.monotonic() - finished:.3f}s from response')
        assert 'B4_STILL_RESPONDING' in game.query('echo B4_STILL_RESPONDING').splitlines()
        game.quit()


def feature(server):
    name = 'music_online_play'
    with client('feature-music') as game:
        info = f'{name}: command, music_playback: available'
        assert info in game.query(f'q2prox_feature_info {name}').splitlines()
        print(info)
        play(game, server, '1')
        game.states('playing', time.monotonic() + 10)
        game.quit()
    # Use the same URL with the server still running and snapshot its request count.
    release = ROOT / 'control'
    (ROOT / 'Q2PRO-X-release').rename(release / 'Q2PRO-X-release')
    with client('feature-release', layout=release, sound='off', binary='Q2PRO-X-release') as game:
        info = f'{name}: command, music_playback: unavailable'
        assert info in game.query(f'q2prox_feature_info {name}').splitlines()
        print(info)
        start = len(server.requests)
        reply = game.query(f'set cl_music_online_enable 1\n{name} {server.origin}{server.page("1")}')
        unavailable = f'"{name}" is not available in this build'
        assert unavailable in reply.splitlines(), reply
        print(unavailable)
        game.quit()
        assert server.requests[start:] == [], server.requests[start:]
        print('feature-release: 0 HTTP requests')


def verify(label, test, *args):
    try:
        test(*args)
    except (AssertionError, OSError, subprocess.SubprocessError) as error:
        print(f'{label} FAIL: {type(error).__name__}: {error}', file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError) and error.output:
            print(error.output.rstrip(), file=sys.stderr)
        return False
    print(f'{label} PASS')
    return True


def main(mode):
    assert os.getuid() != 0
    assert 'LD_LIBRARY_PATH' not in os.environ
    assert not Path('/src').exists() and not Path('/ffmpeg').exists()
    if not verify(f'Stage 1 control ({mode})', control, mode):
        return 1
    if not verify(f'4.2 {mode}', loader, mode):
        return 1
    if mode == 'collision':
        return 0
    full, short = mp3(30), mp3(5)
    results = [verify('4.3', local_track, full), verify('HF6 natural end', natural_end)]
    with TrackServer(full.read_bytes(), short.read_bytes()) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            results.append(verify('4.4', network_track, server, '1', 'null'))
            results.append(verify('4.5', network_track, server, '2', 'wave'))
            negative = [verify(f'4.6 {name}', bad_track, server, track, name)
                        for track, name in [('3', 'random'), ('4', 'truncated'), ('5', 'short'), ('6', '404')]]
            print('4.6 PASS' if all(negative) else '4.6 FAIL')
            results.extend(negative)
            results.append(verify('4.7', feature, server))
        finally:
            server.shutdown()
            thread.join()
    return int(not all(results))


if __name__ == '__main__':
    raise SystemExit(main(*sys.argv[1:]))
