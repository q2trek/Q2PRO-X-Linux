#!/usr/bin/env python3
"""Stage a public runtime from a verified Linux release built with voice and local bots at HEAD."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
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


def check_dependencies(name, dynamic):
    release.require_dynamic_elf(name, subprocess.CompletedProcess([], 0, dynamic))


def files(full):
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
        name = f"licenses/{notice}"
        expected = blob(f"tools/linux/licenses/{notice}")
        yield name, checked(full, name, hashlib.sha256(expected).hexdigest())

    media = json.loads(blob(release.MEDIA_MANIFEST))
    for sdk, libraries in ((release.FFMPEG, release.FFMPEG_LINK_NAMES.values()),
                           (release.LIVEKIT, release.LIVEKIT_LIBRARIES)):
        for library in libraries:
            name = f"lib/{library}"
            yield name, checked(full, name, media[sdk][name])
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


def check_archive(archive, digest):
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("archive: invalid SHA-256")
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != digest:
            raise ValueError("archive: SHA-256 mismatch")
        source.seek(0)
        with tarfile.open(fileobj=source, mode="r:gz") as tar:
            members = tar.getmembers()
            roots = {member.name.split("/", 1)[0] for member in members if member.name}
            if len(roots) != 1:
                raise ValueError("archive: expected one top-level directory")
            root = roots.pop()
            verified = {}
            for name in ("BUILD_INFO.txt", *release.game_elfs(True)):
                matches = [member for member in members if member.name == f"{root}/{name}"]
                if len(matches) != 1 or not matches[0].isfile():
                    raise ValueError(f"archive: invalid {name}")
                verified[name] = hashlib.sha256(tar.extractfile(matches[0]).read()).hexdigest()
            return verified


def stage(full, output, archive, digest):
    full = full.resolve(strict=True)
    if output.exists() or output.is_symlink() or full in output.resolve().parents:
        raise ValueError("output must be a new directory outside the input tree")
    verified = check_archive(archive, digest)
    inventory = {}
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        root = Path(temp)
        for name, data in files(full):
            release.require_relative_name(name)
            if name in verified and hashlib.sha256(data).hexdigest() != verified[name]:
                raise ValueError(f"{name}: differs from verified archive")
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as target:
                target.write(data)
            if name in release.game_elfs(True):
                env = {**os.environ, "LC_ALL": "C"}
                dynamic = subprocess.run(["readelf", "-dW", path], env=env, capture_output=True, check=True)
                check_dependencies(name, dynamic.stdout)
                versions = subprocess.run(["readelf", "-VW", path], env=env, capture_output=True, check=True)
                release.glibc_version(name, versions.returncode, versions.stdout)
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
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    args = parser.parse_args()
    try:
        for name, digest in sorted(stage(args.full, args.output, args.archive, args.archive_sha256).items()):
            print(f"{digest}  {name}")
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, release.ReleaseError, tarfile.TarError) as error:
        parser.exit(1, f"stage: {error}\n")
