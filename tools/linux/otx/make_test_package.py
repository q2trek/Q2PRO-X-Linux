#!/usr/bin/env python3
"""Build a test release outside the client checkout from a supplied local kit."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import zipfile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(doc):
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode()


def verify(descriptor):
    doc = json.loads(descriptor.read_bytes())
    archive = doc["archive"]
    path = descriptor.with_name(archive["name"])
    data = path.read_bytes()
    if len(data) != archive["size"] or digest(data) != archive["sha256"]:
        raise ValueError("archive size or SHA-256 differs from descriptor")
    with zipfile.ZipFile(path) as package:
        manifest = json.loads(package.read("manifest.json"))
        for key in ("package_id", "release_seq", "version", "channel", "os", "arch", "host", "requires"):
            if manifest[key] != doc[key]:
                raise ValueError(f"{key} differs between descriptor and manifest")
        names = {"manifest.json"}
        for entry in manifest["files"]:
            name = entry["path"]
            data = package.read(name)
            if len(data) != entry["size"] or digest(data) != entry["sha256"]:
                raise ValueError(f"{name} differs from manifest")
            names.add(name)
        entries = package.infolist()
        if len(entries) != len(names) or {e.filename for e in entries} != names:
            raise ValueError("archive contains unexpected or repeated entries")
        if any(not stat.S_ISREG(e.external_attr >> 16) for e in entries):
            raise ValueError("archive contains a non-regular file")


def make_package(args):
    kit = args.kit.resolve(strict=True)
    output = args.output.resolve()
    checkout = Path(__file__).resolve().parents[3]
    if output.is_relative_to(checkout) or output.is_relative_to(kit):
        raise ValueError("output must be outside the client checkout and input kit")
    original = (kit / "manifest.json").read_bytes()
    manifest = json.loads(original)
    if args.original:
        ident = manifest["package_id"]
        if (not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,63}", ident)
                or type(manifest["release_seq"]) is not int or manifest["release_seq"] <= 0
                or manifest["os"] != "linux" or manifest["arch"] != "x86_64"
                or not manifest["channel"] or not manifest["version"]):
            raise ValueError("invalid Linux kit metadata")
        descriptor = {k: v for k, v in manifest.items() if k != "files"}
    else:
        ident = f"otx-test-{args.asset_os}-{args.release}"
        manifest.update(package_id=ident, version=f"test-{args.release}", channel="release",
                        release_seq=args.release, os=args.manifest_os or args.asset_os,
                        arch=args.manifest_arch)
        descriptor = {k: manifest[k] for k in ("format", "format_version", "product",
                      "package_id", "version", "release_seq", "channel", "os", "arch",
                      "host", "requires")}
        descriptor.update(os=args.descriptor_os or args.asset_os, arch=args.descriptor_arch)
    folder = output / f"release-{manifest['release_seq']}"
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{ident}_{args.asset_os}-x86_64"
    archive = folder / f"{stem}.zip"
    server = manifest["runtime"]["dedicated"]
    other = next(e["path"] for e in manifest["files"] if e["path"] != server)

    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as package:
        for entry in manifest["files"]:
            name = entry["path"]
            rel = PurePosixPath(name)
            if rel.is_absolute() or ".." in rel.parts or not (kit / name).resolve().is_relative_to(kit):
                raise ValueError("manifest path is outside the kit")
            data = (kit / name).read_bytes()
            if len(data) != entry["size"] or digest(data) != entry["sha256"]:
                raise ValueError(f"{name} differs from input manifest")
            mode = stat.S_IFREG | 0o644
            if name == server and args.defect == "failing-server":
                data = b"#!/bin/sh\nexit 1\n"
                entry.update(size=len(data), sha256=digest(data))
                manifest["runtime"]["dedicated_sha256"] = entry["sha256"]
            if name == other and args.defect == "member-hash":
                data = bytes([data[0] ^ 1]) + data[1:]
            if name == other and args.defect == "extra-executable":
                mode = stat.S_IFREG | 0o755
            member = zipfile.ZipInfo(name)
            member.create_system = 3
            member.external_attr = mode << 16
            package.writestr(member, data, compress_type=zipfile.ZIP_DEFLATED)
        member = zipfile.ZipInfo("manifest.json")
        member.create_system = 3
        member.external_attr = (stat.S_IFREG | 0o644) << 16
        package.writestr(member, original if args.original else json_bytes(manifest))
        if args.defect == "extra-file":
            package.writestr("unexpected.txt", b"extra")
        if args.defect == "symlink":
            member = zipfile.ZipInfo("unexpected-link")
            member.create_system = 3
            member.external_attr = (stat.S_IFLNK | 0o777) << 16
            package.writestr(member, server)

    data = archive.read_bytes()
    descriptor["archive"] = dict(name=archive.name, size=len(data), sha256=digest(data))
    if args.defect == "archive-size":
        descriptor["archive"]["size"] += 1
    if args.defect == "archive-hash":
        with archive.open("r+b") as output_file:
            offset = len(data) // 2
            output_file.seek(offset)
            output_file.write(bytes([data[offset] ^ 1]))
    path = folder / f"{stem}.otxpkg.json"
    path.write_bytes(json_bytes(descriptor))
    if args.original:
        verify(path)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kit", type=Path)
    parser.add_argument("--output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--release", type=int)
    mode.add_argument("--original", action="store_true",
                      help="package the original Linux manifest without fixture overrides")
    mode.add_argument("--verify", type=Path, metavar="DESCRIPTOR")
    parser.add_argument("--asset-os", choices=("linux", "windows"), default="linux")
    parser.add_argument("--descriptor-os")
    parser.add_argument("--descriptor-arch", default="x86_64")
    parser.add_argument("--manifest-os")
    parser.add_argument("--manifest-arch", default="x86_64")
    parser.add_argument("--defect", choices=("archive-hash", "archive-size", "member-hash",
                        "extra-file", "symlink", "extra-executable", "failing-server"))
    args = parser.parse_args()
    if args.original and (args.asset_os != "linux" or args.manifest_arch != "x86_64"
                          or args.descriptor_arch != "x86_64" or args.manifest_os
                          or args.descriptor_os or args.defect):
        parser.error("--original does not allow fixture overrides")
    try:
        if args.verify:
            verify(args.verify)
            print("archive size, SHA-256 and manifest verified")
        elif args.kit and args.output and (args.original or (args.release and args.release > 0)):
            print(make_package(args).name)
        else:
            parser.error("provide --kit, --output and either --original or a positive --release")
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
