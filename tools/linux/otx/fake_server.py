#!/usr/bin/env python3
"""Stand-in for a local bot server. Select a fault via OTX_FAKE_MODE."""
import json
import os
from pathlib import Path
import socket
import struct
import sys
import time


def inherited_fds():
    # Listing /proc/self/fd also shows the directory reader's now-closed fd.
    return {entry.name: os.readlink(entry) for entry in Path("/proc/self/fd").iterdir()
            if entry.is_symlink()}


def setting(name):
    for i, arg in enumerate(sys.argv[:-2]):
        if arg == "+set" and sys.argv[i + 1] == name:
            return sys.argv[i + 2]
    raise ValueError(f"missing +set {name}")


def main():
    print("fds:", json.dumps(inherited_fds()), flush=True)
    with socket.socket(fileno=int(setting("otx_ipc_fd"))) as channel, \
            channel.makefile("rb") as stream, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        mode = os.environ.get("OTX_FAKE_MODE", "normal")
        if mode in {"silent", "silent-status"}:
            udp.bind((setting("net_ip"), int(setting("net_port"))))
        ready = False
        snapshot = json.loads(Path(setting("otx_ipc_snapshot")).read_bytes())
        values = snapshot["values"]
        while header := stream.read(4):
            request = json.loads(stream.read(struct.unpack("<I", header)[0]))
            op = request["op"]
            print("request:", op, flush=True)
            assert request["session"] == snapshot["session"]
            if mode == "silent" and op != "session_action":
                continue
            if mode in {"oversize", "oversize-exit"}:
                channel.sendall(struct.pack("<I", (4 << 20) + 1))
                if mode == "oversize-exit":
                    return
                mode = "silent"
                continue
            if mode == "truncated":
                channel.sendall(struct.pack("<I", 32) + b"{")
                channel.shutdown(socket.SHUT_WR)
                mode = "silent"
                continue
            if op == "capabilities":
                ranges = {"incompatible": [99, 100], "malformed-version": [1.5, 1.5]}
                result = {"ipc": ranges.get(mode, [1, 1])}
            elif op == "get_status":
                if mode == "silent-status" and ready:
                    continue
                result = {"snapshot": {"status": "applied"}, "settings_generation": 1}
            elif op == "get_settings":
                ready = True
                if mode.startswith("delayed-"):
                    gate = Path(os.environ["OTX_FAKE_GATE"])
                    while not gate.exists():
                        time.sleep(0.02)
                result = {"values": values.copy(), "settings_generation": 1}
                if mode in {"mismatch", "delayed-mismatch"}:
                    result["values"][next(iter(values))] = "unexpected setting"
            elif op == "session_action" and request["args"]["action"] == "stop":
                result = {"status": "accepted"}
            else:
                raise ValueError(f"unexpected operation {op}")
            body = json.dumps(dict(v=1, id=request["id"], ok=True, result=result)).encode()
            frame = struct.pack("<I", len(body)) + body
            try:
                if mode == "fragmented":
                    for index, byte in enumerate(frame):
                        channel.sendall(bytes([byte]))
                        if index < 4:
                            time.sleep(0.01)
                else:
                    channel.sendall(frame)
            except BrokenPipeError:
                return
            if op == "session_action":
                return


if __name__ == "__main__":
    main()
