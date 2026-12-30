import hashlib
import io
import tarfile
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import stage


class StageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.full = self.root / "game"
        self.output = self.root / "output"
        self.full.mkdir()

    def test_only_tracked_layout_data_and_codec_notices(self):
        menu = "baseq2/q2pro-x/q2pro-x.menu"
        notice = "licenses/hdr-codecs/aom/LICENSE"
        ignored = ("alsoft.ini", "baseq2/q2pro-x/q2prox_startup_intro.pak",
                   "baseq2/q2pro-x/untracked.cfg", "baseq2/sound/hit.wav")
        for name in (menu, notice, *ignored, "baseq2/pak0.pak", "profile.cfg"):
            path = self.full / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture\r\n")
        rows = [{"dist": name, "from": "repo", "path": name,
                 "sha256": hashlib.sha256(b"fixture\r\n").hexdigest()}
                for name in (notice, *ignored)]
        rows.append({"dist": menu, "from": "repo", "path": "src/menu", "text": True,
                     "sha256_lf": hashlib.sha256(b"fixture\n").hexdigest()})
        result = dict(stage.layout_files(self.full, rows, {"src/menu"}))
        self.assertEqual(result, {menu: b"fixture\r\n", notice: b"fixture\r\n"})
        (self.full / menu).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            dict(stage.layout_files(self.full, rows, {"src/menu"}))

    def test_tracked_assets_and_traversal_fail_closed(self):
        for name in ("baseq2/q2pro-x/startup.pak", "assets/audio/intro.ogg",
                     "licenses/hdr-codecs/extra.pak", "baseq2/q2pro-x/../../private.cfg"):
            row = {"dist": name, "path": name, "from": "repo", "sha256": ""}
            with self.subTest(name=name), self.assertRaises((ValueError, stage.release.ReleaseError)):
                list(stage.layout_files(self.full, [row], {name}))

    def test_reject_symlink_even_for_matching_digest(self):
        (self.root / "lib").mkdir()
        (self.root / "lib/liblivekit.so").write_bytes(b"fixture")
        (self.full / "lib").symlink_to(self.root / "lib")
        with self.assertRaisesRegex(ValueError, "symbolic links"):
            stage.checked(self.full, "lib/liblivekit.so", hashlib.sha256(b"fixture").hexdigest())

    def test_client_requires_full_profile_dependencies(self):
        entries = [f"(NEEDED) Shared library: [{name}]".encode()
                   for name in (*stage.release.FFMPEG_LINK_NAMES.values(), "liblivekit.so")]
        entries.append(b"(RUNPATH) Library runpath: [$ORIGIN/lib]")
        stage.check_dependencies("Q2PRO-X", b"\n".join(entries))
        for bad in (entries[:-2] + entries[-1:], entries[1:], entries[:-1]):
            with self.subTest(entries=bad), self.assertRaises(stage.release.ReleaseError):
                stage.check_dependencies("Q2PRO-X", b"\n".join(bad))

    def test_livekit_requires_ffi_and_relative_runpath(self):
        good = b"(NEEDED) [liblivekit_ffi.so]\n(RUNPATH) [$ORIGIN]"
        stage.check_dependencies("lib/liblivekit.so", good)
        for bad in (b"(NEEDED) [libc.so.6]\n(RUNPATH) [$ORIGIN]", good.replace(b"$ORIGIN", b"/tmp")):
            with self.subTest(dynamic=bad), self.assertRaises(stage.release.ReleaseError):
                stage.check_dependencies("lib/liblivekit.so", bad)

    def test_archive_pins_each_binary_and_rejects_tampering(self):
        archive = self.root / "release.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name in ("BUILD_INFO.txt", *stage.release.game_elfs(True)):
                data = name.encode()
                member = tarfile.TarInfo("q2prox-1.6.2-hf3-linux-x86_64/" + name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
                (self.full / name).parent.mkdir(parents=True, exist_ok=True)
                (self.full / name).write_bytes(data)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        verified = stage.check_archive(archive, digest)
        self.assertEqual(set(verified), {"BUILD_INFO.txt", *stage.release.game_elfs(True)})
        self.assertEqual(verified["q2proded"], hashlib.sha256(b"q2proded").hexdigest())
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            stage.check_archive(archive, "0" * 64)
        (self.full / "q2proded").write_bytes(b"changed")
        with patch.object(stage, "files", return_value=[("q2proded", b"changed")]):
            with self.assertRaisesRegex(ValueError, "q2proded"):
                stage.stage(self.full, self.output, archive, digest)

    def test_archive_rejects_missing_or_changed_libraries(self):
        names = ("BUILD_INFO.txt", *stage.release.game_elfs(True))
        libraries = names[4:]
        self.assertEqual(names, (
            "BUILD_INFO.txt", "Q2PRO-X", "q2proded", "baseq2/q2pro-x/gamex86_64.so",
            "lib/libavcodec.so.62", "lib/libavformat.so.62", "lib/libavutil.so.60",
            "lib/libswresample.so.6", "lib/libswscale.so.9",
            "lib/liblivekit.so", "lib/liblivekit_ffi.so",
        ))
        for name in names:
            path = self.full / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
        archive = self.root / "release.tar.gz"
        for library in libraries:
            for missing in (True, False):
                with self.subTest(library=library, missing=missing):
                    self.output = self.root / (Path(library).name + str(missing))
                    with tarfile.open(archive, "w:gz") as tar:
                        for name in names:
                            if name == library and missing:
                                continue
                            data = b"substituted" if name == library else name.encode()
                            member = tarfile.TarInfo("q2prox-1.6.2-hf3-linux.2-x86_64/" + name)
                            member.size = len(data)
                            tar.addfile(member, io.BytesIO(data))
                    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                    with patch.object(stage, "files", return_value=[(library, library.encode())]), \
                         patch.object(stage, "check_dependencies"), \
                         patch.object(stage.release, "glibc_version"), \
                         patch.object(stage.subprocess, "run"):
                        with self.assertRaisesRegex(ValueError, library):
                            stage.stage(self.full, self.output, archive, digest)
                    self.assertFalse(self.output.exists())

    def test_bad_library_leaves_no_partial_output(self):
        (self.full / "library").write_bytes(b"wrong")

        def damaged(full):
            yield "BUILD_INFO.txt", b"fixture"
            yield "lib/library", stage.checked(full, "library", "0" * 64)

        with patch.object(stage, "check_archive", return_value={}), patch.object(stage, "files", damaged), self.assertRaisesRegex(ValueError, "SHA-256"):
            stage.stage(self.full, self.output, self.root / "archive", "0" * 64)
        self.assertEqual(list(self.root.iterdir()), [self.full])

    def test_inventory_permissions_and_existing_destination(self):
        items = [("q2prox", b"fixture"), ("lib/a", b"data")]
        with patch.object(stage, "check_archive", return_value={}), patch.object(stage, "files", return_value=items):
            inventory = stage.stage(self.full, self.output, self.root / "archive", "0" * 64)
            self.assertEqual(inventory, {name: hashlib.sha256(data).hexdigest() for name, data in items})
            self.assertEqual((self.output / "q2prox").stat().st_mode & 0o777, 0o755)
            self.assertEqual((self.output / "lib/a").stat().st_mode & 0o777, 0o644)
            with self.assertRaises(ValueError):
                stage.stage(self.full, self.output, self.root / "archive", "0" * 64)
            with self.assertRaises(ValueError):
                stage.stage(self.full, self.full / "out", self.root / "archive", "0" * 64)
            self.assertEqual((self.output / "q2prox").read_bytes(), b"fixture")


if __name__ == "__main__":
    unittest.main()
