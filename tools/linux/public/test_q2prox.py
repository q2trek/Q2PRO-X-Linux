"""Offline launcher checks with small synthetic archives."""

import hashlib
import os
from pathlib import Path
import runpy
import shutil
import struct
import subprocess
import tempfile
import unittest
import zipfile


LAUNCHER = Path(__file__).with_name("q2prox")
launcher = runpy.run_path(str(LAUNCHER))
HF5, HF9 = launcher["ARCHIVES"]
HEALTH, WEATHER = launcher["HEALTH"], launcher["WEATHER"]
STOCK = launcher["STOCK"]


def pak(name=b"maps/base1.bsp"):
    return (struct.pack("<4sII", b"PACK", 20, 64)
            + struct.pack("<4sI", b"IBSP", 38)
            + struct.pack("<56sII", name, 12, 8))


class LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.profile = self.root / "user data/q2prox"
        self.src = self.root / "inputs"
        self.src.mkdir()
        (self.src / "pak0.pak").write_bytes(pak())
        self.archive(HF5, {HEALTH: b"health", "third_party/runtime/alsoft.ini": b"audio",
                           "baseq2/pics/icon.png": b"pic", "baseq2/q2pro-x/app.exe": b"exe",
                           "baseq2/q2pro-x/q2prox_startup_intro.pak": b"skip"})
        self.archive(HF9, {WEATHER: b"weather", "baseq2/pics/other.png": b"skip"})
        (self.src / "pak2.pak").write_bytes(b"skip")

    def archive(self, name, files):
        path = self.src / name
        with zipfile.ZipFile(path, "w") as archive:
            for entry, content in files.items():
                archive.writestr(entry, content)
        launcher["ARCHIVES"][name] = hashlib.sha256(path.read_bytes()).hexdigest()

    def install(self):
        launcher["import_data"](self.src, self.profile)

    def test_import_retry_and_settings(self):
        self.install()
        files = {p.relative_to(self.profile).as_posix() for p in self.profile.rglob("*")
                 if p.is_file()}
        self.assertEqual(files, {HEALTH, WEATHER, STOCK, "alsoft.ini", "baseq2/pics/icon.png"})
        (self.profile / WEATHER).unlink()
        (self.profile / "alsoft.ini").write_bytes(b"custom")
        config = self.profile / "baseq2/user.cfg"
        config.write_bytes(b"settings")
        (self.src / "baseq2").mkdir()
        (self.src / "pak0.pak").rename(self.src / STOCK)
        (self.src / "baseq2/pak1.pak").write_bytes(pak(b"patch"))
        self.install()
        self.assertEqual((self.profile / WEATHER).read_bytes(), b"weather")
        self.assertEqual((self.profile / "baseq2/pak1.pak").read_bytes(), pak(b"patch"))
        self.assertEqual((self.profile / "alsoft.ini").read_bytes(), b"custom")
        self.assertEqual(config.read_bytes(), b"settings")

    def test_optional_players(self):
        self.install()
        (self.src / "baseq2").mkdir()
        (self.src / "pak0.pak").rename(self.src / STOCK)
        players = self.src / "baseq2/players"
        kept = {"male/tris.md2", "female/athena_i.pcx", "cyborg/weapon.pcx.pcx",
                "cyborg/death1.wav", "crakhor/w_bfg.md2"}
        for name in kept | {"alien/tris.md2", "male/autoexec.cfg", "male/sub/a.wav",
                            "female/.hidden.pcx", "male/..\\other.md2", "male/skin.pcx.exe"}:
            path = players / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
        self.install()
        self.install()
        copied = self.profile / "baseq2/players"
        self.assertEqual({p.relative_to(copied).as_posix(): p.read_bytes()
                          for p in copied.rglob("*") if p.is_file()},
                         {name: name.encode() for name in kept})

    def test_player_conflicts_precede_install(self):
        model = Path("players/male/tris.md2")
        (self.src / model.parent).mkdir(parents=True)
        (self.src / model).write_bytes(b"model")
        dest = self.profile / "baseq2" / model
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"custom")
        with self.assertRaisesRegex(ValueError, "differs"):
            self.install()
        self.assertEqual(dest.read_bytes(), b"custom")
        dest.unlink()
        dest.parent.rmdir()
        dest.parent.symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.install()
        self.assertFalse((self.root / "tris.md2").exists())
        dest.parent.unlink()
        dest.parent.write_bytes(b"file")
        with self.assertRaisesRegex(ValueError, "directory"):
            self.install()
        self.assertFalse((self.profile / STOCK).exists())
        self.assertFalse((self.profile / HEALTH).exists())

    def test_player_symlinks_and_special_files(self):
        path = self.src
        for part in ("players", "male", "tris.md2"):
            path = path / part
            path.symlink_to(self.root if part != "tris.md2" else self.src / "pak0.pak")
            with self.assertRaisesRegex(ValueError, "symlinks|regular file"):
                self.install()
            path.unlink()
            if part != "tris.md2":
                path.mkdir()
        os.mkfifo(path)
        with self.assertRaisesRegex(ValueError, "symlinks|regular file"):
            self.install()
        self.assertFalse(self.profile.exists())

    def test_bad_inputs_leave_no_profile(self):
        for content in (b"bad", pak()[:-1], pak(b"other"), pak(b"../../outside")):
            (self.src / "pak0.pak").write_bytes(content)
            with self.assertRaisesRegex(ValueError, "pak0.pak"):
                self.install()
        (self.src / "pak0.pak").write_bytes(pak())
        (self.src / HF9).write_bytes(b"wrong ZIP")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.install()
        self.archive(HF5, {"baseq2/pics/../../../outside.png": b"unsafe"})
        with self.assertRaisesRegex(ValueError, "Unsafe ZIP"):
            self.install()
        self.assertFalse(self.profile.exists())
        self.assertFalse((self.profile.parent / "outside.png").exists())

    def test_conflicts_and_symlinks(self):
        (self.profile / "baseq2").mkdir(parents=True)
        conflict = self.profile / HEALTH
        conflict.write_bytes(b"custom")
        with self.assertRaisesRegex(ValueError, "differs"):
            self.install()
        self.assertEqual(conflict.read_bytes(), b"custom")
        conflict.unlink()
        (self.profile / "baseq2/pics").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.install()
        self.assertFalse((self.root / "icon.png").exists())
        self.assertFalse((self.profile / STOCK).exists())

    def test_symlink_launch(self):
        game = self.root / "game"
        game.mkdir()
        shutil.copy2(LAUNCHER, game)
        link = self.root / "q2prox"
        link.symlink_to("game/q2prox")
        for binary in ("Q2PRO-X", "q2proded"):
            stub = game / binary
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "$0" "$@"\n')
            stub.chmod(0o755)

        def run(*args):
            return subprocess.run([link, *args], cwd=self.src, text=True, capture_output=True,
                                  env=dict(os.environ, XDG_DATA_HOME=str(self.profile.parent)))

        self.assertIn("--import DIR", run("--help").stdout)
        self.assertIn("--import DIR", run().stderr)
        self.assertEqual(run("--version").stdout.splitlines(), [str(game / "Q2PRO-X"), "--version"])
        self.install()
        result = run("--server", "+map", "base1")
        self.assertEqual(result.stdout.splitlines(), [str(game / "q2proded"), "+set", "homedir",
                                                     str(self.profile), "+map", "base1"])


if __name__ == "__main__":
    unittest.main()
