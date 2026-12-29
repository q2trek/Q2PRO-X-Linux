#!/usr/bin/env python3
"""Serve test packages in GitHub release format on loopback."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
from urllib.request import urlopen


def release_catalog(root, url):
    releases, assets = [], {}
    for folder in sorted(root.glob("release-*"), reverse=True):
        entries = []
        for path in sorted(folder.glob("*.otxpkg.json")):
            descriptor = json.loads(path.read_bytes())
            archive = descriptor["archive"]
            binary = folder / archive["name"]
            if binary.parent != folder or not binary.is_file():
                raise ValueError("missing or invalid archive")
            # The size fixture advertises a consistent release and descriptor;
            # only the actual archive response has the wrong length.
            for file, size in ((path, path.stat().st_size), (binary, archive["size"])):
                route = f"/assets/{folder.name}/{file.name}"
                assets[route] = file
                entries.append(dict(name=file.name, size=size, state="uploaded",
                                    browser_download_url=url + route))
        if entries:
            releases.append(dict(tag_name=folder.name, draft=False, prerelease=False, assets=entries))
    return json.dumps(releases).encode(), assets


def make_server(root, log, port=0, list_delay=0, archive_delay=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *values):
            with log.open("a", encoding="utf-8") as out:
                print(fmt % values, file=out)

        def do_GET(self):
            if self.path == "/releases?per_page=30":
                data = catalog
                delay = list_delay
            elif self.path in assets:
                path = assets[self.path]
                data = path.read_bytes()
                delay = archive_delay if path.suffix == ".zip" else 0
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                for start in range(0, len(data), 65536):
                    if delay:
                        time.sleep(delay)
                    self.wfile.write(data[start:start + 65536])
            except (BrokenPipeError, ConnectionResetError):
                return

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    catalog, assets = release_catalog(root, f"http://127.0.0.1:{server.server_port}")
    return server


def self_test(scratch):
    with tempfile.TemporaryDirectory(dir=scratch) as name:
        root = Path(name)
        folder = root / "release-1"
        folder.mkdir()
        (folder / "test.zip").write_bytes(b"fixture")
        (folder / "test.otxpkg.json").write_text(json.dumps(
            dict(archive=dict(name="test.zip", size=7))))
        log = root / "http.log"
        with make_server(root, log) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                with urlopen(url + "/releases?per_page=30", timeout=5) as reply:
                    listing = json.load(reply)
                assert [e["name"] for e in listing[0]["assets"]] == ["test.otxpkg.json", "test.zip"]
                with urlopen(listing[0]["assets"][1]["browser_download_url"], timeout=5) as reply:
                    assert reply.read() == b"fixture"
                assert "GET /releases?per_page=30 " in log.read_text()
                assert "GET /assets/release-1/test.zip " in log.read_text()
            finally:
                server.shutdown()
                thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--log", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--list-delay", type=float, default=0, help="seconds per list chunk")
    parser.add_argument("--archive-delay", type=float, default=0, help="seconds per archive chunk")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--scratch", type=Path, help="parent directory for the self-test")
    args = parser.parse_args()
    if args.self_test:
        self_test(args.scratch)
    elif args.root and args.log:
        if min(args.list_delay, args.archive_delay) < 0:
            parser.error("delays must be nonnegative")
        with make_server(args.root, args.log, args.port, args.list_delay, args.archive_delay) as server:
            print(f"http://127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
    else:
        parser.error("--root and --log are required")


if __name__ == "__main__":
    main()
