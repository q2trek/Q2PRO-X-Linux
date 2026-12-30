#!/usr/bin/env python3
"""Exercise the client and the LiveKit room through their normal interfaces."""

import array
import base64
from contextlib import contextmanager
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import wave

from prepare import HTTP, RELAY, ROOM, signature, token
from tone_check import peak_band_rms


WORK = Path("/work")
RATE = 48000
PREPARE = f"{HTTP}:7883"
FAILED_PREPARE = f"{HTTP}:7884"
RELAY_IP = os.environ.get("VOICE_STAND_RELAY_IP")
PROCESSES = []
PULSE_MODULES = {}
SCENARIO_ERRORS = (RuntimeError, ValueError, OSError, StopIteration, struct.error,
                   subprocess.SubprocessError)
FAILURE_SCENARIOS = ("5.6 quit while connecting", "5.6 leave while connecting",
                    "5.6 relay-unreachable", "5.6 prepare-stopped")
MEDIA_SCENARIOS = ("5.5 tones both ways", "5.5 PTT held", "5.5 PTT off", "5.5 PTT released")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def scenario_report(*names):
    remaining = list(names)

    @contextmanager
    def scenario(name):
        remaining.remove(name)
        try:
            yield
        except SCENARIO_ERRORS as error:
            print(f"{name} FAIL: {error}", flush=True)
            for pending in remaining:
                print(f"{pending} NOT_RUN", flush=True)
            raise SystemExit(1) from None
        print(f"{name} PASS", flush=True)

    return scenario


def until(label, check, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result and time.monotonic() <= deadline:
            return result
        time.sleep(0.05)
    raise RuntimeError(f"timeout waiting for {label}")


def spawn(label, args, **kwargs):
    log = WORK / f"{label}.log"
    with log.open("wb") as fd:
        process = subprocess.Popen(args, stdout=fd, stderr=subprocess.STDOUT, **kwargs)
    PROCESSES.append(process)
    return process


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def http(url, data=None, bearer=None):
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    request = urllib.request.Request(
        url, json.dumps(data).encode() if data is not None else None, headers
    )
    with urllib.request.urlopen(request, timeout=1) as response:
        return response.read()


def healthy(url):
    try:
        http(url)
    except (OSError, urllib.error.URLError):
        return False
    return True


def start_prepare(label, address, relay):
    process = spawn(label, [sys.executable, "-B", "/stand/prepare.py", address.rsplit(":", 1)[1], relay])
    until(label, lambda: healthy(address + "/health"))
    return process


def prepared(label):
    log = WORK / f"{label}.log"
    return [json.loads(line) for line in log.read_text().splitlines() if line.startswith("{")]


def prepare_count(label):
    log = (WORK / f"{label}.log").read_text()
    return len(re.findall(r'^.+\] "POST /voice/prepare HTTP/[0-9.]+" ', log, re.M))


def livekit_api(method, data, grant):
    endpoint = f"http://{RELAY_IP or '127.0.0.1'}:7880/twirp/livekit.RoomService/{method}"
    return json.loads(http(endpoint, data, token("stand-observer", grant)))


def room_is(*players, seconds=15):
    def check():
        response = livekit_api("ListParticipants", {"room": ROOM}, {"roomAdmin": True, "room": ROOM})
        return sorted(item["identity"] for item in response.get("participants", [])) == sorted(players)

    until(f"LiveKit participants {players}", check, seconds)
    print(f"LiveKit participants={','.join(players)}", flush=True)


def pulse(*args):
    return subprocess.check_output(["pactl", *args], text=True, timeout=2).strip()


def pulse_rows(kind):
    return [line.split() for line in pulse("list", "short", kind).splitlines()]


def pulse_ready():
    return subprocess.run(["pactl", "info"], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=2).returncode == 0


def start_stand():
    require(os.getuid() != 0, "test requires an ordinary user")
    routes = Path("/proc/net/route").read_text()
    (WORK / "client.routes").write_text(routes)
    if RELAY_IP:
        require(all(row.split()[1] != "00000000" for row in routes.splitlines()[1:]),
                "unexpected default route in client container")
        print(f"UID {os.getuid()}, Podman internal network, LiveKit {RELAY_IP}:7880", flush=True)
    else:
        require(len(routes.splitlines()) == 1, "unexpected IP route")
        print(f"UID {os.getuid()}, Podman --network=none, loopback only", flush=True)
        spawn("livekit", ["livekit-server", "--config", "/stand/livekit.yaml"])
    host = RELAY_IP or "127.0.0.1"
    until("LiveKit HTTP", lambda: healthy(f"http://{host}:7880/"))
    if RELAY_IP:
        routes = (WORK / "livekit.routes").read_text()
        require(all(row.split()[1] != "00000000" for row in routes.splitlines()[1:]),
                "unexpected default route in LiveKit container")
    livekit_api("ListRooms", {}, {"roomList": True})
    prepare = start_prepare("prepare", PREPARE, f"ws://{host}:7880")

    runtime = WORK / "pulse"
    runtime.mkdir(mode=0o700)
    os.environ.update(HOME=str(runtime), XDG_RUNTIME_DIR=str(runtime),
                      PULSE_SERVER=f"unix:{runtime}/native")
    spawn("pulseaudio", [
        "pulseaudio", "-n", "--daemonize=no", "--use-pid-file=no", "--exit-idle-time=-1",
        "-L", f"module-native-protocol-unix socket={runtime}/native",
    ])
    until("PulseAudio", pulse_ready)
    for player in ("A", "B"):
        for kind in ("mic", "out"):
            PULSE_MODULES[f"{player}_{kind}"] = pulse(
                "load-module", "module-null-sink", f"sink_name={player}_{kind}",
                "rate=48000", "channels=1")
    expected = {f"{player}_{kind}" for player in ("A", "B") for kind in ("mic", "out")}
    for kind, names in (("sinks", expected), ("sources", {f"{name}.monitor" for name in expected})):
        listing = pulse("list", "short", kind)
        print(f"PulseAudio {kind}:\n{listing}", flush=True)
        require({row.split()[1] for row in listing.splitlines()} == names, f"incorrect PulseAudio {kind}")
    return prepare


def smoke():
    start_stand()
    identities = []
    for player in ("A", "B"):
        request = {"api_version": 1, "game_server": "", "player_name": player,
                   "display_name": player, "client_version": "smoke", "room_mode": "manual",
                   "manual_room": ROOM}
        response = json.loads(http(PREPARE + "/voice/prepare", request))
        require(response["relay_url"] == RELAY and response["room_name"] == ROOM, "wrong relay or room")
        jwt = response["token"].encode()
        require(len(jwt) < 512, "oversize token")
        header, payload, mac = jwt.split(b".")
        require(signature(header + b"." + payload) == mac, "wrong JWT signature")
        claims = json.loads(base64.urlsafe_b64decode(payload + b"==="))
        require(claims["video"] == {"roomJoin": True, "room": ROOM, "canPublish": True, "canSubscribe": True},
                "wrong JWT grant")
        require(claims["exp"] > time.time(), "expired JWT")
        identities.append(claims["sub"])
        print(f"Smoke identity={claims['sub']} token_bytes={len(jwt)}", flush=True)
    require(identities == ["A", "B"], "test tokens do not name their respective players")
    require([request["player_name"] for request in prepared("prepare")] == identities, "missing prepare log")
    require(prepare_count("prepare") == 2, "expected two HTTP prepare requests")
    try:
        http(PREPARE + "/voice/prepare", {})
    except urllib.error.HTTPError as error:
        require(error.code == 400, f"expected HTTP 400, got {error.code}")
    else:
        raise RuntimeError("prepare accepted a malformed request")
    require(prepare_count("prepare") == 3, "missing rejected HTTP prepare request")
    print("5.3 PASS", flush=True)


class Client:
    def __init__(self, label, player, layout, prepare=PREPARE, control=False, startup=(), audio=True):
        self.label = label
        self.count = 0
        self.log = WORK / f"{label}.log"
        self.game = game = WORK / label
        subprocess.run(["cp", "-a", "--reflink=auto", "/resources", game], check=True)
        subprocess.run(["chmod", "-R", "u+w", game], check=True)
        for item in ("Q2PRO-X", "q2proded"):
            subprocess.run(["cp", layout / item, game], check=True)
        game_module = layout / "gamex86_64.so"
        if not game_module.is_file():
            game_module = layout / "baseq2/q2pro-x/gamex86_64.so"
        subprocess.run(["cp", game_module, game / "baseq2/q2pro-x"], check=True)
        if (layout / "lib").is_dir():
            subprocess.run(["cp", "-a", layout / "lib", game], check=True)
        (game / "baseq2/pak0.pak").symlink_to("/assets/pak0.pak")
        home, runtime = game / "home", game / "runtime"
        for directory in (home, runtime):
            directory.mkdir(mode=0o700)
        # Stage 1's NetAutoPort_Init closes fd 0 at startup. Use local CFG commands.
        commands = game / "baseq2"
        self.mailbox = commands / "voice-stand-in.cfg"
        self.mailbox.write_text("// No pending command.\n")
        (commands / "voice-stand-poll.cfg").write_text(
            'set voice_stand_seen 0\n'
            'alias voice_stand_poll "exec voice-stand-in.cfg; wait 8; voice_stand_poll"\n'
            'voice_stand_poll\n'
        )
        driver = os.environ.get("SDL_VIDEODRIVER", "offscreen")
        audio = audio and not control
        env = dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=str(runtime),
                   XDG_CONFIG_HOME=str(home / "config"), XDG_CACHE_HOME=str(home / "cache"),
                   XDG_DATA_HOME=str(home / "data"), XDG_STATE_HOME=str(home / "state"),
                   SDL_VIDEODRIVER=driver, SDL_AUDIODRIVER="dummy",
                   ALSOFT_DRIVERS="pulse" if audio else "null",
                   PULSE_SOURCE=f"{player}_mic.monitor", PULSE_SINK=f"{player}_out",
                   LIBGL_ALWAYS_SOFTWARE="1", LP_NUM_THREADS="2")
        args = ["stdbuf", "-oL", str(game / "Q2PRO-X"), "+set", "sys_console", "1", "+set", "vid_driver", "sdl",
                "+set", "vid_fullscreen", "0", "+set", "vid_geometry", "640x480",
                "+set", "homedir", str(home), "+set", "s_enable", "2" if audio else "0",
                "+set", "cl_maxfps", "120"]
        if not control:
            args += ["+set", "name", player, "+set", "vc_display_name", player,
                     "+set", "vc_server", prepare, "+set", "vc_room_mode", "manual",
                     "+set", "vc_room_name", ROOM, "+set", "vc_enable", "1",
                     "+set", "vc_mic_enable", "1", "+set", "vc_ptt_mode", "1"]
        args += [*startup, "+echo", "VOICE_STAND_READY", "+exec", "voice-stand-poll.cfg"]
        self.process = spawn(label, args, cwd=game, env=env, stdin=subprocess.DEVNULL)
        self.wait_log("VOICE_STAND_READY")
        self.wait_log(f"Using SDL video driver: {driver}")
        if not audio:
            self.wait_log("Sound initialization disabled.")
        print(f"Using SDL video driver: {driver}", flush=True)

    def read_log(self):
        text = self.log.read_text(errors="replace")
        require(self.process.poll() is None, f"{self.label} exited early; see {self.log.name}")
        return text

    def wait_log(self, text):
        until(f"{self.label}: {text}", lambda: text in self.read_log())

    def send(self, command):
        self.count += 1
        pending = self.mailbox.with_suffix(".pending")
        pending.write_text(
            f'alias voice_stand_next "set voice_stand_seen {self.count}; {command}"\n'
            f'if $voice_stand_seen < {self.count} then voice_stand_next\n'
        )
        pending.replace(self.mailbox)

    def command(self, command):
        marker = f"VOICE_STAND_REPLY_{self.count + 1:04d}"
        start = len(self.read_log())
        self.send(f"{command}; echo {marker}")
        self.wait_log(marker)
        return self.read_log()[start:].split(marker, 1)[0]

    def status(self, state, participants=None, seconds=15):
        def check():
            status = self.command("voice_status")
            return (re.search(rf"^  state: +{state}$", status, re.M)
                    and (participants is None or f"  participants: {participants}\n" in status)
                    and status)

        start = time.monotonic()
        status = until(f"{self.label} {state}", check, seconds)
        print(f"{self.label} after {time.monotonic() - start:.2f} s: {status.strip()}", flush=True)

    def quit(self, seconds=10):
        start = time.monotonic()
        self.send("quit")
        status = self.process.wait(timeout=seconds)
        require(status == 0, f"{self.label} quit returned {status}")
        print(f"{self.label} quit=0 after {time.monotonic() - start:.2f} s", flush=True)
        return start


def control():
    client = Client("stage1-control", "Control", Path("/stage1"), control=True)
    require("STAGE1_CONTROL_OK" in client.command("echo STAGE1_CONTROL_OK"), "control command failed")
    client.quit(seconds=15)
    print("Stage 1 control PASS (no audio)", flush=True)


def fixture():
    control()
    require("LD_LIBRARY_PATH" not in os.environ, "LD_LIBRARY_PATH would mask relocation errors")
    subprocess.run(["sha256sum", "/candidate/Q2PRO-X"], check=True, timeout=5)
    result = subprocess.run(["ldd", "-r", "/candidate/Q2PRO-X"], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
    (WORK / "ldd.log").write_text(result.stdout)
    require(result.returncode == 0 and not re.search(r"not found|undefined symbol", result.stdout),
            "ldd -r failed; see ldd.log")
    client = Client("fixture", "Fixture", Path("/candidate"), control=True,
                    startup=("+voice_lifecycle_fixture",))
    client.wait_log("Q2PRO-X Voice: LiveKit adapter initialized (real media).")
    client.wait_log("VCFIX RESULT: PASS")
    maps = Path(f"/proc/{client.process.pid}/maps").read_text()
    (WORK / "fixture.maps").write_text(maps)
    for lib in ("liblivekit.so", "liblivekit_ffi.so"):
        require(re.search(rf"\b{re.escape(lib)} => /candidate/lib/{re.escape(lib)}\s", result.stdout),
                f"ldd did not find {lib} in the relocated layout")
        require(f" {client.game}/lib/{lib}\n" in maps, f"{lib} unexpectedly mapped from outside the game")
        print(f"mapped {client.game}/lib/{lib}", flush=True)
    client.quit(seconds=15)
    print("5.2 PASS", flush=True)


def capture_source_is_open(source):
    index = next((row[0] for row in pulse_rows("sources") if row[1] == source), None)
    return index is not None and any(row[1] == index for row in pulse_rows("source-outputs"))


def capture_is_open(player):
    return capture_source_is_open(f"{player}_mic.monitor")


def select_capture_source(client, source):
    listing = client.command("voice_mic_list")
    indexes = [int(match.group(1)) for line in listing.splitlines()
               if (match := re.match(r"^\s*\[(\d+)\]", line)) and int(match.group(1)) > 0]
    if not indexes:
        raise RuntimeError(f"voice_mic_list found no explicit capture devices: {listing}")
    for index in indexes:
        client.command(f"voice_mic_pick {index}")
        try:
            until(f"capture on {source}", lambda: capture_source_is_open(source), seconds=1)
            return index
        except RuntimeError:
            pass
    raise RuntimeError(f"voice_mic_pick could not select {source}; devices were {listing}")


def capture_status(client):
    match = re.search(r"^  capture: +([a-z]+)$", client.command("voice_status"), re.M)
    return match.group(1) if match else None


def joined(a, b):
    a.status("CONNECTED", 1)
    b.status("CONNECTED", 1)
    room_is("A", "B")
    for client, player in ((a, "A"), (b, "B")):
        client.wait_log("capture opened:")
        until(f"PulseAudio capture {player}", lambda: capture_is_open(player))
        print(f"PulseAudio capture {player} active on {player}_mic.monitor", flush=True)


def playback_file(frequencies, segment_seconds, path):
    with path.open("wb") as fd:
        for hz in frequencies:
            period = array.array("h", (round(12000 * math.sin(math.tau * hz * i / RATE)) for i in range(RATE)))
            if sys.byteorder != "little":
                period.byteswap()
            fd.write(period.tobytes() * segment_seconds)


def audio_args(device):
    return ["--raw", "--format=s16le", f"--rate={RATE}", "--channels=1",
            "--latency-msec=25", f"--device={device}"]


def drain_outputs():
    # Keep both null sinks clocking before OpenAL starts and between recordings.
    monitors = {row[1]: row[0] for row in pulse_rows("sources")}
    expected = set()
    for player in ("A", "B"):
        source = f"{player}_out.monitor"
        expected.add(monitors[source])
        PROCESSES.append(subprocess.Popen(["parec", *audio_args(source)],
                                          stdout=subprocess.DEVNULL))
    until("PulseAudio output drains",
          lambda: expected <= {row[1] for row in pulse_rows("source-outputs")})


def record_tones(sender, label, player, peer, frequencies, seconds, ptt, tail=1):
    raw = WORK / f"{label}.pcm"
    source = f"{peer}_out.monitor"
    log = WORK / f"{label}-record.log"
    with raw.open("wb") as fd, log.open("wb") as err:
        recorder = subprocess.Popen(["parec", *audio_args(source)], stdout=fd, stderr=err)
    PROCESSES.append(recorder)
    wav = WORK / f"{label}.wav"
    feed = WORK / f"{label}-input.pcm"
    playback_file(frequencies, seconds, feed)
    until(f"{label} monitor receiving samples", lambda: raw.stat().st_size >= RATE // 5)
    if ptt:
        sender.command("+voiceptt")
    offset = raw.stat().st_size // 2
    with feed.open("rb") as fd:
        playback = spawn(f"{label}-play", ["pacat", "--playback", *audio_args(f"{player}_mic")], stdin=fd)
    if ptt == "release":
        # Count samples from the peer's monitor instead of sleeping since process creation.
        until(f"{label} release point", lambda: raw.stat().st_size // 2 >= offset + 2 * RATE, 4)
        sender.command("-voiceptt")
        print(f"{label} release at {(raw.stat().st_size // 2 - offset) / RATE:.3f}s of monitor audio",
              flush=True)
    length = seconds * len(frequencies)
    require(playback.wait(timeout=length + 4) == 0, f"{label} playback failed")
    if ptt is True:
        sender.command("-voiceptt")
    until(f"{label} complete recording",
          lambda: raw.stat().st_size // 2 >= offset + (length + tail) * RATE, tail + 2)
    stop(recorder)
    with wave.open(str(wav), "wb") as fd:
        fd.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        fd.writeframes(raw.read_bytes()[offset * 2:])
    return wav


def check_tone(wav, hz, start, duration):
    command = [sys.executable, "-B", "/tone_check.py", wav, str(hz), "--start", str(start),
               "--duration", str(duration)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    print(f"{wav.name} [{start}s, +{duration}s] {result.stdout.strip()}", flush=True)
    require(result.returncode == 0, f"{wav.name}: expected {hz} Hz; {result.stderr}")


def check_ptt_silence(wav, start, limit):
    rms = peak_band_rms(wav, 440, start, 3)
    print(f"{wav.name} [{start}s, +3s] 440 Hz band RMS {rms:.5f} (limit {limit:.5f})",
          flush=True)
    require(rms < limit, f"{wav.name}: 440 Hz still present")


def audio_onset(wav):
    with wave.open(str(wav), "rb") as fd:
        # Ignore leading silence, then keep every frequency window tied to one onset.
        block = RATE // 50
        for start in range(0, 3 * RATE, block):
            samples = array.array("h", fd.readframes(block))
            if sys.byteorder != "little":
                samples.byteswap()
            if any(abs(sample) >= 327 for sample in samples):
                return start / RATE
    return None


def bidirectional(a, b, label):
    for sender, player, peer, notes in ((a, "A", "B", (440, 880, 1320)), (b, "B", "A", (550, 1100, 1650))):
        wav = record_tones(sender, f"{label}-{player}-to-{peer}", player, peer, notes, 2, True, tail=3)
        onset = audio_onset(wav)
        require(onset is not None, f"{wav.name}: no audio onset within 3 s")
        for index, hz in enumerate(notes):
            check_tone(wav, hz, onset + 2 * index + 0.6, 1)


def ptt_cases(a, scenario):
    with scenario("5.5 PTT held"):
        # Drain delayed playback before opening the monitor for the next trial.
        wav = record_tones(a, "ptt-held", "A", "B", (440,), 3, True, tail=3)
        onset = audio_onset(wav)
        shown = f"{onset:.3f}s of monitor audio" if onset is not None else "not measured"
        print(f"ptt-held output onset: {shown}", flush=True)
        check_tone(wav, 440, 0.8, 1.5)
        # Allow at most -40 dB relative to the held tone, with the analyzer's silence floor.
        limit = max(0.001, 0.01 * peak_band_rms(wav, 440, 0.8, 1.5))
    with scenario("5.5 PTT off"):
        wav = record_tones(a, "ptt-off", "A", "B", (440,), 3, False)
        check_ptt_silence(wav, 0, limit)
    with scenario("5.5 PTT released"):
        wav = record_tones(a, "ptt-release", "A", "B", (440,), 6, "release")
        check_tone(wav, 440, 0, 2)
        check_ptt_silence(wav, 3, limit)


def quit_while_connecting(layout):
    # An unassigned address on this bridge keeps the TCP connect pending during ARP.
    network, = json.loads((WORK / "network.inspect").read_text())
    subnet, = network["subnets"]
    unreachable = ipaddress.ip_network(subnet["subnet"]).broadcast_address - 1
    start_prepare("prepare-unreachable", FAILED_PREPARE, f"ws://{unreachable}:7880")
    c = Client("client-connecting-quit", "A", layout, prepare=FAILED_PREPARE,
               startup=("+set", "sys_exitonerror", "1"))
    c.wait_log("OpenAL initialized.")
    sink = next(row[0] for row in pulse_rows("sinks") if row[1] == "A_out")
    until("OpenAL on A_out", lambda: any(row[1] == sink for row in pulse_rows("sink-inputs")))
    c.command("voice_join")
    c.status("CONNECTING")
    require(prepare_count("prepare-unreachable") == 1
            and [request["player_name"] for request in prepared("prepare-unreachable")] == ["A"],
            "no prepare request for the interrupted join")
    start = c.quit()
    require(time.monotonic() - start <= 10, "quit while connecting exceeded 10 s")


def leave_while_connecting(layout):
    c = Client("client-leave-connecting", "A", layout, prepare=FAILED_PREPARE, audio=False)
    c.command("voice_join")
    c.status("CONNECTING")
    c.command("voice_leave")
    c.status("IDLE", 0)
    # Let the pending local relay connection finish and prove its callback cannot rejoin.
    time.sleep(17)
    c.status("IDLE", 0)
    room_is()
    c.quit()


def failure_cases(prepare, layout, scenario):
    def failed_join(label, player, address):
        client = Client(label, player, layout, prepare=address, audio=False)
        start = time.monotonic()
        client.command("voice_join")
        client.status("ERROR", 0, seconds=60 - (time.monotonic() - start))
        require("AFTER_VOICE_ERROR" in client.command("echo AFTER_VOICE_ERROR"), "console stalled")
        client.quit()
    with scenario("5.6 quit while connecting"):
        quit_while_connecting(layout)
    with scenario("5.6 leave while connecting"):
        leave_while_connecting(layout)
    with scenario("5.6 relay-unreachable"):
        failed_join("relay-unreachable", "Unreachable", FAILED_PREPARE)
        require(any(request["player_name"] == "Unreachable"
                    for request in prepared("prepare-unreachable")),
                "no prepare request for the failed relay")
    with scenario("5.6 prepare-stopped"):
        stop(prepare)
        require(not healthy(PREPARE + "/health"), "prepare did not stop")
        failed_join("prepare-stopped", "PrepareStopped", PREPARE)


def suite():
    scenario = scenario_report("setup", "5.4", *MEDIA_SCENARIOS, "5.6 leave/rejoin",
                               "5.6 quit while connected", *FAILURE_SCENARIOS)
    layout = Path("/candidate")
    with scenario("setup"):
        control()
        prepare = start_stand()
        drain_outputs()
    with scenario("5.4"):
        a = Client("client-a", "A", layout)
        b = Client("client-b", "B", layout)
        a.command("voice_join")
        b.command("voice_join")
        joined(a, b)
        requests = [item["player_name"] for item in prepared("prepare")]
        count = prepare_count("prepare")
        require(count == 2 and sorted(requests) == ["A", "B"],
                f"expected one prepare per client, got {count} POSTs and valid players {requests}")
    with scenario("5.5 tones both ways"):
        bidirectional(a, b, "initial")
    ptt_cases(a, scenario)
    print("5.5 PASS", flush=True)
    with scenario("5.6 leave/rejoin"):
        a.command("voice_leave")
        room_is("B")
        a.command("voice_join")
        joined(a, b)
        bidirectional(a, b, "rejoin")
    with scenario("5.6 quit while connected"):
        quitting = a.quit()
        room_is("B", seconds=15 - (time.monotonic() - quitting))
        b.quit()
    failure_cases(prepare, layout, scenario)


def failures():
    scenario = scenario_report("setup", *FAILURE_SCENARIOS)
    with scenario("setup"):
        control()
        prepare = start_stand()
    failure_cases(prepare, Path("/candidate"), scenario)


def cancel():
    scenario = scenario_report("setup", "5.6 leave while connecting")
    with scenario("setup"):
        control()
        start_stand()
        start_prepare("prepare-unreachable", FAILED_PREPARE,
                      f"ws://{RELAY_IP or '127.0.0.1'}:7880")
    with scenario("5.6 leave while connecting"):
        leave_while_connecting(Path("/candidate"))


def devices():
    scenario = scenario_report("setup", "5.6 microphone switch and loss")
    with scenario("setup"):
        control()
        start_stand()
        drain_outputs()
    with scenario("5.6 microphone switch and loss"):
        a = Client("client-a", "A", Path("/candidate"))
        b = Client("client-b", "B", Path("/candidate"))
        a.command("voice_join")
        b.command("voice_join")
        joined(a, b)
        b.command("set vc_mic_enable 0")
        until("B microphone closed", lambda: not capture_is_open("B"))

        original = record_tones(a, "device-default", "A", "B", (440,), 3, True)
        check_tone(original, 440, 0.8, 1.5)
        level = peak_band_rms(original, 440, 0.8, 1.5)
        limit = max(0.001, 0.01 * level)

        select_capture_source(a, "B_mic.monitor")
        until("A capture switched to B microphone", lambda: capture_source_is_open("B_mic.monitor"))
        require(capture_status(a) == "open", "voice_status did not report capture open after switching")
        stale = record_tones(a, "device-old-source", "A", "B", (440,), 3, True)
        check_ptt_silence(stale, 0, limit)
        switched = record_tones(a, "device-new-source", "B", "B", (440,), 3, True)
        check_tone(switched, 440, 0.8, 1.5)

        pulse("unload-module", PULSE_MODULES["B_mic"])
        until("A capture closed after device loss",
              lambda: capture_status(a) == "closed", seconds=10)
        replacement = "C"
        pulse("load-module", "module-null-sink", f"sink_name={replacement}_mic",
              "rate=48000", "channels=1")
        until("replacement microphone monitor", lambda: any(
            row[1] == f"{replacement}_mic.monitor" for row in pulse_rows("sources")), seconds=2)
        select_capture_source(a, f"{replacement}_mic.monitor")
        until("A capture recovered on replacement microphone",
              lambda: capture_source_is_open(f"{replacement}_mic.monitor"))
        require(capture_status(a) == "open", "voice_status did not report capture open after recovery")
        recovered = record_tones(a, "device-recovered", replacement, "B", (440,), 3, True)
        check_tone(recovered, 440, 0.8, 1.5)
        a.quit()
        b.quit()
        print("5.6 microphone switch/loss/recovery PASS", flush=True)


def availability():
    control()
    start_stand()
    no_voice = Client("no-voice", "NoVoice", Path("/no-voice"), control=True,
                      startup=("+set", "vc_server", PREPARE, "+set", "vc_room_mode", "manual",
                               "+set", "vc_room_name", ROOM, "+set", "vc_enable", "1"))
    info = no_voice.command("q2prox_feature_info voice_join")
    require("voice_join: command, voice: unavailable\n" in info,
            f"no_voice must report voice unavailable; observed:\n{info}")
    require('"voice_join" is not available in this build' in no_voice.command("voice_join"),
            "no_voice voice_join diagnostic did not report unavailable")
    no_voice.quit()
    require(prepare_count("prepare") == 0, "no_voice attempted a voice prepare request")
    print("5.7 no_voice PASS (voice unavailable, no prepare request)", flush=True)
    release = Client("release", "A", Path("/candidate"))
    info = release.command("q2prox_feature_info voice_join")
    require("voice_join: command, voice: available\n" in info,
            f"release must report voice available; observed:\n{info}")
    release.command("voice_join")
    release.status("CONNECTED")
    room_is("A")
    require(prepare_count("prepare") == 1
            and [item["player_name"] for item in prepared("prepare")] == ["A"],
            "release expected one prepare request from the voice build")
    release.quit()
    print("5.7 release PASS (voice available, one prepare request)", flush=True)


if __name__ == "__main__":
    mode = sys.argv[1]
    try:
        {"smoke": smoke, "suite": suite, "failures": failures, "cancel": cancel,
         "devices": devices,
         "fixture": fixture, "availability": availability}[mode]()
    except SCENARIO_ERRORS as error:
        print(f"{mode} FAIL: {error}", flush=True)
        raise SystemExit(1) from None
    finally:
        for process in reversed(PROCESSES):
            stop(process)
