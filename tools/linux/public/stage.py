#!/usr/bin/env python3
"""Stage a public runtime from a verified Linux release built without voice at HEAD."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PUBLIC = Path(__file__).resolve().parent
REPO = PUBLIC.parents[2]
sys.path.insert(0, str(PUBLIC.parent))
import release

# Generated notices have no standalone digest in the runtime or media manifests.
NOTICES = {
    "licenses/hdr-codecs/libjpeg-turbo/simd/jsimdext-NOTICE.txt":
        "b4b51bc6ee72244460f69e7359338be4cfec5dfa3dd0226b5b5343b60f9b6e92",
    "licenses/jsmn/LICENSE": "3c7021a930b82f9bc3773bf93802bdf5f92f352d6eda6fca9db85f9f00ccbc45",
    "licenses/libjpeg-turbo/LICENSE.md": "96f5b328adbb78eeaaec6980d73fd558cb1e4d62560ed615646bc3cf5e532430",
    "licenses/libjpeg-turbo/README.ijg": "75815e3bf6484201a3c3d17a1bbf10f2e8e3237f84df10a2357ea896db2a81d6",
}


def read(root, name):
    release.require_relative_name(name)
    path = root / name
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"{path}: expected a regular file without symbolic links")
    return path.read_bytes()


def checked(root, name, digest, text=False):
    data = read(root, name)
    if hashlib.sha256(data.replace(b"\r\n", b"\n") if text else data).hexdigest() != digest:
        raise ValueError(f"{name}: SHA-256 mismatch")
    return data


def layout_files(full, rows, tracked):
    for row in rows:
        name = row["dist"]
        if row["from"] != "repo" or name == release.SIMD_NOTICE_SOURCE:
            continue
        if name.startswith("licenses/hdr-codecs/"):
            if Path(name).name not in {"LICENSE", "LICENSE.md", "LICENSE-fast_float",
                                       "LICENSE-APACHE", "LICENSE-MIT", "PATENTS",
                                       "README.md", "README.ijg"}:
                raise ValueError(f"{name}: unexpected codec notice")
        else:
            if row["path"] not in tracked:
                continue
            if (not name.startswith("baseq2/q2pro-x/") or
                    Path(name).suffix not in {".cfg", ".menu", ".menu2", ".ru", ".modhelp",
                                              ".txt", ".json", ".q2draw", ".q2sv"}):
                raise ValueError(f"{name}: unexpected tracked runtime file")
        text = row.get("text", False)
        yield name, checked(full, name, row["sha256_lf" if text else "sha256"], text)


def check_dependencies(dynamic):
    needed = set(re.findall(rb"\(NEEDED\)[^\n]*?\[([^\]]+)\]", dynamic))
    if any(b"livekit" in library.lower() for library in needed):
        raise ValueError("Q2PRO-X links LiveKit, rebuild with --without-voice")
    for library in release.FFMPEG_LINK_NAMES.values():
        if library.encode() not in needed:
            raise ValueError(f"Q2PRO-X: missing dependency {library}")


def files(full):
    if any(full.glob("liblivekit*.so*")) or any((full / "lib").glob("liblivekit*.so*")):
        raise ValueError("LiveKit library present, rebuild with --without-voice")
    git, _ = release.git_context(REPO)
    sha = git.text(REPO, "rev-parse", "--verify", "HEAD^{commit}")

    def blob(path):
        return git.run(REPO, "show", f"{sha}:{path}").stdout

    layout = json.loads(blob("tools/runtime_layout.json"))
    tracked = set(git.text(REPO, "ls-tree", "-r", "--name-only", "-z", sha).split("\0"))
    info = read(full, "BUILD_INFO.txt")
    date = git.text(REPO, "show", "-s", "--format=%cI", sha)
    prefix = (f"Commit: {sha}\nVersion: {layout['product']}\nCommit date: {date}\n"
              f"Base image: {release.BASE_IMAGE}@sha256:").encode()
    if not re.fullmatch(re.escape(prefix) + rb"[0-9a-f]{64}\n", info):
        raise ValueError("BUILD_INFO.txt does not match the release at HEAD")
    yield "BUILD_INFO.txt", info
    version = release.version_from_commit(git, REPO, sha).strip()
    for name in release.GAME_BINARIES:
        data = read(full, name)
        if not data.startswith(b"\x7fELF\x02\x01") or data[18:20] != b"\x3e\0":
            raise ValueError(f"{name}: expected an x86-64 ELF binary")
        if name == "Q2PRO-X" and version + b"\0" not in data:
            raise ValueError(f"{name}: expected version {version!r}")
        yield name, data

    yield from layout_files(full, layout["files"], tracked)
    for name, digest in NOTICES.items():
        yield name, checked(full, name, digest)
    yield "LICENSE", blob("LICENSE")
    yield "q2pro-x.png", blob("tools/linux/q2pro-x.png")
    for notice in release.MEDIA_NOTICES:
        if notice.startswith("ffmpeg/"):
            yield f"licenses/{notice}", blob(f"tools/linux/licenses/{notice}")

    media = json.loads(blob(release.MEDIA_MANIFEST))
    for library in release.FFMPEG_LINK_NAMES.values():
        name = f"lib/{library}"
        yield name, checked(full, name, media[release.FFMPEG][name])
    name = f"third-party-sources/{release.FFMPEG_SOURCE}"
    yield name, checked(full, name, media[release.FFMPEG_SOURCE])

    for name in ("README.md", "README_RU.md"):
        data = blob(f"tools/linux/public/{name}")
        if release.IJG_NOTICE not in data:
            raise ValueError(f"{name}: missing IJG notice")
        yield name, data
    launcher = "tools/linux/public/q2prox"
    if not git.text(REPO, "ls-tree", sha, "--", launcher).startswith("100755 blob "):
        raise ValueError(f"{launcher}: expected an executable in the release commit")
    yield "q2prox", blob(launcher)


def stage(full, output):
    full = full.resolve(strict=True)
    if output.exists() or output.is_symlink() or full in output.resolve().parents:
        raise ValueError("output must be a new directory outside the input tree")
    inventory = {}
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        root = Path(temp)
        for name, data in files(full):
            release.require_relative_name(name)
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as target:
                target.write(data)
            if name == "Q2PRO-X":
                dynamic = subprocess.check_output(["readelf", "-dW", path], env={**os.environ, "LC_ALL": "C"})
                check_dependencies(dynamic)
            path.chmod(0o755 if name in (*release.GAME_BINARIES, "q2prox") else 0o644)
            inventory[name] = hashlib.sha256(data).hexdigest()
        for path in root.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
        root.chmod(0o755)
        root.rename(output)
    return inventory


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("full", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        for name, digest in sorted(stage(args.full, args.output).items()):
            print(f"{digest}  {name}")
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, release.ReleaseError) as error:
        parser.exit(1, f"stage: {error}\n")
