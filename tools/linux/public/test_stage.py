import hashlib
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

    def test_reject_bundled_livekit(self):
        (self.full / "lib").mkdir()
        for name in ("liblivekit.so", "liblivekit_ffi.so", "liblivekit.so.1"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "LiveKit"):
                path = self.full / "lib" / name
                path.write_bytes(b"fixture")
                try:
                    stage.stage(self.full, self.output)
                finally:
                    path.unlink()
        self.assertFalse(self.output.exists())

    def test_client_needs_all_ffmpeg_and_no_livekit(self):
        entries = [f"(NEEDED) Shared library: [{name}]".encode()
                   for name in stage.release.FFMPEG_LINK_NAMES.values()]
        stage.check_dependencies(b"\n".join(entries))
        for bad in ([], entries[1:], entries + [b"(NEEDED) Shared library: [liblivekit.so]"],
                    entries + [b"(NEEDED) Shared library: [liblivekit_ffi.so.1]"]):
            with self.subTest(entries=bad), self.assertRaises(ValueError):
                stage.check_dependencies(b"\n".join(bad))

    def test_bad_library_leaves_no_partial_output(self):
        (self.full / "library").write_bytes(b"wrong")

        def damaged(full):
            yield "BUILD_INFO.txt", b"fixture"
            yield "lib/library", stage.checked(full, "library", "0" * 64)

        with patch.object(stage, "files", damaged), self.assertRaisesRegex(ValueError, "SHA-256"):
            stage.stage(self.full, self.output)
        self.assertEqual(list(self.root.iterdir()), [self.full])

    def test_inventory_permissions_and_existing_destination(self):
        items = [("q2prox", b"fixture"), ("lib/a", b"data")]
        with patch.object(stage, "files", return_value=items):
            inventory = stage.stage(self.full, self.output)
            self.assertEqual(inventory, {name: hashlib.sha256(data).hexdigest() for name, data in items})
            self.assertEqual((self.output / "q2prox").stat().st_mode & 0o777, 0o755)
            self.assertEqual((self.output / "lib/a").stat().st_mode & 0o777, 0o644)
            with self.assertRaises(ValueError):
                stage.stage(self.full, self.output)
            with self.assertRaises(ValueError):
                stage.stage(self.full, self.full / "out")
            self.assertEqual((self.output / "q2prox").read_bytes(), b"fixture")


if __name__ == "__main__":
    unittest.main()
