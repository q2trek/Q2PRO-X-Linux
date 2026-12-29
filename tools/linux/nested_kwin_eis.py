"""A libei sender on the stand's already verified D-Bus connection."""
import ctypes as c
import select
import time

from evdev import ecodes


RELATIVE, ABSOLUTE, KEYBOARD, BUTTON, TEXT = (1, 2, 4, 32, 64)
KEY_NAMES = {"RETURN": "ENTER", "GRAVE": "GRAVE", "ESCAPE": "ESC",
             "CTRL": "LEFTCTRL", "SHIFT": "LEFTSHIFT", "ALT": "LEFTALT",
             "SUPER": "LEFTMETA", "PAGE_UP": "PAGEUP", "PAGE_DOWN": "PAGEDOWN"}
US = dict(zip(" `-=[]\\;',./", ("SPACE", "GRAVE", "MINUS", "EQUAL", "LEFTBRACE",
                              "RIGHTBRACE", "BACKSLASH", "SEMICOLON", "APOSTROPHE",
                              "COMMA", "DOT", "SLASH"), strict=True))
SHIFTED = dict(zip('~!@#$%^&*()_+{}|:"<>?', '`1234567890-=[]\\;\',./', strict=True))


def keycode(name):
    name = name.upper()
    return ecodes.ecodes[f"KEY_{KEY_NAMES.get(name, name)}"]


class Sender:
    def __init__(self, compositor):
        gio, glib = compositor.gio, compositor.glib
        api = "org.kde.KWin.EIS.RemoteDesktop"
        reply, fds = compositor.bus.call_with_unix_fd_list_sync(
            compositor.owner, "/org/kde/KWin/EIS/RemoteDesktop", api, "connectToEIS",
            glib.Variant("(i)", (3,)), None, gio.DBusCallFlags.NO_AUTO_START,
            1000, None, None)
        fd = fds.get(reply.unpack()[0])
        self.bus = compositor.bus  # KWin revokes the EIS context when this connection closes.
        self.lib = c.CDLL("libei.so.1")
        ptr, uint, integer, flag, real = c.c_void_p, c.c_uint32, c.c_int, c.c_bool, c.c_double
        signatures = {
            "new_sender": (ptr, ptr), "configure_name": (None, ptr, c.c_char_p),
            "setup_backend_fd": (integer, ptr, integer), "get_fd": (integer, ptr),
            "dispatch": (None, ptr), "get_event": (ptr, ptr), "now": (c.c_uint64, ptr),
            "event_get_type": (integer, ptr), "event_type_to_string": (c.c_char_p, integer),
            "event_get_seat": (ptr, ptr), "event_get_device": (ptr, ptr),
            "event_unref": (ptr, ptr), "seat_bind_capabilities": (None, ptr),
            "device_ref": (ptr, ptr), "device_unref": (ptr, ptr),
            "device_has_capability": (flag, ptr, integer),
            "device_start_emulating": (None, ptr, uint),
            "device_frame": (None, ptr, c.c_uint64),
            "device_keyboard_key": (None, ptr, uint, flag),
            "device_pointer_motion": (None, ptr, real, real),
            "device_pointer_motion_absolute": (None, ptr, real, real),
            "device_button_button": (None, ptr, uint, flag),
            "device_text_utf8": (None, ptr, c.c_char_p),
        }
        for name, (result, *arguments) in signatures.items():
            func = getattr(self.lib, f"ei_{name}", None)
            if func is None and name == "device_text_utf8":
                continue
            func.restype, func.argtypes = result, arguments
            setattr(self, name, func)
        self.context = self.new_sender(None)
        if not self.context:
            raise RuntimeError("could not create EIS sender")
        self.configure_name(self.context, b"q2prox-nested-kwin")
        if self.setup_backend_fd(self.context, fd) < 0:
            raise RuntimeError("could not connect EIS sender")
        self.devices = {}
        self.sequence = 0

    def drain(self):
        self.dispatch(self.context)
        while event := self.get_event(self.context):
            try:
                kind = self.event_type_to_string(self.event_get_type(event))
                if kind == b"EI_EVENT_DISCONNECT":
                    raise RuntimeError("stand EIS disconnected")
                if kind == b"EI_EVENT_SEAT_ADDED":
                    seat = self.event_get_seat(event)
                    self.seat_bind_capabilities(seat, RELATIVE, ABSOLUTE, KEYBOARD, BUTTON, TEXT,
                                                c.c_void_p())
                if kind == b"EI_EVENT_DEVICE_RESUMED":
                    device = self.event_get_device(event)
                    for cap in (RELATIVE, ABSOLUTE, KEYBOARD, BUTTON, TEXT):
                        previous = self.devices.get(cap)
                        if previous != device and self.device_has_capability(device, cap):
                            # Each capability slot owns one reference, even for a shared device.
                            self.devices[cap] = self.device_ref(device)
                            if previous is not None:
                                self.device_unref(previous)
                    self.sequence += 1
                    self.device_start_emulating(device, self.sequence)
                if kind in (b"EI_EVENT_DEVICE_PAUSED", b"EI_EVENT_DEVICE_REMOVED"):
                    device = self.event_get_device(event)
                    for cap, held in tuple(self.devices.items()):
                        if held == device:
                            self.device_unref(self.devices.pop(cap))
            finally:
                self.event_unref(event)

    def prepare(self, capability):
        deadline = time.monotonic() + 3
        while True:
            self.drain()
            if capability in self.devices:
                return self.devices[capability]
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.get_fd(self.context)], [], [], remaining)[0]:
                raise RuntimeError(f"stand EIS capability {capability} unavailable")

    def send(self, operation, device, args, guarded_args):
        def frame():
            self.device_frame(device, self.now(self.context))

        def chord(codes):
            for code in codes:
                self.device_keyboard_key(device, code, True)
                frame()
            for code in reversed(codes):
                self.device_keyboard_key(device, code, False)
                frame()

        if operation == "text":
            chords = []
            for char in args[0]:
                lower = SHIFTED.get(char, char.lower())
                codes = [keycode("shift")] if char.isupper() or char in SHIFTED else []
                chords.append([*codes, keycode(US.get(lower, lower))])
            for codes in chords:
                guarded_args()
                chord(codes)
            return

        args = guarded_args()
        if operation == "key":
            chord([keycode(name) for name in args[0].split("+")])
        elif operation == "utf8":
            self.device_text_utf8(device, args[0].encode())
        elif operation == "move":
            self.device_pointer_motion_absolute(device, *args)
        elif operation == "relative":
            self.device_pointer_motion(device, *args)
        elif operation in ("press", "release"):
            pressed = operation == "press"
            if args[0] in ("left", "middle", "right"):
                self.device_button_button(device, ecodes.ecodes[f"BTN_{args[0].upper()}"], pressed)
            else:
                self.device_keyboard_key(device, keycode(args[0]), pressed)
        elif operation == "click":
            button = ecodes.ecodes[f"BTN_{args[0].upper()}"]
            self.device_button_button(device, button, True)
            frame()
            self.device_button_button(device, button, False)
        frame()
