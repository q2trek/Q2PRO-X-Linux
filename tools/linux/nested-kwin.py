"""Run a client and its controls in a private, disposable KWin session."""
import argparse
from contextlib import ExitStack
import ctypes
import errno
import json
import math
import os
from pathlib import Path
import secrets
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

PATH = "/usr/bin:/bin"
SOCKET = "wayland-stand"
STARTUP = 15
CONTROL = 5
PR_SET_CHILD_SUBREAPER = 36
BUTTONS = ("left", "middle", "right")
KWIN = "org.kde.KWin"
DBUS = "org.freedesktop.DBus"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def until(test, seconds, message):
    deadline = time.monotonic() + seconds
    while True:
        result = test()
        if result:
            return result
        require(time.monotonic() < deadline, message)
        time.sleep(0.05)


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def positive_scale(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be finite and positive")
    return number


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, default=os.environ.get("TMPDIR", "/tmp"))
    parser.add_argument("--driver", choices=("wayland", "x11"), default="wayland")
    parser.add_argument("--scale", type=positive_scale, default=1)
    parser.add_argument("--width", type=positive_int, default=1024)
    parser.add_argument("--height", type=positive_int, default=768)
    parser.add_argument("--outputs", type=positive_int, default=1)
    parser.add_argument("--log", type=Path, default=Path("stand-client.log"))
    parser.add_argument("--actions", type=Path, metavar="FILE",
                        help="one action per line, e.g. 'wait 1' or 'click left'")
    parser.add_argument("client", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if len(args.client) < 2 or args.client[0] != "--":
        parser.error("expected -- CLIENT [ARGS...]")
    args.client = args.client[1:]
    args.log = args.log.absolute()
    args.actions = args.actions.absolute() if args.actions else None
    return args


def stop_group(process):
    def finished(sig, signalled):
        process.poll()  # Reap the direct child before reaping adopted descendants.
        if process.returncode is not None:
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                return True

        # Orphans adopted by this subreaper may have left the original group.
        children = Path(f"/proc/self/task/{os.getpid()}/children")
        group_present = False
        for pid in map(int, children.read_text().split()):
            if pid in signalled:
                continue
            try:
                if os.getpgid(pid) == process.pid:
                    group_present = True
                else:
                    os.kill(pid, sig)
                signalled.add(pid)
            except ProcessLookupError:
                pass
        if group_present:
            try:
                os.killpg(process.pid, sig)
                print(f"stand cleanup PGID={process.pid} {sig.name}", flush=True)
            except ProcessLookupError:
                pass
        return False

    for sig, grace in ((signal.SIGTERM, 1), (signal.SIGKILL, 2)):
        signalled = set()
        try:
            until(lambda: finished(sig, signalled), grace, "stand processes still running")
            break
        except RuntimeError:
            if sig == signal.SIGKILL:
                raise
    print(f"stand cleanup PGID={process.pid} reaped", flush=True)


def supervise(parse_args):
    cancelled = 0

    def cancel(sig, _frame):
        nonlocal cancelled
        cancelled = cancelled or 128 + sig

    signal.signal(signal.SIGTERM, cancel)
    signal.signal(signal.SIGINT, cancel)
    try:
        status = run_stand(parse_args(), lambda: cancelled)
    except SystemExit as error:
        status = error.code
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"nested-kwin: {error}", file=sys.stderr)
        status = 1
    return cancelled or status


def run_stand(args, cancelled):
    if cancelled():
        return 0
    # Adopt orphaned grandchildren so even the KILL path can reap them.
    require(ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0,
            "cannot become a child subreaper")
    with tempfile.TemporaryDirectory(prefix="nested-kwin-", dir=args.scratch) as root, ExitStack() as shots:
        work = Path(root).absolute()
        actions = []
        if args.actions:
            for operation, operands in read_actions(args.actions):
                if operation == "shot":
                    output = Path(operands[0]).absolute()
                    directory = shots.enter_context(tempfile.TemporaryDirectory(
                        prefix=".stand-shot-", dir=output.parent))
                    operands = [str(output), str(Path(directory) / "screen.png")]
                actions.append((operation, operands))
        directories = {}
        for variable in ("HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
                         "XDG_DATA_HOME", "XDG_STATE_HOME"):
            directory = work / variable
            directory.mkdir(mode=0o700)
            directories[variable] = str(directory)
        fd = os.open(directories["XDG_RUNTIME_DIR"], os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Keep the actual directory in scratch, even when its full path is too long for sun_path.
            directories["XDG_RUNTIME_DIR"] = f"/proc/{os.getpid()}/fd/{fd}"
            env = {"PATH": PATH, "LANG": "C.UTF-8", "QT_LOGGING_RULES": "kwin_scripting.warning=true", **directories}
            env["TMPDIR"] = env["XDG_RUNTIME_DIR"]
            command = ["/usr/bin/python3", "-IB", str(Path(__file__).resolve()), "--session", str(work)]
            (work / "options.json").write_text(json.dumps({**vars(args), "actions": actions}, default=str))
            bus_config = work / "bus.conf"
            bus_config.write_text(
                '<busconfig><type>session</type><auth>EXTERNAL</auth><listen>unix:path=' +
                env["XDG_RUNTIME_DIR"] + '/bus</listen><policy context="default">'
                '<allow send_destination="*"/><allow receive_sender="*"/><allow own="*"/>'
                '</policy></busconfig>'
            )
            launch = ["env", "-i", *(f"{name}={value}" for name, value in env.items()),
                      "dbus-run-session", "--config-file", str(bus_config), "--",
                      "kwin_wayland", "--virtual", "--no-global-shortcuts", "--no-lockscreen", "--no-kactivities", "--socket", SOCKET,
                      "--scale", str(args.scale), "--width", str(args.width),
                      "--height", str(args.height), "--output-count", str(args.outputs),
                      "--exit-with-session", shlex.join(command)]
            if cancelled():
                return 0
            process = subprocess.Popen(launch, env={"PATH": PATH}, stdin=subprocess.DEVNULL,
                                       start_new_session=True, close_fds=True)
            try:
                print(f"stand PGID={process.pid}", flush=True)
                deadline = time.monotonic() + STARTUP
                while not cancelled() and process.poll() is None:
                    if not (work / "ready").exists() and time.monotonic() > deadline:
                        raise RuntimeError("stand startup timed out")
                    time.sleep(0.05)
            finally:
                stop_group(process)
            result = work / "status"
            return int(result.read_text()) if process.returncode == 0 and result.exists() else 1
        finally:
            os.close(fd)


def peer_pid(connection):
    return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]


def unix_peer(path):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(0.5)
        connection.connect(path)
        return peer_pid(connection)


class Compositor:
    def __init__(self):
        from gi.repository import Gio, GLib

        self.gio, self.glib = Gio, GLib
        self.pid = os.getppid()
        require(os.getsid(self.pid) == os.getsid(0), "KWin is outside stand session")
        require(Path(f"/proc/{self.pid}/comm").read_text().strip() == "kwin_wayland",
                "internal session was not launched by KWin")
        require(os.environ.get("WAYLAND_DISPLAY") == SOCKET, "unexpected Wayland display")
        require(not {"DISPLAY", "XAUTHORITY", "WAYLAND_SOCKET"} & os.environ.keys(),
                "unexpected display inherited from KWin")
        address = os.environ["DBUS_SESSION_BUS_ADDRESS"]
        self.bus = Gio.DBusConnection.new_for_address_sync(
            address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
            Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        self.bus.set_exit_on_close(False)
        self.snapshot_count = 0
        self.snapshot_reply = None
        xml = '<node><interface name="org.q2px.Stand"><method name="Report">' \
              '<arg type="s" direction="in"/></method></interface></node>'
        self.report_interface = Gio.DBusNodeInfo.new_for_xml(xml)
        require(self.bus.register_object("/stand", self.report_interface.interfaces[0],
                                         self.report), "could not register KWin window probe")
        self.owner = until(self.ready, STARTUP, "KWin never owned the stand display and bus")
        print(f"stand KWin PID={self.pid} bus owner={self.owner} bus PID={self.pid} socket={SOCKET}", flush=True)

    def call(self, service, path, interface, method, signature=None, values=()):
        payload = self.glib.Variant(signature, values) if signature else None
        return self.bus.call_sync(service, path, interface, method, payload, None,
                                  self.gio.DBusCallFlags.NO_AUTO_START, 1000, None).unpack()

    def bus_query(self, method, name):
        return self.call(DBUS, "/org/freedesktop/DBus", DBUS, method, "(s)", (name,))[0]

    def ready(self):
        try:
            owner = self.bus_query("GetNameOwner", KWIN)
            pid = self.bus_query("GetConnectionUnixProcessID", owner)
            peer = unix_peer(os.path.join(os.environ["XDG_RUNTIME_DIR"], SOCKET))
        except (OSError, self.glib.Error):
            return None
        return owner if pid == peer == self.pid else None

    def guard(self):
        require(self.ready() == self.owner, "stand socket or D-Bus owner lost")


    def report(self, _bus, sender, _path, _interface, _method, parameters, invocation):
        if sender == self.owner:
            serial, *reply = json.loads(parameters.unpack()[0])
            if serial == self.snapshot_count:
                self.snapshot_reply = reply
        invocation.return_value(None)

    def windows(self, work, destination=None):
        if destination == "center":
            js_destination = "center ? {x: center[0], y: center[1]} : cursor"
        else:
            js_destination = ("({x: %d, y: %d})" % tuple(destination)) if destination else "cursor"
        return self.evaluate(work, """
function identity(window) {
    return window ? [window.pid, String(window.internalId)] : null;
}
const window = workspace.activeWindow;
const position = workspace.cursorPos;
const cursor = { x: position.x, y: position.y };
const pointer = workspace.windowAt(cursor, 1)[0];
const rect = window && window.frameGeometry;
const center = rect ? [Math.floor(rect.x + rect.width / 2),
                       Math.floor(rect.y + rect.height / 2)] : null;
""" + f"const hit = workspace.windowAt({js_destination}, 1)[0];",
                             "identity(window), identity(pointer), identity(hit), center")

    def evaluate(self, work, source, result):
        self.guard()
        self.snapshot_count += 1
        self.snapshot_reply = None
        name = f"stand-{self.snapshot_count}"
        script = work / "window.js"
        script.write_text(f"""{source}
callDBus({json.dumps(self.bus.get_unique_name())}, "/stand", "org.q2px.Stand",
         "Report", JSON.stringify([{self.snapshot_count}, {result}]));
""")
        scripting = "org.kde.kwin.Scripting"
        script_id, = self.call(self.owner, "/Scripting", scripting, "loadScript", "(ss)",
                               (str(script), name))
        require(script_id >= 0, "could not load KWin window probe")
        try:
            self.call(self.owner, f"/Scripting/Script{script_id}", "org.kde.kwin.Script", "run")

            def received():
                context = self.glib.MainContext.default()
                while context.pending():
                    context.iteration(False)
                return self.snapshot_reply

            return until(received, CONTROL, "KWin did not return window identities")
        finally:
            self.call(self.owner, "/Scripting", scripting, "unloadScript", "(s)", (name,))


class Xwayland:
    def __init__(self, work, env, args):
        from Xlib import display, error

        # Keep the abstract listener reserved even if Xwayland exits before a control connects.
        self.listener = socket.socket(socket.AF_UNIX)
        while True:
            number = secrets.randbelow(40000) + 10000
            self.path = f"/tmp/.X11-unix/X{number}"
            if os.path.lexists(self.path):
                continue
            try:
                self.listener.bind("\0" + self.path)
                break
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
        self.listener.listen(32)
        authority = work / "Xauthority"
        authority.touch(mode=0o600)
        subprocess.run(["xauth", "-f", str(authority), "add", f":{number}",
                        "MIT-MAGIC-COOKIE-1", secrets.token_hex(16)], check=True, timeout=CONTROL)
        self.env = {**env, "DISPLAY": f"unix/:{number}", "XAUTHORITY": str(authority)}
        self.env.pop("WAYLAND_DISPLAY")
        self.process = subprocess.Popen(
            ["Xwayland", f":{number}", "-listenfd", str(self.listener.fileno()),
             "-nolisten", "tcp", "-auth", str(authority),
             "-geometry", f"{args.width}x{args.height}"],
            pass_fds=(self.listener.fileno(),))
        print(f"stand Xwayland PID={self.process.pid} DISPLAY={self.env['DISPLAY']}", flush=True)

        def connected():
            require(self.process.poll() is None, "Xwayland exited")
            self.guard()
            try:
                return display.Display(self.env["DISPLAY"])
            except (OSError, error.DisplayError):
                return None

        # python-xlib reads the cookie via XAUTHORITY as well as the explicit display.
        os.environ["XAUTHORITY"] = str(authority)
        try:
            self.display = until(connected, STARTUP, "Xwayland was not ready")
        finally:
            os.environ.pop("XAUTHORITY")
        require(peer_pid(self.display.display.socket) == os.getpid(),
                "X11 connection did not reach the stand listener")
        self.root = self.display.screen().root

    def guard(self):
        require(self.process.poll() is None and not os.path.lexists(self.path),
                "stand Xwayland endpoint lost or shadowed")

    def client_window(self, pid):
        from Xlib import X, error
        from Xlib.ext import res

        for window in self.root.query_tree().children:
            try:
                ids = self.display.res_query_client_ids(
                    [{"client": window.id, "mask": res.LocalClientPIDMask}]).ids
                if (any(item.value == [pid] for item in ids) and
                        window.get_attributes().map_state == X.IsViewable):
                    return window
            except error.BadWindow:
                continue
        return None

    def focused(self, window):
        from Xlib import X

        for _ in range(self.display.pending_events()):
            self.display.next_event()
        return (self.display.get_input_focus().focus == window and
                bool(window.get_attributes().your_event_mask & X.StructureNotifyMask))

    def pointer(self):
        return self.root.query_pointer().child

    def hit(self, window, x, y):
        return self.root.translate_coords(self.root, x, y).child == window

    def center(self, window):
        g = window.get_geometry()
        return g.x + g.width // 2, g.y + g.height // 2

    def run(self, *args):
        subprocess.run(["xdotool", *args], env=self.env, check=True, timeout=CONTROL)


def read_actions(path):
    arity = {"wait": 1, "key": 1, "text": 1, "utf8": 1, "move": 2, "relative": 2,
             "click": 1, "shot": 1, "refind": 0, "clipboard": 1, "clipboard-get": 1,
             "scale": 1, "press": 1, "release": 1, "window": 1}
    for number, line in enumerate(Path(path).read_text().splitlines(), 1):
        words = shlex.split(line, comments=True)
        if words:
            operation, *args = words
            require(arity.get(operation) == len(args) or words == ["move", "center"],
                    f"invalid stand action on line {number}")
            if operation == "wait":
                args = [float(args[0])]
                require(0 <= args[0] <= 60, f"invalid wait on line {number}")
            if operation == "scale":
                args = [float(args[0])]
                require(math.isfinite(args[0]) and args[0] > 0, f"invalid scale on line {number}")
            if operation in ("move", "relative") and args != ["center"]:
                args = [int(arg) for arg in args]
            if operation == "click":
                require(args[0] in BUTTONS, f"invalid click on line {number}")
            if operation == "window":
                require(args[0] in ("blur", "focus", "blink", "minimize", "restore"),
                        f"invalid window action on line {number}")
            yield operation, args


class Controls:
    def __init__(self, work, compositor, xwayland, client):
        self.work, self.kwin, self.x11, self.client = work, compositor, xwayland, client
        self.sender = None
        if not xwayland:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        self.clipboard_owner = None
        self.other = None
        self.find_window(STARTUP)

    def find_window(self, timeout):
        xwayland, client = self.x11, self.client
        surface_pid = xwayland.process.pid if xwayland else client.pid

        def focused_target():
            require(client.poll() is None, "client exited before its window was focused")
            active, _, _, _ = self.kwin.windows(self.work)
            if not active or active[0] != surface_pid:
                return None
            if not xwayland:
                return active, None
            xwayland.guard()
            window = xwayland.client_window(client.pid)
            return (active, window) if window else None

        surface, window = until(focused_target, timeout, "client window not found with KWin focus")
        if xwayland:
            # A rootful X server has no window manager to focus the selected window.
            from Xlib import X
            self.kwin.guard()
            # The subscription belongs to this window even if its XID is reused later.
            window.change_attributes(event_mask=X.StructureNotifyMask)
            window.set_input_focus(X.RevertToParent, X.CurrentTime)
            xwayland.display.sync()
            require(xwayland.focused(window), "X11 client did not gain keyboard focus")
        self.surface, self.window = surface, window
        print(f"stand target PID={client.pid} KWin window={surface[1]} "
              f"X11 window={window.id if window else '-'}", flush=True)

    def guard(self, kind, args):
        require(self.client.poll() is None, "client exited before input")
        mouse = kind in ("move", "relative", "click") or args[0] in BUTTONS
        destination = None
        if kind == "move" and not self.x11:
            destination = "center" if args == ["center"] else args
        active, pointer, hit, center = self.kwin.windows(self.work, destination)
        require(active == self.surface, "client surface lost KWin focus")
        if kind == "move" and args == ["center"]:
            args = self.x11.center(self.window) if self.x11 else center
        if mouse:
            require(pointer == self.surface, "pointer is outside the stand client surface")
            if not self.x11 and kind == "move":
                require(hit == self.surface, "move destination is outside the stand client surface")
        if self.x11:
            self.x11.guard()
            require(self.x11.client_window(self.client.pid) == self.window and
                    self.x11.focused(self.window), "X11 client window lost focus or disappeared")
            if mouse:
                require(self.x11.pointer() == self.window, "pointer is outside the X11 client")
            if kind == "move":
                require(self.x11.hit(self.window, *args), "move destination is outside the X11 client")
        self.kwin.guard()
        return args

    def clipboard(self, operation, value):
        if self.x11:
            env = self.x11.env
            put = ["xclip", "-quiet", "-selection", "clipboard", "-i"]
            get = ["xclip", "-selection", "clipboard", "-o"]
        else:
            env = os.environ
            put = ["wl-copy", "--foreground", "--type", "text/plain;charset=utf-8"]
            get = ["wl-paste", "--no-newline"]
        if operation == "clipboard":
            previous = self.clipboard_owner
            self.clipboard_owner = subprocess.Popen(put, stdin=subprocess.PIPE, env=env)
            with self.clipboard_owner.stdin as pipe:
                pipe.write(value.encode())
            if previous and previous.poll() is None:
                previous.terminate()
            until(lambda: subprocess.run(get, env=env, capture_output=True, timeout=CONTROL).stdout
                  == value.encode(), CONTROL, "clipboard did not acquire the requested text")
        else:
            result = subprocess.run(get, env=env, capture_output=True, check=True, timeout=CONTROL)
            Path(value).write_bytes(result.stdout)

    def window_action(self, action):
        """Move focus between the client and a helper window of this stand only."""
        if self.x11:
            from Xlib import X
            self.x11.guard()
            root, display = self.x11.root, self.x11.display
            if not self.other:
                self.other = root.create_window(0, 0, 40, 40, 0, X.CopyFromParent)
                self.other.map()
            for target in {"blur": (self.other,), "focus": (self.window,),
                           "blink": (self.other, self.window)}.get(action, ()):
                target.set_input_focus(X.RevertToParent, X.CurrentTime)
            if action == "minimize":
                self.window.unmap()
            if action == "restore":
                self.window.map()
                display.sync()
                self.window.set_input_focus(X.RevertToParent, X.CurrentTime)
            display.sync()
        else:
            if not self.other:
                self.other = subprocess.Popen(["kdialog", "--msgbox", "stand"],
                                              env={**os.environ, "QT_QPA_PLATFORM": "wayland"})
            source = f"""
const client = workspace.windowList().find(w => String(w.internalId) == {json.dumps(self.surface[1])});
const other = workspace.windowList().find(w => w.pid == {self.other.pid});
if (other) {{
    other.frameGeometry = {{x: 0, y: 0, width: 200, height: 100}};
    const action = {json.dumps(action)};
    if (action == "minimize" || action == "restore") client.minimized = action == "minimize";
    if (action == "blur" || action == "blink") workspace.activeWindow = other;
    if (action != "blur" && action != "minimize") workspace.activeWindow = client;
}}
"""
            until(lambda: self.kwin.evaluate(self.work, source, "Boolean(other)")[0],
                  CONTROL, "helper window did not appear")
        print(f"stand window {action}", flush=True)

    def scale(self, factor):
        env = {**os.environ, "QT_QPA_PLATFORM": "wayland", "KSCREEN_BACKEND_INPROCESS": "1"}

        def doctor(*args):
            self.kwin.guard()
            return subprocess.check_output(["kscreen-doctor", *args], env=env, timeout=CONTROL)

        def output():
            outputs = [device for device in json.loads(doctor("--json"))["outputs"]
                       if device["connected"] and device["enabled"]]
            require(len(outputs) == 1, "scale requires a single active stand output")
            return outputs[0]

        before = output()
        doctor(f"output.{int(before['id'])}.scale.{factor}")
        after = output()
        require(after["id"] == before["id"] and after["scale"] == factor,
                "stand output did not accept the requested scale")
        print(f"stand output {after['name']} scale {before['scale']} -> {after['scale']}", flush=True)

    def run(self, operation, args):
        if operation == "wait":
            time.sleep(args[0])
            return
        if operation == "refind":
            self.find_window(CONTROL)
            return
        if operation == "scale":
            self.scale(args[0])
            return
        if operation == "window":
            self.window_action(args[0])
            return
        if operation == "shot":
            from PIL import Image

            self.kwin.guard()
            output, fresh = map(Path, args)
            subprocess.run(["spectacle", "--fullscreen", "--background", "--nonotify", "--pointer",
                            "--output", str(fresh)],
                           env={**os.environ, "QT_QPA_PLATFORM": "wayland"},
                           check=True, timeout=CONTROL)
            try:
                with fresh.open("rb") as png:
                    with Image.open(png, formats=("PNG",)) as image:
                        image.verify()
                    # Pillow stops verification before the IEND checksum.
                    png.seek(-12, os.SEEK_END)
                    require(png.read(12) == b"\0\0\0\0IEND\xaeB\x60\x82", "invalid PNG end chunk")
                    with Image.open(png, formats=("PNG",)) as image:
                        image.load()
            except SyntaxError as error:
                raise RuntimeError(f"invalid screenshot PNG: {error}") from error
            fresh.replace(output)
            return
        if operation in ("clipboard", "clipboard-get"):
            self.guard(operation, args)
            self.clipboard(operation, args[0])
            return
        if self.x11:
            if operation == "text":
                for char in args[0]:
                    self.guard(operation, [char])
                    print("stand input attempt x11 text", flush=True)
                    self.x11.run("type", "--clearmodifiers", "--", char)
                return

            def command():
                if operation == "key":
                    return "key", "--clearmodifiers", *args
                if operation == "click":
                    return "click", str(BUTTONS.index(args[0]) + 1)
                if operation in ("press", "release"):
                    state = "down" if operation == "press" else "up"
                    if args[0] in BUTTONS:
                        return f"mouse{state}", str(BUTTONS.index(args[0]) + 1)
                    return f"key{state}", *args
                return ("mousemove" if operation == "move" else "mousemove_relative",
                        "--", *map(str, args))

            require(operation != "utf8", "one UTF-8 event requires the Wayland EIS path")
            args = self.guard(operation, args)
            print(f"stand input attempt x11 {operation}", flush=True)
            self.x11.run(*command())
            return

        from nested_kwin_eis import ABSOLUTE, BUTTON, KEYBOARD, RELATIVE, TEXT, Sender

        self.kwin.guard()
        if self.sender is None:
            self.sender = Sender(self.kwin)
        cap = {"move": ABSOLUTE, "relative": RELATIVE, "click": BUTTON, "key": KEYBOARD,
               "text": KEYBOARD, "utf8": TEXT}.get(operation) or (
                   BUTTON if args[0] in BUTTONS else KEYBOARD)
        device = self.sender.prepare(cap)

        def guarded_args():
            operands = self.guard(operation, args)
            print(f"stand input attempt wayland {operation}", flush=True)
            return operands

        self.sender.send(operation, device, args, guarded_args)


def check_driver(log, driver):
    expected = f"Using SDL video driver: {driver}"
    match = None
    for line in log.read_text(errors="replace").splitlines():
        if line.startswith("Using SDL video driver:"):
            require(line == expected, f"unexpected SDL driver: {line}")
            match = line
    return match


def wait_for_driver(log, driver, process):
    def reported():
        if line := check_driver(log, driver):
            return line
        require(process.poll() is None, "client exited before reporting its SDL driver")

    print(until(reported, STARTUP, "client did not report its SDL driver"), flush=True)


def session(work):
    status = 1
    try:
        args = argparse.Namespace(**json.loads((work / "options.json").read_text()))
        actions = args.actions or []
        compositor = Compositor()
        env = {**os.environ, "SDL_VIDEODRIVER": args.driver,
               "SDL_AUDIODRIVER": "dummy", "ALSOFT_DRIVERS": "null"}
        xwayland = Xwayland(work, env, args) if args.driver == "x11" else None
        if xwayland:
            env = xwayland.env
        with open(args.log, "wb", buffering=0) as log:
            process = subprocess.Popen([*args.client, "+set", "s_enable", "0",
                                        "+set", "homedir", os.environ["HOME"], "+set", "sys_console", "1"],
                                       env=env, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT)
        print(f"stand client PID={process.pid}", flush=True)
        client_log = Path(args.log)
        wait_for_driver(client_log, args.driver, process)
        controls = Controls(work, compositor, xwayland, process) if actions else None
        (work / "ready").touch()
        print("stand ready", flush=True)
        for operation, operands in actions:
            controls.run(operation, operands)
        result = process.wait()
        require(check_driver(client_log, args.driver), "client did not report its SDL driver")
        status = result
    finally:
        (work / "status").write_text(str(status))
    return status


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--session"]:
            sys.exit(session(Path(sys.argv[2])))
        sys.exit(supervise(options))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"nested-kwin: {error}")
