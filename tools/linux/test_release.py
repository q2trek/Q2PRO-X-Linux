import csv
from dataclasses import replace
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import release


MEDIA_ARGS = ("--ffmpeg-root", "ffmpeg", "--livekit-sdk", "livekit")


class PakTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pak = Path(directory.name) / "pak0.pak"
        self.palette = b"\x0c" + bytes(range(256)) * 3
        self.prefix = hashlib.sha256(self.palette[1:]).hexdigest()[:16]
        self.palette_name = b"PiCs\\CoLoRmAp.PCX\0ignored"
        self.map_name = b"MAPS/base1.bsp"

    def pack(self, palette=None, *, map_sizes=(1,), palette_pos=12, include_palette=True,
             second_palette=False):
        palette = self.palette if palette is None else palette
        contents = palette + b"x"
        entries = bytearray()
        if include_palette:
            entries += struct.pack("<56sii", self.palette_name, palette_pos, len(palette))
        if second_palette:
            entries += struct.pack("<56sii", b"pics/colormap.pcx", 12, len(palette))
        for map_size in map_sizes:
            entries += struct.pack("<56sii", self.map_name, 12 + len(palette), map_size)
        return struct.pack("<4sii", b"PACK", 12 + len(contents), len(entries)) + contents + entries

    def test_pak_refusals(self):
        good = self.pack()
        cases = {
            "сигнатура": b"ZIP!" + good[4:],
            "заголовок": b"PACK",
            "границы": good[:4] + struct.pack("<i", -1) + good[8:],
            "каталог за EOF": good[:4] + struct.pack("<i", len(good)) + good[8:],
            "длина": good[:8] + struct.pack("<i", 65) + good[12:],
            "отрицательная длина": good[:8] + struct.pack("<i", -64) + good[12:],
            "нет палитры": self.pack(include_palette=False),
            "палитра за EOF": self.pack(palette_pos=len(good)),
            "короткая палитра": self.pack(self.palette[:-1]),
            "маркер": self.pack(b"\0" + self.palette[1:]),
            "SHA-256": self.pack(self.palette[:-1] + b"\0"),
            "первая из двух палитр за EOF": self.pack(palette_pos=len(good), second_palette=True),
        }
        for label, blob in cases.items():
            for checks_only in (False, True):
                with self.subTest(case=label, checks_only=checks_only):
                    self.pak.write_bytes(blob)
                    with self.assertRaisesRegex(release.ReleaseError, r"--pak0 .*pak0\.pak"):
                        release.validate_pak(self.pak, self.prefix, checks_only)

    def test_paths_and_normalized_names(self):
        self.pak.write_bytes(self.pack())
        link = self.pak.with_name("link.pak")
        link.symlink_to(self.pak.name)
        self.assertEqual(release.validate_pak(link, self.prefix, False), self.pak.resolve())
        for path in (self.pak.parent, self.pak.with_name("absent.pak")):
            with self.subTest(path=path), self.assertRaisesRegex(release.ReleaseError, "--pak0"):
                release.validate_pak(path, self.prefix, False)

    def test_full_release_requires_readable_nonempty_map(self):
        for map_sizes in ((), (0,), (-1,), (2000,)):
            with self.subTest(map_sizes=map_sizes):
                self.pak.write_bytes(self.pack(map_sizes=map_sizes))
                with self.assertRaisesRegex(release.ReleaseError, r"maps/base1\.bsp"):
                    release.validate_pak(self.pak, self.prefix, False)
                self.assertEqual(release.validate_pak(self.pak, self.prefix, True), self.pak)

    def test_last_map_entry_empty(self):
        self.pak.write_bytes(self.pack(map_sizes=(1, 0)))
        with self.assertRaisesRegex(release.ReleaseError, r"maps/base1\.bsp: запись слишком короткая"):
            release.validate_pak(self.pak, self.prefix, False)

    def test_last_map_entry_nonempty(self):
        self.pak.write_bytes(self.pack(map_sizes=(0, 1)))
        self.assertEqual(release.validate_pak(self.pak, self.prefix, False), self.pak)

    def test_no_pak_argument(self):
        for args in ([], ["--checks-only"], [*MEDIA_ARGS], [*MEDIA_ARGS, "--checks-only"]):
            with self.subTest(args=args), patch("sys.stderr", new_callable=io.StringIO) as stderr:
                with self.assertRaises(SystemExit) as caught:
                    release.options(args)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("--pak0", stderr.getvalue().splitlines()[-1])


class MediaInputTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "source tree"
        self.ffmpeg = self.root / "explicit FFmpeg"
        self.livekit = self.root / "explicit LiveKit"
        self.tarball = self.root / "ffmpeg-8.1.1.tar.xz"
        self.files = {
            "ffmpeg-8.1.1": {"include/header.h": b"ffmpeg", "lib/libavcodec.so.62": b"codec"},
            "lk-sdk-linux": {"include/livekit/room.h": b"livekit", "lib/liblivekit_ffi.so": b"ffi"},
        }
        self.roots = {"ffmpeg-8.1.1": self.ffmpeg, "lk-sdk-linux": self.livekit}
        for sdk, files in self.files.items():
            for name, data in files.items():
                path = self.roots[sdk] / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        elf = self.ffmpeg / "lib/libavcodec.so.62"
        elf.rename(elf.with_suffix(".62.28.101"))
        elf.symlink_to("libavcodec.so.62.28.101")
        self.tarball.write_bytes(b"upstream archive")
        self.expected = {sdk: {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
                         for sdk, files in self.files.items()}
        self.expected[self.tarball.name] = hashlib.sha256(b"upstream archive").hexdigest()

    def prepare(self, name):
        args = release.options(["--pak0", "test.pak", "--ffmpeg-root", str(self.ffmpeg),
                                "--livekit-sdk", str(self.livekit)])
        git = Mock()
        git.text.return_value = json.dumps(self.expected)
        return release.prepare_media(self.repo, self.root / name, git, "pinned", args)

    def test_missing_media_arguments(self):
        for mode in ([], ["--checks-only"]):
            for supplied, missing in (([], ["--ffmpeg-root"]),
                                      (["--without-voice"], ["--ffmpeg-root"]),
                                      (["--livekit-sdk", str(self.livekit)], ["--ffmpeg-root"]),
                                      (["--ffmpeg-root", str(self.ffmpeg)], ["--livekit-sdk", "--without-voice"])):
                with (self.subTest(mode=mode, missing=missing),
                      patch("sys.stderr", new_callable=io.StringIO) as stderr):
                    with self.assertRaises(SystemExit) as caught:
                        release.options(["--pak0", "test.pak", *mode, *supplied])
                    self.assertEqual(caught.exception.code, 2)
                    for flag in missing:
                        self.assertIn(flag, stderr.getvalue().splitlines()[-1])
                    self.assertIn("--livekit-sdk", stderr.getvalue())
                    self.assertIn("--without-voice", stderr.getvalue())
                    self.assertNotIn(str(self.root), stderr.getvalue())

    def test_without_voice_needs_only_verified_ffmpeg(self):
        shutil.rmtree(self.livekit)
        git = Mock()
        git.text.return_value = json.dumps(self.expected)
        for mode in ([], ["--checks-only"]):
            argv = ["--pak0", "test.pak", "--ffmpeg-root", str(self.ffmpeg), "--without-voice", *mode]
            with patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit):
                release.options([*argv, "--livekit-sdk", str(self.livekit)])
            args = release.options(argv)
            media = release.prepare_media(self.repo, self.root / "work", git, "pinned", args)
            self.assertFalse(media.voice)
            self.assertFalse((media.root / "lk-sdk-linux").exists())
            self.assertEqual(dict(media.files()), {f"ffmpeg-8.1.1/{name}": digest
                                                   for name, digest in self.expected["ffmpeg-8.1.1"].items()})
            self.assertEqual((media.root / self.tarball.name).read_bytes(), self.tarball.read_bytes())
        self.tarball.write_bytes(b"changed")
        with self.assertRaisesRegex(release.ReleaseError, "SHA-256"):
            release.prepare_media(self.repo, self.root / "other", git, "pinned", args)

    def test_explicit_media_roots(self):
        first = self.prepare("first")
        self.ffmpeg = self.ffmpeg.rename(self.root / "moved FFmpeg")
        self.livekit = self.livekit.rename(self.root / "moved LiveKit")
        (self.ffmpeg / "include/shadow.h").write_bytes(b"extra")
        second = self.prepare("second")
        self.assertEqual(first.hashes, second.hashes)
        self.assertFalse((second.root / "ffmpeg-8.1.1/include/shadow.h").exists())
        for sdk, files in self.files.items():
            for name, data in files.items():
                self.assertEqual((second.root / sdk / name).read_bytes(), data)

    def test_unreadable_media_omits_private_path(self):
        error = PermissionError(13, "Permission denied", str(self.ffmpeg / "include/header.h"))
        with patch.object(shutil, "copyfile", side_effect=error):
            with self.assertRaisesRegex(release.ReleaseError, r"include/header.h: Permission denied") as caught:
                self.prepare("unreadable")
        self.assertNotIn(str(self.root), str(caught.exception))

    def test_missing_elf(self):
        self.prepare("control")
        (self.livekit / "lib/liblivekit_ffi.so").unlink()
        with self.assertRaisesRegex(release.ReleaseError, r"liblivekit_ffi\.so: отсутствует"):
            self.prepare("mutation")

    def test_changed_header(self):
        self.prepare("control")
        (self.ffmpeg / "include/header.h").write_bytes(b"Ffmpeg")
        with self.assertRaisesRegex(release.ReleaseError, r"header\.h: неверный SHA-256"):
            self.prepare("mutation")

    def test_changed_ffmpeg_tarball(self):
        self.prepare("control")
        self.tarball.write_bytes(b"Upstream archive")
        with self.assertRaisesRegex(release.ReleaseError, r"ffmpeg-8\.1\.1\.tar\.xz: неверный SHA-256"):
            self.prepare("mutation")

    def test_escaping_symlink(self):
        self.prepare("control")
        header = self.ffmpeg / "include/header.h"
        outside = header.rename(self.root / "outside.h")
        header.symlink_to(outside)
        with self.assertRaisesRegex(release.ReleaseError, r"header\.h:.*за пределы корня"):
            self.prepare("mutation")


class GitTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name).resolve()
        self.repo = self.work / "repo"
        self.repo.mkdir()
        home = self.work / "home"
        home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home),
                                      "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
                                      "GIT_CONFIG_NOSYSTEM": "1"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.git, self.private = release.git_context(self.repo)
        self.run_git("init", "--template=")
        self.run_git("config", "user.email", "clone@invalid")
        self.run_git("config", "user.name", "test")
        self.hf7 = self.commit("1.6 HF7")
        self.resource_base = self.commit("1.6 HF8")
        self.run_git("tag", release.RESOURCE_TAG, self.resource_base)
        resource_base = patch.object(release, "RESOURCE_BASE", self.resource_base)
        resource_base.start()
        self.addCleanup(resource_base.stop)
        self.base = self.commit("1.6.1")
        self.port = self.commit("1.6.1")

    def run_git(self, *args):
        return self.git.text(self.repo, *args)

    def commit(self, brand):
        (self.repo / "meson.build").write_text(
            f"config.set_quoted('BRAND_VERSION',   '{brand} by ly, ' + brand_build_date)\n",
            encoding="utf-8")
        self.run_git("add", "meson.build")
        self.run_git("commit", "--allow-empty", "-m", "fixture")
        return self.run_git("rev-parse", "HEAD")

    def attempt_at(self, sha):
        return release.Attempt(self.repo, self.work, self.git, sha, self.work / "pak0",
                               self.private, "1.6.1 by ly", None, False)

    def test_dirty_worktree_and_index(self):
        path = self.repo / "meson.build"
        path.write_text("changed\n")
        with self.assertRaisesRegex(release.ReleaseError, "незакоммиченные"):
            release.require_clean_repo(self.git, self.repo)
        self.run_git("add", "meson.build")
        with self.assertRaisesRegex(release.ReleaseError, "незакоммиченные"):
            release.require_clean_repo(self.git, self.repo)

    def test_info_attributes(self):
        (self.repo / ".git/info").mkdir(exist_ok=True)
        attributes = self.repo / ".git/info/attributes"
        attributes.write_bytes(b"meson.build export-ignore\n")
        with self.assertRaisesRegex(release.ReleaseError, "info/attributes"):
            release.require_clean_repo(self.git, self.repo)

    def test_shallow(self):
        clone = self.work / "shallow"
        self.run_git("clone", "--depth=1", self.repo.as_uri(), clone)
        with self.assertRaisesRegex(release.ReleaseError, "shallow"):
            release.require_clean_repo(self.git, clone)

    def test_info_grafts(self):
        clone = self.work / "clone"
        self.run_git("clone", "--no-local", self.repo, clone)
        git, _ = release.git_context(clone)
        grafts = clone / git.text(clone, "rev-parse", "--git-path", "info/grafts")
        grafts.parent.mkdir(exist_ok=True)
        grafts.write_text(f"{self.base}\n")
        self.assertEqual(git.text(clone, "rev-list", "--count", self.port), "2")
        with self.assertRaisesRegex(release.ReleaseError, "info/grafts"):
            release.require_clean_repo(git, clone)

    def test_author_base_descends_from_pinned_resource_tag_and_matches_brand(self):
        self.assertEqual(release.checked_base(self.git, self.repo, self.port, self.base),
                         "1.6.1 by ly")
        with self.assertRaisesRegex(release.ReleaseError, "RESOURCE_BASE не является предком"):
            release.checked_base(self.git, self.repo, self.port, self.hf7)
        with self.assertRaisesRegex(release.ReleaseError, "AUTHOR_BASE не является предком"):
            release.checked_base(self.git, self.repo, self.resource_base, self.base)
        changed_brand = self.commit("1.6.2")
        with self.assertRaisesRegex(release.ReleaseError, "BRAND_VERSION"):
            release.checked_base(self.git, self.repo, changed_brand, self.base)
        self.run_git("tag", "-f", release.RESOURCE_TAG, self.base)
        with self.assertRaisesRegex(release.ReleaseError, "RESOURCE_BASE не совпадает"):
            release.checked_base(self.git, self.repo, self.port, self.base)
        self.run_git("tag", "-d", release.RESOURCE_TAG)
        with self.assertRaisesRegex(release.ReleaseError, release.RESOURCE_TAG):
            release.checked_base(self.git, self.repo, self.port, self.base)

    def test_identity_ignores_foreign_git_dir_and_keeps_user_config(self):
        foreign = self.work / "foreign"
        foreign.mkdir()
        self.git.run(foreign, "init", "--template=")
        self.git.run(foreign, "config", "user.email", "foreign@invalid")
        with patch.dict(os.environ, {"GIT_DIR": str(foreign / ".git"),
                                     "GIT_WORK_TREE": str(foreign),
                                     "GIT_INDEX_FILE": str(foreign / ".git/index")}):
            git, private = release.git_context(self.repo)
            self.assertIn(b"clone@invalid", private)
            self.assertNotIn("GIT_DIR", git.env)
            self.run_git("config", "--unset", "user.email")
            self.assertEqual(len(release.git_context(self.repo)[1]), 2)
            Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text("[user]\nemail = global@invalid\n")
            self.assertIn(b"global@invalid", release.git_context(self.repo)[1])

    def test_unknown_uid(self):
        with patch.object(release.pwd, "getpwuid", side_effect=KeyError):
            with self.assertRaisesRegex(release.ReleaseError, "Неизвестный UID"):
                release.git_context(self.repo)

    def test_pinned_export_isolated_from_replacement_and_global_config(self):
        original = (self.repo / "meson.build").read_bytes()
        original_blob = self.run_git("rev-parse", f"{self.port}:meson.build")
        substitute = self.work / "substitute"
        substitute.write_bytes(b"replacement\n")
        self.run_git("replace", original_blob, self.run_git("hash-object", "-w", substitute))
        attributes = self.work / "attributes"
        attributes.write_text("meson.build export-ignore\n")
        Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text(
            f"[core]\nattributesFile = {attributes}\nabbrev = 12\n"
            "[tar]\numask = 0077\n[commit]\ngpgsign = true\n")
        (self.repo / "VERSION").write_text("later\n")
        self.run_git("add", "VERSION")
        self.run_git("commit", "-m", "later")
        with patch.dict(os.environ, {"GIT_AUTHOR_NAME": "wrong", "GIT_COMMITTER_EMAIL": "wrong"}):
            self.git, _ = release.git_context(self.repo)
            index = (self.repo / ".git/index").read_bytes()
            head = self.run_git("rev-parse", "HEAD")
            attempt = self.attempt_at(self.port)
            release.require_archive_add_file(self.git, self.repo, self.port, self.work)
            self.assertEqual(release.export_source(attempt), f"r4~{self.port[:7]}\n".encode())
            self.assertEqual((attempt.src / "meson.build").read_bytes(), original)
            self.assertEqual((attempt.src / "meson.build").stat().st_mode & 0o777, 0o644)
            self.assertEqual(release.version_from_commit(self.git, self.repo, head), b"later\n")
            release.init_check_repo(self.git, attempt.src)
            identity = self.git.text(attempt.src, "log", "-1", "--format=%an %ae %cn %ce")
            self.assertEqual(identity, "q2prox-release release@invalid q2prox-release release@invalid")
            self.assertEqual(self.git.text(attempt.src, "status", "--porcelain"), "")
            self.assertEqual(self.run_git("rev-parse", "HEAD"), head)
            self.assertEqual((self.repo / ".git/index").read_bytes(), index)

    def test_loader_child_git_inherits_attributes_isolation(self):
        attempt = self.attempt_at(self.port)
        loader = attempt.src / "tools/fetch_dependencies.py"
        loader.parent.mkdir(parents=True)
        (attempt.src / "DEPENDENCIES.json").write_text('{"items": []}')
        loader.write_text(
            "import subprocess\n"
            "value = subprocess.check_output(['git', 'config', '--get', 'core.attributesFile'])\n"
            "assert value.strip() == b'/dev/null', value\n"
            "print('ok runtime-resources\\nok hf9-runtime')\n"
            "print('OK: 1 unpacked dependency files match their pinned hashes')\n"
        )
        with (release.release_lock(self.work) as fd,
              tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=self.work) as log):
            try:
                release.fetch_resources(attempt, fd, log)
            except release.ReleaseError as error:
                log.seek(0)
                self.fail(f"{error}\n{log.read()}")

    def test_add_file_probe_requires_exit_and_member(self):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w"):
            pass
        success = SimpleNamespace(returncode=0, stdout=data.getvalue())
        failure = SimpleNamespace(returncode=129)
        for result in (success, failure):
            with self.subTest(returncode=result.returncode):
                with patch.object(release.Git, "run", return_value=result):
                    with self.assertRaisesRegex(release.ReleaseError, "--add-file"):
                        release.require_archive_add_file(self.git, self.repo, self.port, self.work)

    def test_source_export_refuses_escaping_members_and_links(self):
        for name, kind in (("../outside", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
                           ("link", tarfile.SYMTYPE)):
            with self.subTest(name=name):
                data = io.BytesIO()
                with tarfile.open(fileobj=data, mode="w") as archive:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    archive.addfile(member)
                data.seek(0)
                with tarfile.open(fileobj=data, mode="r") as archive:
                    with self.assertRaisesRegex(release.ReleaseError, name):
                        release.unpack_source(archive, self.repo)


    def test_wrong_git_directories_fail_before_add(self):
        src = self.work / "export"
        for top, git_dir in ((self.repo, src / ".git"), (src, self.repo / ".git")):
            with self.subTest(top=top, git_dir=git_dir):
                with patch.object(release.Git, "text", side_effect=[str(top), str(git_dir)]):
                    with patch.object(release.Git, "run") as git_run:
                        with self.assertRaisesRegex(release.ReleaseError, "индекс не изменён"):
                            release.init_check_repo(self.git, src)
                        git_run.assert_called_once_with(src, "init", "--template=")


class OutputTests(unittest.TestCase):
    def test_capture_preserves_invalid_utf8_in_log_and_result(self):
        child = "import os; os.write(1, b'out\\xff\\n'); os.write(2, b'err\\x80\\n')"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release.log"
            with path.open("w", encoding="utf-8") as log:
                result = release.run_logged(log, [sys.executable, "-c", child], cwd=directory,
                                            capture=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, b"out\xff\n", b"err\x80\n"))
            self.assertEqual(path.read_bytes().splitlines()[1:3], [b"out\xff", b"err\x80"])

    def test_parent_only_signal_stops_grandchild_before_return(self):
        # The child forwards SIGTERM like podman run. The grandchild holds the socket open.
        child = """
import os, signal, subprocess, sys

fd = int(sys.argv[1])
grandchild = subprocess.Popen(
    [sys.executable, "-c", f"import os; os.read({fd}, 1)"], pass_fds=(fd,))

def stop(signum, frame):
    grandchild.terminate()
    grandchild.wait()
    sys.exit(0)

signal.signal(signal.SIGTERM, stop)
os.kill(os.getppid(), signal.SIGTERM)
signal.pause()
"""
        handler = signal.signal(signal.SIGTERM, release.stop_attempt)
        self.addCleanup(signal.signal, signal.SIGTERM, handler)
        parent, descendant = socket.socketpair()
        with parent, descendant, tempfile.TemporaryDirectory() as directory:
            fd = descendant.fileno()
            with tempfile.TemporaryFile(mode="w", encoding="utf-8", dir=directory) as log:
                with self.assertRaises(KeyboardInterrupt):
                    release.run_logged(log, [sys.executable, "-c", child, str(fd)],
                                       cwd=directory, pass_fds=(fd,), timeout=5)
            descendant.close()
            self.assertTrue(select.select([parent], [], [], 1)[0], "потомок ещё работает")
            self.assertEqual(parent.recv(1), b"")

    def test_interrupted_capture_keeps_both_streams(self):
        child = (
            "import os, signal; os.write(1, b'child stdout\\n'); "
            "os.write(2, b'child stderr\\n'); os.kill(os.getppid(), signal.SIGTERM)"
        )
        handler = signal.signal(signal.SIGTERM, release.stop_attempt)
        try:
            with tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                log_path = work / "release.log"
                with log_path.open("w", encoding="utf-8") as log:
                    with self.assertRaises(KeyboardInterrupt):
                        release.run_logged(log, [sys.executable, "-c", child], cwd=work,
                                           capture=True, timeout=5)
                self.assertEqual(log_path.read_text(encoding="utf-8").splitlines()[1:],
                                 ["child stdout", "child stderr"])
        finally:
            signal.signal(signal.SIGTERM, handler)

    def test_resource_loader(self):
        success = b"ok runtime-resources\nok hf9-runtime\n"
        fail_windows = b"MODIFIED OR MISSING:\n  windows.dll\n"
        manifest = {"items": [{"id": "ffmpeg", "verify": {"windows.dll": "hash"}}]}

        def verify(code, stdout):
            release.require_resources(SimpleNamespace(returncode=code, stdout=stdout), manifest)

        verify(0, success + b"OK: 5 unpacked dependency files match their pinned hashes\n")
        verify(1, success + fail_windows)
        for code, output in (
            (1, success),
            (0, success),
            (0, success + fail_windows),
            (3, success + fail_windows),
            (1, b"ok hf9-runtime\n" + fail_windows),
            (1, b"ok runtime-resources\n" + fail_windows),
            (1, success + fail_windows + b"  menu.pak\n"),
            (1, success + b"MODIFIED OR MISSING:\n"),
        ):
            with self.subTest(code=code, output=output), self.assertRaises(release.ReleaseError):
                verify(code, output)

    def test_glibc_versions(self):
        def read(*versions, code=0):
            output = (
                b"Version definition section '.gnu.version_d' contains 1 entry:\n"
                b"  000000: Rev: 1  Flags: none  Index: 2  Cnt: 1  Name: GLIBC_2.99\n"
                b"Version needs section '.gnu.version_r' contains 1 entry:\n"
                b"  000000: Version: 1  File: libc.so.6  Cnt: 1\n"
            )
            for version in versions:
                output += b"  0x0010:   Name: GLIBC_" + version + b"  Flags: none  Version: 2\n"
            return release.glibc_version("game.so", code, output)

        self.assertEqual(read(b"2.2.5"), "2.2.5")
        self.assertEqual(read(b"2.9", b"2.2.5", b"2.35"), "2.35")
        with self.assertRaisesRegex(release.ReleaseError, r"game\.so.*GLIBC_2\.38"):
            read(b"2.38", b"2.35")
        with self.assertRaisesRegex(release.ReleaseError, r"readelf -VW.*7"):
            read(b"2.35", code=7)
        with self.assertRaisesRegex(release.ReleaseError, "не нашёл"):
            read()

    def test_glibc_relr_requires_2_36(self):
        output = (
            b"Version needs section '.gnu.version_r' contains 1 entry:\n"
            b"  000000: Version: 1  File: libc.so.6  Cnt: 2\n"
            b"  0x0010:   Name: GLIBC_2.34  Flags: none  Version: 2\n"
            b"  0x0020:   Name: GLIBC_ABI_DT_RELR  Flags: none  Version: 3\n"
        )
        with self.assertRaisesRegex(release.ReleaseError, r"game\.so.*GLIBC_ABI_DT_RELR.*2\.36"):
            release.glibc_version("game.so", 0, output)

    def test_archive_abi_checks_all_ten_elfs_and_names_bad_ffi(self):
        names = {
            "Q2PRO-X", "q2proded", "baseq2/q2pro-x/gamex86_64.so",
            "lib/libavcodec.so.62", "lib/libavformat.so.62", "lib/libavutil.so.60",
            "lib/libswresample.so.6", "lib/libswscale.so.9", "lib/liblivekit.so", "lib/liblivekit_ffi.so",
        }
        ffi = "lib/liblivekit_ffi.so"

        def result(_log, command, **_kwargs):
            name = command[-1]
            self.assertIn(name, names)
            version = b"2.38" if bad_ffi and name == ffi else b"2.35"
            return subprocess.CompletedProcess(command, 0,
                b"Version needs section '.gnu.version_r' contains 1 entry:\n"
                b"  0x0010: Name: GLIBC_" + version + b" Flags: none Version: 2\n", b"")

        image = release.Image("fixture-id", "unused")
        with (patch.object(release, "run_logged", side_effect=result),
              patch.object(release, "require_dynamic_elf") as dynamic, patch("sys.stdout", new=io.StringIO())):
            bad_ffi = False
            release.check_glibc(Path("game"), image, io.StringIO())
            self.assertEqual({call.args[0] for call in dynamic.call_args_list}, names)
            bad_ffi = True
            with self.assertRaisesRegex(release.ReleaseError, r"liblivekit_ffi\.so.*GLIBC_2\.38"):
                release.check_glibc(Path("game"), image, io.StringIO())

    def test_config_uses_pinned_version_and_requires_jpeg(self):
        version = b"r4~abcdef1\n"
        config = ('#define VERSION "r4~abcdef1"\n#define USE_JPG 1\n'
                  '#define USE_AVCODEC 1\n#define USE_VOICECHAT 1\n#define USE_OTX_LOCAL 1\n')
        release.require_build_config(config, version)
        for invalid in (config.replace("USE_JPG 1", "USE_JPG 0"),
                        config.replace("r4~abcdef1", "r666~unknown")):
            with self.subTest(invalid=invalid), self.assertRaises(release.ReleaseError):
                release.require_build_config(invalid, version)

    def test_build_rejects_each_wrong_feature_macro(self):
        config = ('#define VERSION "r4~abc1234"\n#define USE_JPG 1\n'
                  '#define USE_AVCODEC 1\n#define USE_VOICECHAT 1\n#define USE_OTX_LOCAL 1\n')
        release.require_build_config(config, b"r4~abc1234\n")
        for macro, flag in (("USE_AVCODEC", 1), ("USE_VOICECHAT", 1), ("USE_OTX_LOCAL", 1)):
            with self.subTest(macro=macro), self.assertRaisesRegex(release.ReleaseError, macro):
                mutated = config.replace(f"{macro} {flag}", f"{macro} {1 - flag}")
                release.require_build_config(mutated, b"r4~abc1234\n")

    def compile_sample(self, temp, *, meson_message=None, drop_ffi=False, offline=False, voice=True):
        root = Path(temp)
        src = root / "export"
        build = src / "build-portable"
        build.mkdir(parents=True)
        (build / "config.h").write_text(
            '#define VERSION "fixture"\n#define USE_JPG 1\n'
            f'#define USE_AVCODEC 1\n#define USE_VOICECHAT {int(voice)}\n#define USE_OTX_LOCAL 1\n')
        for binary in ("Q2PRO-X", "q2proded", "gamex86_64.so"):
            (build / binary).touch()
        hashes = {
            "ffmpeg-8.1.1": {f"lib/{name}": hashlib.sha256(name.encode()).hexdigest() for name in
                             ("libavcodec.so.62", "libavformat.so.62", "libavutil.so.60",
                              "libswresample.so.6", "libswscale.so.9")},
            "lk-sdk-linux": {f"lib/{name}": hashlib.sha256(name.encode()).hexdigest()
                             for name in ("liblivekit.so", "liblivekit_ffi.so")},
        }
        if not voice:
            del hashes["lk-sdk-linux"]
        media = release.MediaInputs(root / "media sdk", hashes)
        for sdk, files in hashes.items():
            for name in files:
                path = media.root / sdk / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(path.name.encode())
        calls = []

        def result(_log, command, **_kwargs):
            calls.append(command)
            if "meson" in command:
                stdout = meson_message or b"Message: online music: using portable FFmpeg root /ffmpeg (libavcodec major 62)\n"
                return subprocess.CompletedProcess(command, 0, stdout, b"")
            if "ninja" in command:
                if drop_ffi:
                    (media.root / "lk-sdk-linux/lib/liblivekit_ffi.so").unlink()
                return subprocess.CompletedProcess(command, 0, b"", b"")
            self.assertIn("--version", command)
            for files in hashes.values():
                for name, digest in files.items():
                    self.assertEqual(release.file_hash(build / name), digest)
            return subprocess.CompletedProcess(command, 0, b"", b"fixture brand")

        image = release.Image("accepted-image", "unused")
        def compile():
            with patch.object(release, "run_logged", side_effect=result):
                return release.compile_tree(src, image, b"fixture\n", "fixture brand",
                                            io.StringIO(), media, offline=offline)
        return compile, build, calls

    def test_without_voice_omits_sdk_and_linker_flags_in_both_builds(self):
        for offline in (False, True):
            with self.subTest(offline=offline), tempfile.TemporaryDirectory() as temp:
                compile, build, calls = self.compile_sample(temp, offline=offline, voice=False)
                self.assertEqual(compile(), build)
                setup, ninja, banner = calls
                self.assertIn("-Dvoicechat=disabled", setup)
                self.assertIn("-Davcodec=enabled", setup)
                self.assertIn("-Dotx-local=enabled", setup)
                self.assertNotRegex(str(calls), "lk-sdk|livekit|cpp_link_args|voicechat=enabled")
                self.assertFalse(list((build / "lib").glob("*livekit*")))
                self.assertEqual("--wrap-mode=nodownload" in setup, offline)
                with self.assertRaisesRegex(release.ReleaseError, "USE_VOICECHAT"):
                    release.require_build_config((build / "config.h").read_text(), b"fixture")

    def test_compile_uses_verified_mounts_for_both_builds(self):
        for offline in (False, True):
            with self.subTest(offline=offline), tempfile.TemporaryDirectory() as temp:
                compile, build, calls = self.compile_sample(temp, offline=offline)
                self.assertEqual(compile(), build)
                setup, ninja, banner = calls
                self.assertIn("-Dvoicechat=enabled", setup)
                self.assertIn("-Dotx-local=enabled", setup)
                self.assertIn("-Dcpp_link_args=['-Wl,-rpath-link,/src/deps/lk-sdk-linux/lib']", setup)
                for command in (setup, ninja):
                    self.assertIn("accepted-image", command)
                    for sdk, target in (("ffmpeg-8.1.1", "/ffmpeg"),
                                        ("lk-sdk-linux", "/src/deps/lk-sdk-linux")):
                        self.assertTrue(any(f"/media sdk/{sdk}\",target={target},ro" in arg
                                            for arg in command), command)
                self.assertEqual("--wrap-mode=nodownload" in setup, offline)
                self.assertIn("--network=none" if offline else "--network=host", setup)
                self.assertIn("--version", banner)

    def test_compile_refuses_system_ffmpeg_and_wrong_major_before_ninja(self):
        for message in (b"Found pkg-config: /usr/bin/pkg-config\n",
                        b"Message: online music: using portable FFmpeg root /ffmpeg (libavcodec major 61)\n"):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as temp:
                with tempfile.TemporaryDirectory() as control:
                    self.compile_sample(control)[0]()
                compile, _, calls = self.compile_sample(temp, meson_message=message)
                with self.assertRaisesRegex(release.ReleaseError, r"Meson.*FFmpeg.*?/ffmpeg.*62"):
                    compile()
                self.assertEqual(len(calls), 1)

    def test_compile_refuses_missing_ffi_before_version(self):
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as temp:
            self.compile_sample(control)[0]()
            compile, _, calls = self.compile_sample(temp, drop_ffi=True)
            with self.assertRaisesRegex(release.ReleaseError, r"liblivekit_ffi\.so: отсутствует"):
                compile()
            self.assertFalse(any("--version" in command for command in calls))

    def test_ffmpeg_probe_requires_every_license_and_configuration(self):
        config = ("--prefix=/work/build-ffmpeg --enable-shared --disable-static --disable-programs "
                  "--disable-doc --disable-autodetect --disable-avdevice --disable-avfilter")
        versions = {
            "libavcodec.so.62": ("62.28.101", "Lavc"), "libavformat.so.62": ("62.12.101", "Lavf"),
            "libavutil.so.60": ("60.26.101", "Lavu"), "libswresample.so.6": ("6.3.101", "SwR"),
            "libswscale.so.9": ("9.5.101", "SwS"),
        }
        good = b"".join(
            (f"{name.split('.')[0]} {version} ({identity}{version}, LGPL version 2.1 or later)\n"
             f"{name.split('.')[0]} path: /src/build-portable/lib/{name}\n"
             f"{name.split('.')[0]} configuration: {config}\n").encode()
            for name, (version, identity) in versions.items()
        )
        result = subprocess.CompletedProcess([], 0, good, b"")
        release.require_ffmpeg_probe(result)
        for before, after, field in (
            (b"LGPL version 2.1 or later", b"GPL version 3", "лицензи"),
            (b"--disable-doc", b"--enable-nonfree", "configure"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(release.ReleaseError, f"libavcodec.*{field}"):
                release.require_ffmpeg_probe(subprocess.CompletedProcess([], 0, good.replace(before, after, 1), b""))


class LockAndRouteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        self.root = self.repo / "dist/linux-release-work"
        self.cli = self.repo / "tools/linux/release.py"
        self.cli.parent.mkdir(parents=True)
        shutil.copyfile(release.__file__, self.cli)
        self.exec_cli = [sys.executable, "-B", self.cli, "--pak0", "test.pak", *MEDIA_ARGS]

    def test_fresh_clone_gets_attempt_log_and_missing_tools_stop_before_build(self):
        for tool in ("git", "gh", "podman"):
            with self.subTest(tool=tool), tempfile.TemporaryDirectory(dir=self.repo) as commands:
                for other in ("git", "gh", "podman"):
                    if other != tool:
                        (Path(commands) / other).symlink_to(sys.executable)
                result = subprocess.run(self.exec_cli, env={**os.environ, "PATH": commands},
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"Не найден инструмент {tool}", result.stdout)
                work = Path(result.stderr.split(": ", 1)[1].strip())
                self.assertEqual(work.parent, self.root)
                self.assertEqual({p.name for p in work.iterdir()}, {"release.log"})
                self.assertIn(f"Не найден инструмент {tool}", (work / "release.log").read_text())

    def test_lock_survives_killed_parent_until_the_loader_exits(self):
        parent_code = """
import sys
sys.path.insert(0, sys.argv[1])
from release import release_lock
from pathlib import Path
import subprocess
with release_lock(Path(sys.argv[2])) as fd:
    child = subprocess.Popen(
        [sys.executable, '-c', "import sys; print('ready', flush=True); sys.stdin.buffer.read(1)"],
        pass_fds=(fd,))
    child.wait()
"""
        command = [sys.executable, "-B", "-c", parent_code, Path(release.__file__).parent, self.root]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as parent:
            try:
                self.assertTrue(select.select([parent.stdout], [], [], 5)[0])
                self.assertEqual(parent.stdout.readline(), b"ready\n")
                for kill_parent in (False, True):
                    if kill_parent:
                        parent.kill()
                        parent.wait(timeout=5)
                    result = subprocess.run(self.exec_cli, capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("Другой процесс уже выполняет выпуск", result.stderr)
                    self.assertEqual({p.name for p in self.root.iterdir()}, {".lock"})
            finally:
                # EOF lets the loader exit even if an assertion fails.
                parent.stdin.close()
                self.assertTrue(select.select([parent.stdout], [], [], 5)[0])
                self.assertEqual(parent.stdout.read(), b"")
        with release.release_lock(self.root) as fd:
            self.assertFalse(os.get_inheritable(fd))
        self.assertEqual({p.name for p in self.root.iterdir()}, {".lock"})

    def test_release_routes(self):
        calls = []
        steps = ("pin_release", "export_source", "fetch_resources", "init_check_repo",
                 "build_image", "compile_tree", "verify_ffmpeg", "stage_game",
                 "run_project_checks", "pack_archives", "verify_archives", "rebuild_source", "verify_distros")
        for step in steps:
            def record(*args, name=step):
                calls.append(name)
                if name == "pin_release":
                    return args[2]
                if name == "stage_game":
                    return SimpleNamespace(root="test")
                if name == "pack_archives":
                    return "test.tar.gz", "test-src.tar.gz"

            track = patch.object(release, step, side_effect=record)
            track.start()
            self.addCleanup(track.stop)
        for checks_only in (False, True):
            calls.clear()
            args = SimpleNamespace(src=self.repo, work=self.repo, git=None, media=None,
                                   sha="test", brand="1.6 HF8", checks_only=checks_only, private=())
            with self.subTest(checks_only=checks_only), patch("sys.stdout", new=io.StringIO()):
                result = release.run_attempt(self.repo, self.repo, args, 0, io.StringIO())
                expected = (*steps[:6], "run_project_checks") if checks_only else steps
                self.assertEqual(tuple(calls), expected)
                self.assertEqual(result, None if checks_only else (("test.tar.gz", "test-src.tar.gz"), ()))



class ChecksOutputTests(unittest.TestCase):
    def test_one_successful_summary_required(self):
        summary = b"2 passed, 0 failed, 0 skipped\n"
        release.require_summary(0, b"PASS first.py\n" + summary + b"\n \t\n", b"", 2)
        for code, stdout, stderr in (
            (0, b"2 passed, 0 failed, 1 skipped\n", b""),
            (0, b"2 passed, 1 failed, 0 skipped\n", b""),
            (0, b"1 passed, 0 failed, 0 skipped\n", b""),
            (1, summary, b""),
            (0, summary * 2, b""),
            (0, summary, b"0 passed, 1 failed, 0 skipped\n"),
            (0, b"PASS first.py\n", b""),
            (0, b"", summary),
            (0, summary + b"PASS first.py\n", b""),
        ):
            with self.subTest(code=code, stdout=stdout, stderr=stderr):
                with self.assertRaisesRegex(release.ReleaseError, "run_checks.py"):
                    release.require_summary(code, stdout, stderr, 2)

    def test_uses_exported_registry_count(self):
        with tempfile.TemporaryDirectory() as directory:
            src = Path(directory)
            (src / "tools").mkdir()
            (src / "tools/checks.json").write_text('{"checks": [{}, {}, {}]}', encoding="utf-8")
            attempt = SimpleNamespace(src=src, pak0=src / "test.pak",
                                      media=release.MediaInputs(src / "media", {}))
            image = release.Image("pinned-image-id", "unused")
            result = SimpleNamespace(returncode=0, stdout=b"3 passed, 0 failed, 0 skipped\n",
                                     stderr=b"")
            with patch.object(release, "run_logged", return_value=result) as run:
                release.run_project_checks(attempt, image, io.StringIO())
                command = run.call_args.args[1]
                self.assertIn("--init", command)
                self.assertIn("--network=none", command)
                self.assertIn(image.id, command)
                self.assertEqual(run.call_args.kwargs, {"cwd": src, "capture": True})
                result.stdout = b"74 passed, 0 failed, 0 skipped\n"
                with self.assertRaisesRegex(release.ReleaseError, "run_checks.py"):
                    release.run_project_checks(attempt, image, io.StringIO())

    def test_checks_mount_resolves_pak_symlink_with_punctuation(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            src = work / "source:with,comma"
            (src / "tools").mkdir(parents=True)
            (src / "tools/checks.json").write_text('{"checks": []}', encoding="utf-8")
            pak = work / 'files:with,comma"quote' / "pak0.pak"
            pak.parent.mkdir()
            palette = bytes(range(256)) * 3
            pak.write_bytes(struct.pack("<4sii", b"PACK", 12 + 769, 64) + b"\x0c" + palette
                            + struct.pack("<56sii", b"pics/colormap.pcx", 12, 769))
            link = work / "pak0.pak"
            link.symlink_to(pak)
            prefix = hashlib.sha256(palette).hexdigest()[:16]
            attempt = SimpleNamespace(src=src, pak0=release.validate_pak(link, prefix, True),
                                      media=release.MediaInputs(work / "media", {"lk-sdk-linux": {}}))
            result = subprocess.CompletedProcess([], 0, b"0 passed, 0 failed, 0 skipped\n", b"")
            with patch.object(release, "run_logged", return_value=result) as run:
                release.run_project_checks(attempt, release.Image("image", "digest"), io.StringIO())
            command = run.call_args.args[1]
            mounts = [next(csv.reader([command[i + 1]], strict=True))
                      for i, arg in enumerate(command) if arg == "--mount"]
            self.assertCountEqual(mounts, [
                ["type=bind", f"src={src}", "target=/src", "rw"],
                ["type=bind", f"src={pak}", "target=/pak/pak0.pak", "ro"],
                ["type=bind", f"src={work / 'media/ffmpeg-8.1.1'}", "target=/ffmpeg", "ro"],
                ["type=bind", f"src={work / 'media/lk-sdk-linux'}", "target=/src/deps/lk-sdk-linux", "ro"],
            ])

    def test_bind_refuses_line_breaks_in_source_path(self):
        for separator in ("\r", "\n", "\r\n"):
            with self.subTest(separator=repr(separator)):
                with self.assertRaisesRegex(release.ReleaseError, "CR или LF"):
                    release.bind(Path(f"/path{separator}with-break"), "/src", "rw")


class ChecksOnlyTests(unittest.TestCase):
    def test_main_keeps_only_the_reported_log_after_success(self):
        def finish(_repo, work, _args, _fd, log):
            (work / "src/build-checks").mkdir(parents=True)
            (work / "media").mkdir()
            (work / "image.id").touch()
            print("74 passed, 0 failed, 0 skipped", file=log)

        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve() / "repo"
            work_root = repo.with_name("scratch")
            work_root.mkdir()
            (repo / "dist").mkdir(parents=True)
            (repo / "dist/linux-release-work").symlink_to(work_root, target_is_directory=True)
            with (patch.object(release, "__file__", str(repo / "tools/linux/release.py")),
                  patch.object(release, "options", return_value=SimpleNamespace(checks_only=True)),
                  patch.object(release, "run_attempt", side_effect=finish),
                  patch.object(release.signal, "signal"),
                  patch("sys.stdout", new=io.StringIO()) as stdout):
                self.assertEqual(release.main(), 0)
            log, = work_root.glob("*/release.log")
            self.assertIn(str(log), stdout.getvalue())
            self.assertEqual(list(log.parent.iterdir()), [log])
            self.assertIn("74 passed, 0 failed, 0 skipped", log.read_text(encoding="utf-8"))


class ArchiveTests(unittest.TestCase):
    root = "q2prox-1.6-hf8-linux-x86_64"
    pack = "baseq2/demo.pak"
    docs = "docs/porting/STATUS.md"
    module = "baseq2/q2pro-x/gamex86_64.so"
    private = (b"/home/test-publisher", b"runner", b"test-publisher@example.invalid")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name) / "repo"
        self.repo.mkdir()
        self.work = self.repo.parent / "work"
        self.work.mkdir()
        self.git = release.git_context(self.repo)[0]
        self.git.run(self.repo, "init", "--template=")
        self.put(self.repo, self.docs, b"# Changes\n")
        base = self.commit()
        patch_base = patch.object(release, "AUTHOR_BASE", base)
        patch_base.start()
        self.addCleanup(patch_base.stop)
        self.put(self.repo, "LICENSE", b"GPL-2.0\n")
        self.put(self.repo, self.docs, b"# Port notes\n")
        self.put(self.repo, ".gitattributes", b"*.cfg text eol=crlf\nLICENSE text\n")
        self.put(self.repo, "preset.cfg", b"a" * (release.SCAN_BLOCK - 1) + b"\n")
        self.put(self.repo, "inc/common/jsmn.h", b"/*\n * MIT License\n * Test copyright\n */\n")
        for name in ("README.md", "README_RU.md"):
            self.put(self.repo, f"tools/linux/{name}", release.IJG_NOTICE + b"\n")
        for name in ("q2pro-x.png", "install-shortcut.sh", "Q2PRO-X.desktop"):
            self.put(self.repo, f"tools/linux/{name}", name.encode())
        self.put(self.repo, "tools/runtime_layout.json",
                 b'{"product": "Q2PRO-X 1.6 HF8 by ly", "files": ['
                 b'{"from":"repo","dist":"baseq2/demo.pak","path":"resource.pak","sha256":"'
                 + self.digest(b"demo").encode()
                 + b'"}, {"from":"repo","dist":"preset.cfg","path":"preset.cfg","text":true,"sha256_lf":"'
                 + self.digest((self.repo / "preset.cfg").read_bytes()).encode()
                 + b'"}, {"from":"repo","dist":"absent.DLL","path":"absent.DLL"},'
                 b'{"from":"build","dist":"absent.exe","path":"absent.exe"}]}')
        cache = self.work / "cache"
        cache.mkdir()
        source = cache / "jpeg.tar.gz"
        with tarfile.open(source, "w:gz") as archive:
            self.add_file(archive, "jpeg/LICENSE.md", b"jpeg license\n")
            self.add_file(archive, "jpeg/README.ijg", b"ijg notice\n")
        patch_file = cache / "meson-patch.zip"
        patch_file.write_bytes(b"fixture patch")
        self.put(self.repo, "subprojects/libjpeg-turbo.wrap",
                 f"[wrap-file]\ndirectory = jpeg\nsource_filename = {source.name}\n"
                 f"source_hash = {release.file_hash(source)}\npatch_filename = {patch_file.name}\n"
                 f"patch_hash = {release.file_hash(patch_file)}\n".encode())
        self.attempt = release.Attempt(self.repo, self.work, self.git, self.commit(),
                                       self.work / "pak0.pak", self.private, "1.6 HF8", 2, False)
        self.version = release.export_source(self.attempt)
        destination = self.attempt.src / release.WRAP_CACHE
        destination.parent.mkdir(exist_ok=True)
        cache.rename(destination)
        self.put(self.attempt.src, "resource.pak", b"demo")
        self.build = self.attempt.src / release.BUILD_DIR
        for name in release.BINARIES:
            self.put(self.build, name, name.encode())
        self.image = release.Image("fixture-id", "sha256:" + "1" * 64)

    @staticmethod
    def put(root, name, data):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    @staticmethod
    def digest(data):
        return hashlib.sha256(data).hexdigest()

    def commit(self):
        self.git.run(self.repo, "add", "-A")
        self.git.run(self.repo, "commit", "--no-gpg-sign", "-m", "archive fixture", identity={
            "GIT_AUTHOR_NAME": "Archive fixture", "GIT_COMMITTER_NAME": "Archive fixture",
            "GIT_AUTHOR_EMAIL": "archive@invalid", "GIT_COMMITTER_EMAIL": "archive@invalid",
        })
        return self.git.text(self.repo, "rev-parse", "HEAD")

    @staticmethod
    def add_file(archive, name, data):
        info = tarfile.TarInfo(name)
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))

    def pack_release(self):
        game = release.stage_game(self.attempt, self.build, self.image)
        return game, release.pack_archives(self.attempt, game, self.version)

    def test_semver_archive_names(self):
        layout = self.repo / "tools/runtime_layout.json"
        layout.write_bytes(layout.read_bytes().replace(b"1.6 HF8", b"1.6.1"))
        attempt = replace(self.attempt, sha=self.commit(), revision=None)
        game = release.stage_game(attempt, self.build, self.image)
        self.assertEqual(game.root, "q2prox-1.6.1-linux-x86_64")
        self.assertEqual([path.name for path in release.pack_archives(attempt, game, self.version)],
                         ["q2prox-1.6.1-linux-x86_64.tar.gz",
                          "q2prox-1.6.1-linux-x86_64-src.tar.gz"])

    def test_archive_names_and_windows_exe_exclusion(self):
        layout = self.repo / "tools/runtime_layout.json"
        fixture = layout.read_bytes().replace(b"absent.exe", b"Q2PRO-X.exe")
        self.put(self.build, "Q2PRO-X.exe", b"windows executable")
        for product, name in (("1.6.1 HF6", "q2prox-1.6.1-hf6-linux-x86_64"),
                              ("1.6.2", "q2prox-1.6.2-linux-x86_64")):
            with self.subTest(product):
                layout.write_bytes(fixture.replace(b"1.6 HF8", product.encode()))
                attempt = replace(self.attempt, sha=self.commit(), revision=None)
                game = release.stage_game(attempt, self.build, self.image)
                archives = release.pack_archives(attempt, game, self.version)
                self.assertEqual([path.name for path in archives],
                                 [f"{name}.tar.gz", f"{name}-src.tar.gz"])
                release.verify_archives(attempt, archives, game, self.version)
                with tarfile.open(archives[0]) as archive:
                    self.assertFalse(any(member.lower().endswith(".exe") for member in archive.getnames()))
                (self.work / "game").rename(self.work / f"game-{product}")
                (self.work / "out").rename(self.work / f"out-{product}")

    def rewrite(self, path, target, mutation):
        changed = self.work / "changed.tar.gz"
        with tarfile.open(path, "r:gz") as original, release.release_gzip(changed) as gzip_output:
            with tarfile.open(fileobj=gzip_output, mode="w|", pax_headers=original.pax_headers) as output:
                for member in original:
                    stream = original.extractfile(member)
                    data = stream.read() if stream is not None else b""
                    if member.name != target:
                        output.addfile(member, io.BytesIO(data))
                        continue
                    for member, data in mutation(member, data):
                        member.size = len(data)
                        output.addfile(member, io.BytesIO(data))
        return changed

    def test_accepted_artifacts_and_exact_notices(self):
        game, archives = self.pack_release()
        release.verify_archives(self.attempt, archives, game, self.version)
        self.assertEqual([path.name for path in archives],
                         [f"{self.root}-2.tar.gz", f"{self.root}-2-src.tar.gz"])
        for path in archives:
            with path.open("rb") as stream:
                self.assertEqual(stream.read(10)[:9], b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02")
        with tarfile.open(archives[0]) as archive:
            self.assertEqual(archive.getnames(), sorted(game.entries))
            for name, data in {
                "LICENSE": b"GPL-2.0\n",
                "licenses/libjpeg-turbo/LICENSE.md": b"jpeg license\n",
                "licenses/libjpeg-turbo/README.ijg": b"ijg notice\n",
                "licenses/jsmn/LICENSE": b"MIT License\nTest copyright\n",
                "preset.cfg": b"a" * (release.SCAN_BLOCK - 1) + b"\r\n",
            }.items():
                self.assertEqual(archive.extractfile(f"{self.root}/{name}").read(), data)
            self.assertIn(self.image.base_digest.encode(),
                          archive.extractfile(f"{self.root}/BUILD_INFO.txt").read())
        with tarfile.open(archives[1]) as archive:
            for name in ("jpeg.tar.gz", "meson-patch.zip"):
                self.assertIn(f"{self.root}/subprojects/packagecache/{name}", archive.getnames())
                self.assertNotIn(f"{self.root}/{name}", archive.getnames())

    def test_source_is_reproducible_even_if_export_version_changes(self):
        game, (_, first) = self.pack_release()
        second = self.work / "second.tar.gz"
        (self.attempt.src / "VERSION").write_bytes(b"changed by a checker\n")
        additions = release.source_additions(self.attempt, self.version)
        release.write_source_archive(self.attempt, game.root, additions, second)
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_source_sdk_exact_members_and_single_mutations(self):
        files = {
            "ffmpeg-8.1.1": {"include/libavcodec/avcodec.h": b"header", "lib/libavcodec.so.62": b"elf"},
            "lk-sdk-linux": {"include/livekit/room.h": b"header", "lib/liblivekit_ffi.so": b"ffi"},
        }
        media = release.MediaInputs(self.work / "media", {
            sdk: {name: self.digest(data) for name, data in contents.items()}
            for sdk, contents in files.items()
        })
        for sdk, contents in files.items():
            for name, data in contents.items():
                self.put(media.root, f"{sdk}/{name}", data)
        game = release.stage_game(self.attempt, self.build, self.image)
        self.attempt = replace(self.attempt, media=media)
        game_path, source_path = release.pack_archives(self.attempt, game, self.version)
        release.verify_archives(self.attempt, (game_path, source_path), game, self.version)
        with tarfile.open(source_path) as source:
            prefix = f"{game.root}/deps/"
            expected = {f"{prefix}{sdk}/{name}" for sdk, contents in files.items() for name in contents}
            actual = {name for name in source.getnames() if name.startswith(prefix)}
            self.assertEqual(actual, expected)

        header = f"{prefix}ffmpeg-8.1.1/include/libavcodec/avcodec.h"
        changed = self.rewrite(source_path, header, lambda *_: ())
        with self.assertRaisesRegex(release.ReleaseError, r"avcodec\.h:.*отсутствует"):
            release.verify_archives(self.attempt, (game_path, changed), game, self.version)
        changed.unlink()

        def duplicate(member, data):
            yield member, data
            member.name = member.name.removesuffix(".62")
            yield member, data

        elf = f"{prefix}ffmpeg-8.1.1/lib/libavcodec.so.62"
        changed = self.rewrite(source_path, elf, duplicate)
        with self.assertRaisesRegex(release.ReleaseError, r"libavcodec\.so:.*лишний член"):
            release.verify_archives(self.attempt, (game_path, changed), game, self.version)

    def test_source_is_reproducible_with_small_git_big_file_threshold(self):
        additions = release.source_additions(self.attempt, self.version)
        clean = self.work / "clean.tar.gz"
        release.write_source_archive(self.attempt, self.root, additions, clean)
        with tarfile.open(clean) as archive:
            preset = (self.repo / "preset.cfg").read_bytes()
            self.assertEqual(archive.extractfile(f"{self.root}/preset.cfg").read(),
                             preset.replace(b"\n", b"\r\n"))

        config = self.work / "gitconfig"
        config.write_text("[core]\n\tbigFileThreshold = 1k\n", encoding="utf-8")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            git, _ = release.git_context(self.repo)
        attempt = replace(self.attempt, git=git)
        with self.subTest(scope="global"):
            global_archive = self.work / "global.tar.gz"
            release.write_source_archive(attempt, self.root, additions, global_archive)
            self.assertEqual(release.file_hash(global_archive), release.file_hash(clean))

        with self.subTest(scope="local"):
            git.run(self.repo, "config", "--local", "core.bigFileThreshold", "1k")
            local_archive = self.work / "local.tar.gz"
            release.write_source_archive(attempt, self.root, additions, local_archive)
            self.assertEqual(release.file_hash(local_archive), release.file_hash(clean))

    def test_source_is_reproducible_with_hostile_local_git_config(self):
        clone = self.work / "clone"
        self.git.run(self.repo, "clone", "--no-local", self.repo, clone)
        git, _ = release.git_context(clone)
        attempt = replace(self.attempt, repo=clone, git=git)
        clean_changes = release.port_changes(attempt)
        clean = self.work / "clean.tar.gz"
        release.write_source_archive(attempt, self.root,
                                     release.source_additions(attempt, self.version), clean)
        order = self.work / "order"
        order.write_text("tools/*\n")
        for key, value in {
            "diff.orderFile": order, "diff.renames": "false", "diff.relative": "true",
            "diff.renameLimit": "1", "log.follow": "true", "log.showSignature": "true",
            "i18n.logOutputEncoding": "UTF-16", "i18n.commitEncoding": "UTF-16",
            "core.autocrlf": "true", "core.eol": "crlf",
        }.items():
            git.run(clone, "config", "--local", key, value)
        hostile_changes = release.port_changes(attempt)
        hostile = self.work / "hostile.tar.gz"
        release.write_source_archive(attempt, self.root,
                                     release.source_additions(attempt, self.version), hostile)
        with self.subTest(output="CHANGES-linux-port.txt"):
            self.assertEqual(hostile_changes, clean_changes)
        with self.subTest(output="source tar.gz"):
            self.assertTrue(hostile.read_bytes() == clean.read_bytes())

    def test_detect_nonzero_member_padding(self):
        game, (path, _) = self.pack_release()
        data = bytearray(gzip.decompress(path.read_bytes()))
        target = f"{self.root}/{self.pack}"
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            member = archive.getmember(target)
        offset = member.offset_data + member.size
        self.assertEqual(data[offset], 0)
        data[offset] = 1
        with self.assertRaisesRegex(release.ReleaseError, f"{target}.*выравнивание"):
            release.verify_tar(io.BytesIO(data), game.entries, self.private, game)

    def test_detect_private_data_in_member_padding(self):
        game, (path, _) = self.pack_release()
        data = bytearray(gzip.decompress(path.read_bytes()))
        target = f"{self.root}/{self.pack}"
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            member = archive.getmember(target)
        offset = member.offset_data + member.size
        login = self.private[1]
        data[offset:offset + len(login)] = login
        with self.assertRaisesRegex(release.ReleaseError, f"{target}.*выравнивание.*логин ОС"):
            release.verify_tar(io.BytesIO(data), game.entries, self.private, game)

    def test_detect_gzip_filename(self):
        game, (game_path, source_path) = self.pack_release()
        changed = self.work / "named.tar.gz"
        with changed.open("wb") as target, gzip.GzipFile(
                filename="original.tar", mode="wb", fileobj=target, mtime=0) as compressed:
            compressed.write(gzip.decompress(game_path.read_bytes()))
        with self.assertRaisesRegex(release.ReleaseError, r"named\.tar\.gz.*заголовок gzip"):
            release.verify_archives(self.attempt, (changed, source_path), game, self.version)

    def test_detect_gzip_nonzero_mtime(self):
        game, (game_path, source_path) = self.pack_release()
        changed = self.work / "dated.tar.gz"
        data = bytearray(source_path.read_bytes())
        struct.pack_into("<I", data, 4, 1)
        changed.write_bytes(data)
        with self.assertRaisesRegex(release.ReleaseError, r"dated\.tar\.gz.*заголовок gzip"):
            release.verify_archives(self.attempt, (game_path, changed), game, self.version)

    def test_staged_bytes_are_independent_of_export(self):
        game = release.stage_game(self.attempt, self.build, self.image)
        (self.attempt.src / "resource.pak").write_bytes(b"corrupt")
        staged = self.work / "game" / self.pack
        self.assertEqual(staged.read_bytes(), b"demo")
        self.assertEqual(game.entries[f"{self.root}/{self.pack}"].digest, self.digest(b"demo"))

    def test_corrupt_export_resource_names_path(self):
        (self.attempt.src / "resource.pak").write_bytes(b"corrupt")
        with self.assertRaisesRegex(release.ReleaseError, r"resource\.pak.*sha256"):
            release.stage_game(self.attempt, self.build, self.image)

    def test_staging_rejects_substituted_jsmn_license_line(self):
        source = self.attempt.src / "inc/common/jsmn.h"
        source.write_bytes(source.read_bytes().replace(b"Test copyright", b"Source substituted"))
        with self.assertRaisesRegex(release.ReleaseError, r"inc/common/jsmn\.h:.*закреплён"):
            self.pack_release()
        self.assertFalse((self.work / "out").exists())

    def test_media_game_staging_rejects_one_missing_or_substituted_input(self):
        license_files = {
            "ffmpeg/BUILD.txt": b"build metadata",
            "ffmpeg/COPYING.LGPLv2.1": b"license v2.1",
            "ffmpeg/COPYING.LGPLv3": b"license v3",
            "ffmpeg/CREDITS": b"credits",
            "ffmpeg/LICENSE.md": b"license notes",
            "livekit/COMPONENTS.tsv": b"component\ttext\nrust-crate\tfixture\nWebRTC\tfixture\n",
            "livekit/LICENSES.txt": b"texts",
            "livekit/NOTICE": b"modified SDK",
            "livekit/WEBRTC-LICENSE.md": b"WebRTC license report",
        }
        source = self.work / "media/ffmpeg-8.1.1.tar.xz"
        self.put(source.parent, source.name, b"FFmpeg sources")
        for name, contents in license_files.items():
            path = f"tools/linux/licenses/{name}"
            self.put(self.repo, path, contents)
            self.put(self.attempt.src, path, contents)
        libs = ("libavcodec.so.62", "libavformat.so.62", "libavutil.so.60", "libswresample.so.6",
                "libswscale.so.9", "liblivekit.so", "liblivekit_ffi.so")
        hashes = {"ffmpeg-8.1.1": {}, "lk-sdk-linux": {}, source.name: self.digest(b"FFmpeg sources")}
        for name in libs:
            relative = f"lib/{name}"
            sdk = "lk-sdk-linux" if name.startswith("liblivekit") else "ffmpeg-8.1.1"
            self.put(self.build, relative, name.encode())
            self.put(source.parent / sdk, relative, name.encode())
            hashes[sdk][relative] = self.digest(name.encode())
        self.attempt = replace(self.attempt, sha=self.commit(), media=release.MediaInputs(source.parent, hashes))
        game, archives = self.pack_release()
        release.verify_archives(self.attempt, archives, game, self.version)
        required = {f"{game.root}/licenses/{name}" for name in license_files}
        required |= {f"{game.root}/lib/{name}" for name in libs}
        required.add(f"{game.root}/third-party-sources/{source.name}")
        with tarfile.open(archives[0]) as archive:
            self.assertTrue(required <= set(archive.getnames()))
        shutil.rmtree(self.work / "game")
        shutil.rmtree(self.work / "out")

        full = self.attempt
        no_sdk = {key: value for key, value in hashes.items() if key != "lk-sdk-linux"}
        self.attempt = replace(full, media=release.MediaInputs(source.parent, no_sdk))
        game, archives = self.pack_release()
        release.verify_archives(self.attempt, archives, game, self.version)
        with tarfile.open(archives[0]) as archive:
            names = set(archive.getnames())
            self.assertTrue({name for name in required if "livekit" not in name} <= names)
            self.assertFalse(any("livekit" in name for name in names))
        with tarfile.open(archives[1]) as archive:
            self.assertFalse(any("/deps/lk-sdk-linux/" in name for name in archive.getnames()))
        shutil.rmtree(self.work / "game")
        shutil.rmtree(self.work / "out")
        self.attempt = full

        for path, replacement, diagnosis in (
            (self.build / "lib/liblivekit_ffi.so", None, r"liblivekit_ffi\.so: отсутствует"),
            (self.build / "lib/liblivekit_ffi.so", b"hidden", r"liblivekit_ffi\.so: неверный SHA-256"),
            (self.attempt.src / "tools/linux/licenses/ffmpeg/COPYING.LGPLv2.1", None, r"LGPLv2\.1: отсутствует"),
            (self.attempt.src / "tools/linux/licenses/livekit/NOTICE", None, r"NOTICE: отсутствует"),
            (self.attempt.src / "tools/linux/licenses/livekit/NOTICE", b"hidden", r"NOTICE: неверный SHA-256"),
            (self.attempt.src / "tools/linux/licenses/livekit/COMPONENTS.tsv",
             b"component\ttext\nWebRTC\tfixture\n", r"COMPONENTS\.tsv: отсутствует rust-crate"),
            (self.attempt.src / "tools/linux/licenses/livekit/COMPONENTS.tsv",
             b"component\ttext\nrust-crate\tfixture\n", r"COMPONENTS\.tsv: отсутствует WebRTC"),
            (source, b"hidden", r"ffmpeg-8\.1\.1\.tar\.xz: неверный SHA-256"),
        ):
            original = path.read_bytes()
            with self.subTest(path=path.name, replacement=replacement):
                if replacement is None:
                    path.unlink()
                else:
                    path.write_bytes(replacement)
                try:
                    with self.assertRaisesRegex(release.ReleaseError, diagnosis):
                        self.pack_release()
                    self.assertFalse((self.work / "out").exists())
                finally:
                    path.write_bytes(original)
                    shutil.rmtree(self.work / "game")

    def test_detect_single_game_tar_mutations(self):
        game, (path, _) = self.pack_release()
        for name, change, error in (
            (self.pack, {}, "лишний член"),
            (self.pack, {}, "отсутствует"),
            (self.pack, {}, "повтор имени"),
            (self.pack, {"name": "other/baseq2/demo.pak"}, "лишний член"),
            (self.pack, {"type": tarfile.SYMTYPE, "linkname": "somewhere"}, "тип члена"),
            ("install-shortcut.sh", {"mode": 0o644}, "режим"),
            (self.module, {"mode": 0o644}, "режим"),
            (self.pack, {"data": b"other"}, "SHA-256"),
            (self.pack, {"name": f"{self.root}/baseq2/PAK0.PAK"}, "запрещённый"),
            (self.pack, {"uname": "other"}, "владелец"),
        ):
            target = f"{self.root}/{name}"
            expected_name = change.get("name", target)

            def mutate(info, data):
                if error == "отсутствует":
                    return
                if error == "повтор имени":
                    yield info, data
                if not change and error == "лишний член":
                    yield info, data
                    info.name = expected_name + ".extra"
                for key, value in change.items():
                    if key != "data":
                        setattr(info, key, value)
                yield info, change.get("data", data)

            with self.subTest(target=target, error=error):
                changed = self.rewrite(path, target, mutate)
                try:
                    with release.decompressed_tar(changed) as raw:
                        with self.assertRaisesRegex(release.ReleaseError, error) as caught:
                            release.verify_tar(raw, game.entries, self.private, game)
                    self.assertIn(expected_name, str(caught.exception))
                finally:
                    changed.unlink()

    def test_detect_single_source_tar_mutations(self):
        game, (game_path, path) = self.pack_release()
        target = f"{game.root}/{self.docs}"
        for change, error in (
            ("missing", "отсутствует"), ("duplicate", "повтор имени"), ("uname", "логин ОС"),
            ("pax", "заголовок tar.*логин ОС"), ("home", "содержимое.*домашний каталог"),
            ("email", "содержимое.*e-mail Git"), ("word", "содержимое.*логин ОС"),
            ("split", "содержимое.*логин ОС"),
        ):
            def mutate(info, data):
                if change == "missing":
                    return
                if change == "duplicate":
                    yield info, data
                if change == "uname":
                    info.uname = self.private[1].decode()
                if change == "pax":
                    info.pax_headers["comment"] = self.private[1].decode()
                if change in ("home", "email", "word"):
                    data = b"Some text: " + self.private[{"home": 0, "word": 1, "email": 2}[change]]
                if change == "split":
                    data = b"a" * (release.SCAN_BLOCK - 2) + self.private[1] + b"\n"
                yield info, data

            with self.subTest(change=change):
                changed = self.rewrite(path, target, mutate)
                try:
                    with release.decompressed_tar(changed) as raw:
                        header = subprocess.run(["git", "get-tar-commit-id"], stdin=raw, capture_output=True)
                    self.assertEqual((header.returncode, header.stdout.strip()), (0, self.attempt.sha.encode()))
                    with self.assertRaisesRegex(release.ReleaseError, error) as caught:
                        release.verify_archives(self.attempt, (game_path, changed), game, self.version)
                    self.assertIn(target, str(caught.exception))
                finally:
                    changed.unlink()

    def test_git_grep_has_three_outcomes(self):
        release.check_porting_docs(self.attempt)
        self.put(self.repo, self.docs, b"~/Projects/x\n")
        new_attempt = release.Attempt(self.repo, self.work, self.git, self.commit(), self.attempt.pak0,
                                      self.private, self.attempt.brand, 2, False)
        with self.assertRaisesRegex(release.ReleaseError, self.docs):
            release.check_porting_docs(new_attempt)
        with patch.object(release.Git, "run", return_value=SimpleNamespace(returncode=128)):
            with self.assertRaisesRegex(release.ReleaseError, "git grep.*128"):
                release.check_porting_docs(self.attempt)


class PublicationTests(unittest.TestCase):
    private = (b"/home/test-publisher", b"fixture-login", b"fixture@example.invalid")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        self.dist = self.repo / "dist"
        self.root = self.dist / "linux-release-work"
        self.public = self.dist / "linux-release"
        self.work = self.root / "current"
        self.out = self.work / "out"
        self.neighbor = self.dist / "untouched"
        self.neighbor.mkdir(parents=True)
        (self.neighbor / "file").write_bytes(b"neighbor")

    @staticmethod
    def contents(directory):
        return {entry.relative_to(directory).as_posix(): entry.read_bytes()
                for entry in directory.rglob("*") if entry.is_file()}

    @staticmethod
    def kit_archives(work, name):
        out = work / "out"
        (out / "candidate").mkdir(parents=True)
        (out / "private").mkdir(mode=0o700)
        archives = [out / "candidate" / f"{name}.tar.gz", out / "private" / f"{name}-src.tar.gz"]
        for path in archives:
            data = path.name.encode()
            path.write_bytes(data)
            path.with_name("SHA256SUMS").write_text(f"{hashlib.sha256(data).hexdigest()}  {path.name}\n")
        return archives

    def kit(self, work, revision):
        archives = self.kit_archives(work, f"game-{revision}")
        with (work / "release.log").open("w") as log:
            print(f"Шаг 11. Проверен выпуск {revision}", file=log)
        return archives

    def test_run_logged_uses_executable_basename(self):
        command = ["/home/test-publisher/.venv/bin/python", "-B", "loader.py"]
        log = io.StringIO()
        with patch.object(release.subprocess, "Popen") as run:
            run.return_value.__enter__.return_value.wait.return_value = 0
            release.run_logged(log, command, cwd=self.work)
        self.assertEqual(run.call_args.args[0], command)
        self.assertEqual(log.getvalue().splitlines()[0], "$ python -B")

    def test_finish_refuses_private_data_in_copied_release_log(self):
        kinds = ("домашний каталог", "логин ОС", "e-mail Git")
        for index, (value, kind) in enumerate(zip(self.private, kinds)):
            with self.subTest(kind=kind):
                work = self.root / str(index)
                archives = self.kit(work, 1)
                (work / "release.log").write_bytes(value)
                with patch.object(release.os, "rename") as rename:
                    with self.assertRaisesRegex(release.ReleaseError, rf"release\.log.*{kind}"):
                        release.finish_release(work, self.public, archives, private=self.private)
                rename.assert_not_called()
                self.assertEqual((work / "out/private/release.log").read_bytes(), value)
                self.assertFalse(self.public.exists())

    def test_first_publication_and_replacement(self):
        rename = os.rename
        first = self.kit(self.work, 1)
        with patch.object(release.os, "rename", wraps=rename) as recorded:
            release.finish_release(self.work, self.public, first, private=self.private)
        self.assertEqual([call.args for call in recorded.call_args_list], [(self.out, self.public)])
        self.assertFalse(self.work.exists())
        second = self.kit(self.work, 2)
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        original = old_mask | {signal.SIGUSR1}
        try:
            def blocked(src, dst):
                self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []),
                                 original | {signal.SIGINT, signal.SIGTERM})
                rename(src, dst)

            with patch.object(release.os, "rename", side_effect=blocked) as recorded:
                release.finish_release(self.work, self.public, second, private=self.private)
            self.assertEqual([call.args for call in recorded.call_args_list],
                             [(self.public, self.work / "old"), (self.out, self.public)])
            self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []), original)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        self.assertFalse(self.work.exists())
        expected = {"private/release.log": "Шаг 11. Проверен выпуск 2\n".encode()}
        for path in second:
            data = path.name.encode()
            expected[f"{path.parent.name}/{path.name}"] = data
            expected[f"{path.parent.name}/SHA256SUMS"] = f"{hashlib.sha256(data).hexdigest()}  {path.name}\n".encode()
            result = subprocess.run(["sha256sum", "-c", "SHA256SUMS"],
                                    cwd=self.public / path.parent.name, capture_output=True)
            self.assertEqual(result.returncode, 0)
        self.assertEqual({path.name for path in self.public.iterdir()}, {"candidate", "private"})
        self.assertEqual((self.public / "private").stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.contents(self.public), expected)
        self.assertEqual(self.contents(self.neighbor), {"file": b"neighbor"})

    def test_second_rename_failure_rolls_back_and_restores_mask(self):
        self.public.mkdir()
        for name in ("game.tar.gz", "game-src.tar.gz", "SHA256SUMS", "release.log"):
            (self.public / name).write_bytes(name.encode())
        before = self.contents(self.public)
        new = self.kit(self.work, 2)
        rename = os.rename
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])

        def fail_second(src, dst):
            self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []),
                             mask | {signal.SIGINT, signal.SIGTERM})
            if src == self.out:
                raise OSError("second rename failed")
            rename(src, dst)

        with patch.object(release.os, "rename", side_effect=fail_second) as recorded:
            with self.assertRaisesRegex(OSError, "second rename failed"):
                release.finish_release(self.work, self.public, new, private=self.private)
        self.assertEqual([call.args for call in recorded.call_args_list],
                         [(self.public, self.work / "old"), (self.out, self.public),
                          (self.work / "old", self.public)])
        self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []), mask)
        self.assertEqual(self.contents(self.public), before)
        self.assertTrue(self.out.is_dir())

    def test_candidate_and_private_refuse_extra_file_wrong_mode_or_sum(self):
        control = self.kit(self.root / "control", 1)
        release.finish_release(self.root / "control", self.public, control, private=self.private)
        before = self.contents(self.public)
        for index, (relative, change, reason) in enumerate((
            ("candidate/extra.txt", lambda p: p.touch(), r"candidate/extra\.txt"),
            ("private/extra.txt", lambda p: p.touch(), r"private/extra\.txt"),
            ("private", lambda p: p.chmod(0o755), "private:.*0700"),
            ("candidate/SHA256SUMS", lambda p: p.write_bytes(b"corrupt"), "candidate/SHA256SUMS"),
            ("private/SHA256SUMS", lambda p: p.write_bytes(b"corrupt"), "private/SHA256SUMS"),
        )):
            with self.subTest(relative=relative):
                work = self.root / str(index)
                archives = self.kit(work, 2)
                change(work / "out" / relative)
                with self.assertRaisesRegex(release.ReleaseError, reason):
                    release.finish_release(work, self.public, archives, private=self.private)
                self.assertEqual(self.contents(self.public), before)

    def test_recover_zero_one_and_two_old_directories(self):
        self.root.mkdir()
        release.recover_previous(self.public, self.root)
        self.assertFalse(self.public.exists())
        state = self.root / "partial"
        state.mkdir()
        release.finish_release(self.work, state / "old", self.kit(self.work, 1), private=self.private)
        before = self.contents(state / "old")
        with patch("sys.stdout", new=io.StringIO()) as stdout:
            release.recover_previous(self.public, self.root)
        self.assertIn(str(state / "old"), stdout.getvalue())
        self.assertEqual(self.contents(self.public), before)
        os.rename(self.public, state / "old")
        other = self.root / "other"
        other.mkdir()
        shutil.copytree(state / "old", other / "old")
        with self.assertRaises(release.ReleaseError) as caught:
            release.recover_previous(self.public, self.root)
        for old in (state / "old", other / "old"):
            self.assertIn(str(old), str(caught.exception))
            self.assertEqual(self.contents(old), before)
        self.assertFalse(self.public.exists())

    def test_recovery_leaves_external_old_behind_attempt_symlink(self):
        old = self.neighbor / "old"
        old.mkdir()
        (old / "marker").write_bytes(b"external")
        self.root.mkdir()
        (self.root / "linked-attempt").symlink_to(self.neighbor, target_is_directory=True)
        attempt = self.root / "attempt"
        attempt.mkdir()
        (attempt / "old").symlink_to(old, target_is_directory=True)
        with patch.object(release.os, "rename", wraps=os.rename) as rename:
            release.recover_previous(self.public, self.root)
        rename.assert_not_called()
        self.assertEqual(self.contents(old), {"marker": b"external"})
        self.assertFalse(self.public.exists())

    def test_cli_recovers_under_lock_before_new_attempt_and_skips_checks_only(self):
        cli = self.repo / "tools/linux/release.py"
        cli.parent.mkdir(parents=True)
        shutil.copyfile(release.__file__, cli)
        state = self.root / "partial"
        state.mkdir(parents=True)
        release.finish_release(self.work, state / "old", self.kit(self.work, 1), private=self.private)
        command = [sys.executable, "-B", cli, "--pak0", "test.pak", *MEDIA_ARGS]
        env = {**os.environ, "PATH": ""}
        with release.release_lock(self.root):
            busy = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(busy.returncode, 1)
        self.assertIn("Другой процесс", busy.stderr)
        self.assertFalse(self.public.exists())
        before = self.contents(state / "old")
        checks_only = subprocess.run([*command, "--checks-only"], env=env, capture_output=True, text=True)
        self.assertEqual(checks_only.returncode, 1)
        self.assertFalse(self.public.exists())
        self.assertEqual(self.contents(state / "old"), before)
        attempts_before = set(self.root.iterdir())
        full = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(full.returncode, 1)
        self.assertIn("Восстановлен прежний выпуск", full.stdout.splitlines()[0])
        self.assertEqual(self.contents(self.public), before)
        self.assertEqual(len(set(self.root.iterdir()) - attempts_before), 1)

    def test_main_publishes_closed_step_eleven_log_under_lock(self):
        last_line = "Шаг 11. Проверены все дистрибутивы"
        finish_release = release.finish_release

        def run_attempt(_repo, work, _args, _fd, log):
            logs.append(log)
            archives = self.kit_archives(work, "game")
            print(last_line, file=log)
            private = (last_line.encode(),) if publication_fails else ()
            return archives, private

        def finish(work, public, archives, *, private):
            self.assertTrue(logs[-1].closed)
            with self.assertRaisesRegex(release.ReleaseError, "Другой процесс"):
                with release.release_lock(self.root):
                    self.fail("публикация выполняется без блокировки")
            finish_release(work, public, archives, private=private)

        previous = {}
        logs = []
        for publication_fails in (False, True):
            with (self.subTest(failure=publication_fails),
                  patch.object(release, "__file__", str(self.repo / "tools/linux/release.py")),
                  patch.object(release, "options", return_value=SimpleNamespace(checks_only=False)),
                  patch.object(release, "run_attempt", side_effect=run_attempt),
                  patch.object(release, "finish_release", side_effect=finish) as publish,
                  patch.object(release.signal, "signal"),
                  patch("sys.stdout", new=io.StringIO()) as stdout,
                  patch("sys.stderr", new=io.StringIO()) as stderr):
                self.assertEqual(release.main(), int(publication_fails))
                publish.assert_called_once()
                work = Path(logs[-1].name).parent
                if publication_fails:
                    self.assertEqual(self.contents(self.public), previous)
                    self.assertIn("Не удалось опубликовать выпуск", stderr.getvalue())
                    self.assertIn(str(work), stderr.getvalue())
                    self.assertTrue((work / "release.log").is_file())
                else:
                    previous = self.contents(self.public)
                    self.assertEqual(set(previous), {"candidate/game.tar.gz", "private/game-src.tar.gz",
                                                     "candidate/SHA256SUMS", "private/SHA256SUMS",
                                                     "private/release.log"})
                    self.assertEqual(previous["private/release.log"].decode().splitlines()[-1], last_line)
                    self.assertIn("dist/linux-release/", stdout.getvalue())
                    for filename in previous:
                        self.assertIn(filename, stdout.getvalue())
                    self.assertFalse(work.exists())

    def test_signal_after_run_attempt_skips_publication(self):
        attempt = Mock(return_value=([], ()))

        class Options:
            @property
            def checks_only(self):
                if attempt.called:
                    os.kill(os.getpid(), signal.SIGTERM)
                return False

        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        with (patch.object(release, "__file__", str(self.repo / "tools/linux/release.py")),
              patch.object(release, "options", return_value=Options()),
              patch.object(release, "run_attempt", attempt),
              patch.object(release, "finish_release") as finish,
              patch("sys.stdout", new=io.StringIO()),
              patch("sys.stderr", new=io.StringIO()) as stderr):
            code = release.main()
        work, = (path for path in self.root.iterdir() if path.is_dir())
        self.assertIn("Выпуск прерван", (work / "release.log").read_text())
        self.assertEqual((code, finish.call_count), (1, 0))
        self.assertIn(str(work), stderr.getvalue())

    def test_signal_during_renames_restores_previous_publication(self):
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        rename = os.rename
        previous = {}
        for replacing in (False, True):
            with self.subTest(replacing=replacing):
                if replacing:
                    release.finish_release(self.work, self.public, self.kit(self.work, 1),
                                           private=self.private)
                    previous = self.contents(self.public)
                work = self.root / str(replacing)
                work.mkdir(parents=True)
                old = work / "old"
                out = work / "out"

                def interrupt(src, dst):
                    rename(src, dst)
                    if dst == (old if replacing else self.public) and src != old:
                        os.kill(os.getpid(), signal.SIGTERM)

                code, diagnostic = self.main_with_publication(work, rename=interrupt)
                self.assertEqual(code, 1)
                self.assertEqual(self.contents(self.public) if self.public.exists() else {}, previous)
                self.assertEqual(set(self.contents(out)),
                                 {"candidate/game-2.tar.gz", "private/game-2-src.tar.gz",
                                  "candidate/SHA256SUMS", "private/SHA256SUMS", "private/release.log"})
                self.assertFalse(old.exists())
                self.assertIn("Публикация прервана", diagnostic)
                if replacing:
                    self.assertIn("прежний комплект сохранён", diagnostic)
                self.assertIn(str(work), diagnostic)

    def test_signal_during_cleanup_leaves_new_publication(self):
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        release.finish_release(self.work, self.public, self.kit(self.work, 1),
                               private=self.private)
        previous = self.contents(self.public)
        self.work.mkdir()

        def interrupt(path):
            self.assertEqual(path, self.work)
            os.kill(os.getpid(), signal.SIGTERM)

        code, diagnostic = self.main_with_publication(self.work, rmtree=interrupt)
        self.assertEqual(code, 1)
        self.assertIn("candidate/game-2.tar.gz", self.contents(self.public))
        self.assertEqual(self.contents(self.work / "old"), previous)
        self.assertFalse(self.out.exists())
        self.assertIn(f"Выпуск опубликован в {self.public}; уборка прервана: {self.work}", diagnostic)

    def main_with_publication(self, work, *, rename=os.rename, rmtree=shutil.rmtree):
        def run_attempt(_repo, work, _args, _fd, log):
            archives = self.kit_archives(work, "game-2")
            print("Шаг 11", file=log)
            return archives, self.private

        with (patch.object(release, "__file__", str(self.repo / "tools/linux/release.py")),
              patch.object(release, "options", return_value=SimpleNamespace(checks_only=False)),
              patch.object(release, "run_attempt", side_effect=run_attempt),
              patch.object(release.tempfile, "mkdtemp", return_value=str(work)),
              patch.object(release.os, "rename", side_effect=rename),
              patch.object(release.shutil, "rmtree", side_effect=rmtree),
              patch("sys.stdout", new=io.StringIO()),
              patch("sys.stderr", new=io.StringIO()) as stderr):
            code = release.main()
        return code, stderr.getvalue()


class DistroOutputTests(unittest.TestCase):
    libraries = ("libavcodec.so.62", "libavformat.so.62", "libavutil.so.60",
                 "libswresample.so.6", "libswscale.so.9", "liblivekit.so", "liblivekit_ffi.so")

    @classmethod
    def client_ldd(cls):
        return "".join(f"\t{name} => /Игры/Q2PRO X/lib/{name} (0x1234)\n"
                       for name in cls.libraries).encode()

    def test_ldd(self):
        clean = b"libpng16.so.16 => /lib/libpng16.so.16 (0x1234)\n"
        clean += self.client_ldd()
        release.require_distro_ldd("Q2PRO-X", subprocess.CompletedProcess([], 0, clean, b""))
        with self.assertRaisesRegex(release.ReleaseError, "код 1"):
            release.require_distro_ldd("Q2PRO-X", subprocess.CompletedProcess([], 1, clean, b""))
        for line in (b"libpng16.so.16 => not found", b"undefined symbol: png_read",
                     b"No such file or directory"):
            for stdout, stderr in ((line, b""), (clean, line)):
                with self.subTest(stdout=stdout, stderr=stderr):
                    with self.assertRaisesRegex(release.ReleaseError, "ldd"):
                        release.require_distro_ldd(
                            "Q2PRO-X", subprocess.CompletedProcess([], 0, stdout, stderr))
        fedora = b"/lib64/libcurl.so.4: no version information available (required by ./Q2PRO-X)\n"
        release.require_distro_ldd("Q2PRO-X", subprocess.CompletedProcess([], 0, clean, fedora))

    def test_client_ldd_refuses_system_substitution_or_absent_name(self):
        good = self.client_ldd()
        release.require_distro_ldd("Q2PRO-X", subprocess.CompletedProcess([], 0, good, b""))
        wrong = good.replace("/Игры/Q2PRO X/lib/liblivekit_ffi.so".encode(), b"/lib/liblivekit_ffi.so")
        with self.assertRaisesRegex(release.ReleaseError, r"liblivekit_ffi\.so.*/lib/liblivekit_ffi\.so"):
            release.require_distro_ldd("Q2PRO-X", subprocess.CompletedProcess([], 0, wrong, b""))
        missing = b"\n".join(line for line in good.splitlines() if b"libavcodec.so.62" not in line)
        with self.assertRaisesRegex(release.ReleaseError, r"libavcodec\.so\.62.*отсутствует"):
            release.require_distro_ldd("Q2PRO-X", subprocess.CompletedProcess([], 0, missing, b""))

    def test_without_voice_requires_exact_elf_and_ldd_dependencies(self):
        def result(data):
            return subprocess.CompletedProcess([], 0, data, b"")

        elf = b"(RUNPATH) [$ORIGIN/lib]\n" + b"".join(
            f"(NEEDED) [{name}]\n".encode() for name in self.libraries[:-2])
        ldd = b"".join(line for line in self.client_ldd().splitlines(True) if b"livekit" not in line)
        release.require_dynamic_elf("Q2PRO-X", result(elf), voice=False)
        release.require_distro_ldd("Q2PRO-X", result(ldd), voice=False)
        for check, good, wrong in (
            (release.require_dynamic_elf, elf, elf.replace(b"$ORIGIN/lib", b"/home/build")),
            (release.require_dynamic_elf, elf, elf + b"(NEEDED) [liblivekit.so]"),
            (release.require_distro_ldd, ldd, self.client_ldd()),
        ):
            for invalid in (wrong, good.replace(b"libavcodec", b"missing")):
                with self.subTest(invalid=invalid), self.assertRaises(release.ReleaseError):
                    check("Q2PRO-X", result(invalid), voice=False)
            with self.assertRaisesRegex(release.ReleaseError, "livekit"):
                check("Q2PRO-X", result(good))

    def test_feature_info_requires_exact_profile_and_context(self):
        good = (b"Using SDL video driver: offscreen\nGL_RENDERER: llvmpipe\n"
                b"voice: available\nmusic_playback: available\notx_local: available\n")
        release.require_distro_features("offscreen", subprocess.CompletedProcess([], 0, good, b""))
        disabled = good.replace(b"voice: available", b"voice: unavailable")
        release.require_distro_features("offscreen", subprocess.CompletedProcess([], 0, disabled, b""), voice=False)
        with self.assertRaisesRegex(release.ReleaseError, "voice"):
            release.require_distro_features("offscreen", subprocess.CompletedProcess([], 0, good, b""), voice=False)
        for before, after, diagnosis in (
            (b"voice: available", b"voice: unavailable", "voice"),
            (b"music_playback: available\n", b"", "music_playback"),
            (b"otx_local: available", b"otx_local: unavailable", "otx_local"),
            (b"GL_RENDERER: llvmpipe\n", b"", "GL_RENDERER"),
        ):
            with self.subTest(diagnosis=diagnosis), self.assertRaisesRegex(release.ReleaseError, diagnosis):
                result = subprocess.CompletedProcess([], 0, good.replace(before, after), b"")
                release.require_distro_features("offscreen", result)

    def test_feature_command_asks_renderer_for_gl_strings_before_quitting(self):
        image = release.Image("accepted-image", "unused")
        command = release.distro_feature_command(Path("game"), image, Path("pak0.pak"), "offscreen")
        self.assertEqual(command[-3:], ["+strings", "+q2prox_feature_info", "+quit"])

    def test_graphics_uses_container_xvfb_for_jammy_and_offscreen_fallback(self):
        x11 = (b"Using SDL video driver: x11\nGL_RENDERER: llvmpipe\n"
               b"voice: available\nmusic_playback: available\notx_local: available\n")
        for tag in ("ubuntu:22.04", "debian:12"):
            with self.subTest(tag=tag), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                game, pak = work / "game", work / "pak0.pak"
                image = release.Image("graphics-image", "unused")
                results = [subprocess.CompletedProcess([], 0, x11, b"")]
                if tag == "debian:12":
                    results.insert(0, subprocess.CompletedProcess([], 1, b"", b"offscreen not available"))
                with patch.object(release, "run_logged", side_effect=results) as run:
                    release.run_distro_features(game, image, pak, tag, io.StringIO())
                commands = [call.args[1] for call in run.call_args_list]
                self.assertEqual(len(commands), len(results))
                for command in commands:
                    self.assertEqual(command[:2], ["podman", "run"])
                    self.assertIn("--network=none", command)
                    self.assertIn("--unsetenv=DISPLAY", command)
                    self.assertIn("--unsetenv=XAUTHORITY", command)
                    self.assertNotRegex(" ".join(map(str, command)), r"nested-kwin\.sh|fixture-x11\.sh|VOICE_STAND")
                command = commands[-1]
                self.assertIn("SDL_VIDEODRIVER=x11", command)
                self.assertIn("LIBGL_ALWAYS_SOFTWARE=1", command)
                self.assertEqual(sum(flag == "--mount" for flag in command), 2)
                script = command[command.index("-ec") + 1]
                self.assertIn("Xvfb", script)
                self.assertIn("-displayfd", script)
                self.assertIn("-nolisten tcp", script)
                if len(commands) == 2:
                    self.assertIn("SDL_VIDEODRIVER=offscreen", commands[0])

    def test_offscreen_crash_cannot_fall_back_to_xvfb(self):
        image = release.Image("graphics-image", "unused")
        x11 = (b"Using SDL video driver: x11\nGL_RENDERER: llvmpipe\n"
               b"voice: available\nmusic_playback: available\notx_local: available\n")
        for code in (137, 139, 125):
            with self.subTest(code=code):
                results = [subprocess.CompletedProcess([], code, b"", b"EGL_NOT_INITIALIZED"),
                           subprocess.CompletedProcess([], 0, x11, b"")]
                with patch.object(release, "run_logged", side_effect=results) as run:
                    with self.assertRaisesRegex(release.ReleaseError, f"offscreen.*код {code}"):
                        release.run_distro_features(Path("game"), image, Path("pak0.pak"),
                                                    "debian:12", io.StringIO())
                run.assert_called_once()

    def test_offscreen_timeout_cannot_fall_back_to_xvfb(self):
        image = release.Image("graphics-image", "unused")
        timeout = subprocess.TimeoutExpired(["podman", "run"], 70, stderr=b"EGL_NOT_INITIALIZED")
        with patch.object(release, "run_logged", side_effect=timeout) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                release.run_distro_features(Path("game"), image, Path("pak0.pak"),
                                            "debian:12", io.StringIO())
        run.assert_called_once()

    def test_xvfb_refuses_missing_feature_nonzero_exit_and_wrong_renderer(self):
        good = (b"Using SDL video driver: x11\nGL_RENDERER: llvmpipe\n"
                b"voice: available\nmusic_playback: available\notx_local: available\n")
        release.require_distro_features("x11", subprocess.CompletedProcess([], 0, good, b""))
        for code, output, reason in (
            (1, good, "код 1"),
            (0, good.replace(b"music_playback: available\n", b""), "music_playback"),
            (0, good.replace(b"llvmpipe", b"hardware"), "llvmpipe"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(release.ReleaseError, reason):
                release.require_distro_features("x11", subprocess.CompletedProcess([], code, output, b""))

    def test_server(self):
        loaded = b"Loaded game library from ./baseq2/q2pro-x/gamex86_64.so\n"
        current_map = b"Current map: base1\n"
        stopped = b"No server running.\n"
        result = subprocess.CompletedProcess(
            [], 0, b"libopenal.so.1 (libc6,x86-64) => /lib/libopenal.so.1\n" + loaded + current_map,
            b"Q2PRO-X 1.6 HF8, 2026-12-01 Linux x86_64\n")
        def replies(_log, command, **_kwargs):
            if "ldd" in command:
                stdout = self.client_ldd() if command[-1].endswith("/Q2PRO-X") else b"libc.so"
                return subprocess.CompletedProcess(command, 0, stdout, b"")
            return result

        with patch.object(release, "run_logged", side_effect=replies) as run:
            release.run_distro_checks(Path("game"), release.Image("image", "digest"),
                                      Path("pak0.pak"), "1.6 HF8", io.StringIO())
        self.assertEqual(run.call_count, 10 + 3)
        for call in run.call_args_list:
            self.assertIn("--init", call.args[1])
        for stdout in (loaded, current_map, stopped, loaded + current_map + stopped,
                       loaded + b"Current map: base10\n"):
            with self.subTest(stdout=stdout):
                with self.assertRaisesRegex(release.ReleaseError, "q2proded"):
                    release.require_distro_server(subprocess.CompletedProcess([], 0, stdout, b""))
        with self.assertRaisesRegex(release.ReleaseError, "код 1"):
            release.require_distro_server(subprocess.CompletedProcess([], 1, loaded + current_map, b""))


class DistroReadmeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.game = Path(directory.name)
        for name in ("README.md", "README_RU.md"):
            shipped = Path(release.__file__).with_name(name)
            shutil.copyfile(shipped, self.game / name)
        self.russian = self.game / "README_RU.md"
        self.original = self.russian.read_text(encoding="utf-8")

    def test_shipped_readmes(self):
        release.require_distro_readmes(self.game)

    def test_apt_command_hidden_in_html_comment_is_refused(self):
        command = f'```sh\n{release.DISTRO_PACKAGES["apt"]}\n```'
        self.assertIn(command, self.original)
        self.russian.write_text(self.original.replace(command, f"<!--\n{command}\n-->"),
                                encoding="utf-8")
        with self.assertRaisesRegex(release.ReleaseError, "README_RU.md.*<!--"):
            release.require_distro_readmes(self.game)

    def test_prose_can_mention_a_package_manager(self):
        self.russian.write_text(self.original + "\nUse apt for this distribution.\n",
                                encoding="utf-8")
        release.require_distro_readmes(self.game)

    def test_extra_package_command_in_one_readme(self):
        for extra in (
            "\n```sh\nsudo dnf install libjpeg-turbo\n```\n",
            "\n~~~sh\nsudo dnf install libjpeg-turbo\n~~~\n",
            "\n```console\nsudo yum install libjpeg-turbo\n```\n",
            "\nЗапустите `zypper install libjpeg-turbo`.\n",
            "\nЗапустите ``sudo apt install libjpeg-turbo``.\n",
            "\nsudo apt-get update\n",
            "\napt install libjpeg-turbo\n",
            "\nRun sudo dnf install libjpeg-turbo.\n",
            "\n### Fedora (dnf)\n\n```sh\n" + release.DISTRO_PACKAGES["dnf"] + "\n```\n",
        ):
            with self.subTest(extra=extra):
                self.russian.write_text(self.original + extra, encoding="utf-8")
                with self.assertRaisesRegex(release.ReleaseError, r"README_RU\.md"):
                    release.require_distro_readmes(self.game)

    def test_commands_in_wrong_sections(self):
        dnf, pacman = (release.DISTRO_PACKAGES[name] for name in ("dnf", "pacman"))
        swapped = self.original.replace(dnf, "TEMP").replace(pacman, dnf).replace("TEMP", pacman)
        self.russian.write_text(swapped, encoding="utf-8")
        with self.assertRaisesRegex(release.ReleaseError, r"README_RU\.md"):
            release.require_distro_readmes(self.game)

    def test_distro_check_leaves_ijg_validation_to_step_seven(self):
        self.russian.write_text(self.original.replace(release.IJG_NOTICE.decode("ascii"), ""),
                                encoding="utf-8")
        release.require_distro_readmes(self.game)

    def test_removes_only_built_image_on_success_and_first_check_failure(self):
        (self.game / "baseq2").mkdir()
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            archive = work / "game.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(self.game, arcname="game")
            pak = work / "pak0.pak"
            pak.touch()
            attempt = SimpleNamespace(work=work, pak0=pak, brand="unused",
                                      media=release.MediaInputs(work / "media", {}))
            image_id, base_id, digest, graphics_id = ("sha256:" + digit * 64 for digit in "1234")

            def podman(_log, command, *, cwd, capture=False):
                match command[1]:
                    case "pull":
                        return subprocess.CompletedProcess(command, 0, base_id.encode(), b"")
                    case "image":
                        return subprocess.CompletedProcess(command, 0, digest.encode(), b"")
                    case "build":
                        iid = command[command.index("--iidfile") + 1]
                        iid.write_text(graphics_id if iid.name == "graphics.id" else image_id, encoding="ascii")
                        return subprocess.CompletedProcess(command, 0, b"", b"")
                    case "rmi":
                        return subprocess.CompletedProcess(command, int(removal_fails))
                    case _:
                        self.fail(command)

            for first_check_fails, removal_fails in ((False, False), (True, False), (False, True)):
                error = release.ReleaseError("ldd: fixture") if first_check_fails else None
                with (self.subTest(check=first_check_fails, removal=removal_fails),
                      patch.object(release.os, "getuid", return_value=1000),
                      patch.object(release, "DISTROS", (("debian:12", "apt"),)),
                      patch.object(release, "run_logged", side_effect=podman) as run,
                      patch.object(release, "check_glibc") as abi,
                      patch.object(release, "run_distro_checks", side_effect=error) as checks,
                      patch.object(release, "run_distro_features") as features,
                      patch("sys.stdout", new=io.StringIO())):
                    log = io.StringIO()
                    build = release.Image("build-image", "unused")
                    if first_check_fails:
                        with self.assertRaisesRegex(release.ReleaseError, "debian:12: ldd"):
                            release.verify_distros(attempt, archive, "game", build, log)
                        features.assert_not_called()
                    else:
                        release.verify_distros(attempt, archive, "game", build, log)
                        features.assert_called_once()
                        self.assertFalse(features.call_args.kwargs["voice"])
                        self.assertEqual(features.call_args.args[1].id, graphics_id)
                    abi.assert_called_once()
                    self.assertFalse(abi.call_args.kwargs["voice"])
                    self.assertFalse(checks.call_args.kwargs["voice"])
                    checks.assert_called_once()
                    self.assertEqual(checks.call_args.args[1].id, image_id)
                    commands = [call.args[1] for call in run.call_args_list]
                    self.assertEqual([command[1] for command in commands],
                                     ["pull", "image", "build"] + ([] if first_check_fails else ["build"]) + ["rmi"])
                    self.assertEqual(commands[-1], ["podman", "rmi", "--no-prune"]
                                     + ([] if first_check_fails else [graphics_id]) + [image_id])
                    self.assertIn(image_id, log.getvalue())
                    self.assertEqual("Предупреждение" in log.getvalue(), removal_fails)


if __name__ == "__main__":
    unittest.main()
