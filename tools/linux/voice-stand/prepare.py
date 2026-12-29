#!/usr/bin/env python3
"""Loopback-only test double for the voice preparation service."""

import base64
import hashlib
import hmac
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer


KEY = "voice-stand"
SECRET = b"voice-stand-test-only-not-a-real-secret"
ROOM = "voice-stand"
RELAY = "ws://127.0.0.1:7880"
HTTP = "http://127.0.0.1"


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def signature(body):
    return b64(hmac.digest(SECRET, body, hashlib.sha256))


def token(identity, grant):
    claims = {"iss": KEY, "sub": identity, "exp": int(time.time()) + 600, "video": grant}
    encoded = b64(json.dumps(claims, separators=(",", ":")).encode())
    body = b"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." + encoded
    return (body + b"." + signature(body)).decode()


class Prepare(BaseHTTPRequestHandler):
    def reply(self, status, data):
        body = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200 if self.path == "/health" else 404, {})

    def do_POST(self):
        if self.path != "/voice/prepare":
            self.reply(404, {"error": "unknown endpoint"})
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 2048:
                raise ValueError("invalid length")
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError("expected an object")
            player = request["player_name"]
            if (request["api_version"] != 1 or request["room_mode"] != "manual"
                    or request["manual_room"] != ROOM or not isinstance(player, str)
                    or not player or len(player) > 40):
                raise ValueError("invalid test player or room")
        except (ValueError, KeyError, TypeError):
            self.reply(400, {"error": "unexpected test request"})
            return

        grant = {"roomJoin": True, "room": ROOM, "canPublish": True, "canSubscribe": True}
        jwt = token(player, grant)
        if len(jwt) >= 512:
            self.reply(400, {"error": "test token is too long"})
            return
        print(json.dumps(request), flush=True)
        self.reply(200, {"relay_url": self.server.relay, "room_name": ROOM, "token": jwt})


if __name__ == "__main__":
    port, relay = sys.argv[1:]
    with HTTPServer(("127.0.0.1", int(port)), Prepare) as server:
        server.relay = relay
        server.serve_forever()
