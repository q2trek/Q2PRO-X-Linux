#!/usr/bin/env python3
"""Exercise a Linux client against an isolated --original preview release."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import signal
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest

from serve_releases import make_server


def wait_for(predicate, seconds=15):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if result := predicate():
            return result
        time.sleep(.025)
    raise AssertionError(f"timeout after {seconds}s")


class Client:
    def __init__(self, base, home, source, channel, slow=0, extra_env=None, ui=False):
        self.log = home / f"client-{time.time_ns()}.log"
        env = dict(os.environ, HOME=str(home), XDG_DATA_HOME=str(home / "data"),
                   XDG_CONFIG_HOME=str(home / "config"), XDG_CACHE_HOME=str(home / "cache"),
                   XDG_STATE_HOME=str(home / "state"), XDG_RUNTIME_DIR=str(home),
                   SDL_VIDEODRIVER="offscreen", SDL_AUDIODRIVER="dummy", ALSOFT_DRIVERS="null",
                   LIBGL_ALWAYS_SOFTWARE="1", LP_NUM_THREADS="2")
        if extra_env:
            env.update(extra_env)
        settings = dict(basedir=base, homedir=home, sys_console=1, vid_driver="sdl",
                        vid_geometry="640x480", vid_fullscreen=0, s_enable=0,
                        cl_otx_update_mode=0, cl_otx_update_auto_download=0,
                        cl_otx_update_channel=channel, cl_otx_update_source=source,
                        cl_otx_update_test_slow_ms=slow)
        if ui:
            settings["snd_qualification"] = 1
        args = ["stdbuf", "-oL", options.client]
        for key, value in settings.items():
            args.extend(["+set", key, str(value)])
        with self.log.open("wb") as out:
            self.process = subprocess.Popen([*args, "+echo", "OTX_READY"], cwd=home, env=env,
                                            stdin=subprocess.PIPE, stdout=out, stderr=out, text=True)

    def text(self):
        text = self.log.read_text(errors="replace")
        if self.process.poll() is not None:
            raise AssertionError(text[-1600:])
        return text

    def send(self, command):
        print(command, file=self.process.stdin, flush=True)

    def command(self, command):
        marker = f"OTX_REPLY_{time.time_ns()}"
        offset = len(self.text())
        self.send(f"{command}; echo {marker}")
        wait_for(lambda: marker in self.text()[offset:])
        return self.text()[offset:].split(marker)[0]

    def phase(self, phase, seconds=15):
        wait_for(lambda: f"PHASE {phase}" in self.command("echo PHASE $otx_update_phase"), seconds)

    def check(self):
        self.command("otx_update_check")
        self.phase("idle")
        if "is available" not in self.text():
            raise AssertionError(self.text()[-1200:])

    def download(self):
        self.command("otx_update_download")
        self.phase("idle")


class ClientCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.set_profile(self.base / "profile")
        (self.base / "baseq2").mkdir()
        (self.base / "baseq2/pak0.pak").symlink_to(options.pak0.resolve(strict=True))
        self.http = self.base / "http.log"
        self.http.touch()
        self.source = self.serve(options.releases)

    def set_profile(self, home):
        self.home = home
        self.home.mkdir(mode=0o700)
        self.root = self.home / "baseq2/q2pro-x/otx"
        self.current = self.root / "current.json"
        self.state = self.root / "updater.json"

    def serve(self, folder, **kwargs):
        server = make_server(folder, self.http, **kwargs)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.server = server
        return f"http://127.0.0.1:{server.server_port}"

    @contextmanager
    def client(self, source=None, channel=1, slow=0, ui=False):
        game = Client(self.base, self.home, self.source if source is None else source, channel, slow, ui=ui)
        try:
            wait_for(lambda: "OTX_READY" in game.text())
            yield game
            if game.process.poll() is None:
                game.send("quit")
                self.assertEqual(game.process.wait(timeout=10), 0)
        finally:
            if game.process.poll() is None:
                game.process.kill()
                game.process.wait()
            game.process.stdin.close()

    def staged(self):
        return json.loads(self.state.read_bytes()).get("staged_package")

    def prepare(self):
        with self.client() as game:
            game.check()
            game.download()
            self.assertTrue(self.staged(), game.text()[-800:])
            self.assertNotIn(self.source, self.state.read_text())


class UpdateSelection(ClientCase):
    def install_button(self, game):
        game.command("pushmenu opentdm_x")
        layout = game.command("_ui_layout_info")
        self.assertNotIn("cannot open", layout)
        row = re.search(r"rect=(-?\d+),(-?\d+),(\d+),(\d+) name=Install bots$", layout, re.M)
        self.assertIsNotNone(row, layout)
        x, y, w, h = map(int, row.groups())
        scale = float(re.search(r"scale=([\d.]+)", layout)[1])
        return f"_ui_test_click {round((x+w/2)/scale)} {round((y+h/2)/scale)}"

    def test_install_bots(self):
        with self.client(ui=True) as game:
            click = self.install_button(game)
            self.assertFalse(self.http.read_text())
            game.command(click)
            self.assertIn("menu=q2prox_otx_update_progress", game.command("_ui_layout_info"))
            game.phase("idle")
            self.assertTrue(self.staged(), game.text()[-800:])
            game.command("popmenu; " + click)
            self.assertIn("menu=q2prox_otx_update_progress", game.command("_ui_layout_info"))
            game.phase("idle")
            self.assertEqual(self.http.read_text().count("GET /releases?"), 1)
            self.assertEqual(self.http.read_text().count(".zip "), 1)
            self.assertIn("SETTINGS 0 0", game.command("echo SETTINGS $cl_otx_update_mode $cl_otx_update_auto_download"))
            self.assertFalse(self.current.exists())

    def test_cancel_install_then_manual_check(self):
        with self.client(ui=True) as game:
            click = self.install_button(game)
            with (self.root / ".updater.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                game.command(click)
                game.phase("waiting")
                game.command("otx_update_cancel; popmenu")
            game.check()
            self.assertNotIn(".zip ", self.http.read_text())
            game.command(click)
            game.phase("idle")
            self.assertTrue(self.staged())
            self.assertEqual(self.http.read_text().count("GET /releases?"), 1)

    def test_install_joins_waiting_check(self):
        with self.client(ui=True) as game:
            click = self.install_button(game)
            with (self.root / ".updater.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                game.command("otx_update_check")
                game.phase("waiting")
                game.command(click)
            game.phase("idle")
            self.assertTrue(self.staged(), game.text()[-800:])
            self.assertEqual(self.http.read_text().count("GET /releases?"), 1)

    def test_previews_disabled(self):
        with self.client(channel=0) as game:
            game.command("otx_update_check")
            game.phase("idle")
            self.assertIn("preview builds are disabled", game.text())
            game.download()
            self.assertNotIn(".zip ", self.http.read_text())

    def test_change_during_publish_wait(self):
        with self.client(slow=3) as game:
            game.check()
            game.command("otx_update_download")
            game.phase("verifying")
            with (self.root / ".updater.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                time.sleep(.6)
                game.phase("verifying")
                game.command(f"set cl_otx_update_source {self.serve(self.base)}")
            game.phase("idle")
            self.assertFalse(self.staged())
            self.assertFalse(list((self.root / "staging").glob("txn-*")))

    def test_source_on_auto_restart(self):
        with self.client() as game:
            game.check()
            game.download()
            self.assertTrue(self.staged())
            argv = Path(f"/proc/{game.process.pid}/cmdline")
            initial = argv.read_bytes()
            game.send(f"set cl_otx_update_source {self.serve(self.base)}; otx_update_test_restart")
            wait_for(lambda: game.text().count("OTX_READY") == 2)
            self.assertEqual(argv.read_bytes(), initial)
            self.assertIn("check again", game.text().split("FS_Init")[-1])
            self.assertFalse(self.current.exists())
            self.assertFalse(self.staged())

    def test_staged_source_quit(self):
        with self.client() as game:
            game.check()
            game.download()
            self.assertTrue(self.staged())
            game.command(f"set cl_otx_update_source {self.serve(self.base)}")
        with self.client():
            self.assertFalse(self.current.exists())
            self.assertFalse(self.staged())

    def test_staged_channel_restored_before_restart(self):
        with self.client() as game:
            game.check()
            game.download()
            self.assertTrue(self.staged())
            game.command("set cl_otx_update_channel 0; set cl_otx_update_channel 1")
            game.send("otx_update_test_restart")
            wait_for(lambda: game.text().count("OTX_READY") == 2)
            self.assertFalse(self.current.exists())
            self.assertFalse(self.staged())

    def rename_gate(self):
        # Stop exactly at the final rename, after activation's last veto check.
        gate = self.base / "rename-gate"
        gate.mkdir()
        hook = self.base / "rename-hook.c"
        hook.write_text(r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <stdio.h>
int rename(const char *old, const char *new) {
    static int (*real_rename)(const char *, const char *);
    if (!real_rename) real_rename = dlsym(RTLD_NEXT, "rename");
    const char *gate = getenv("OTX_TEST_RENAME_GATE");
    size_t len = strlen(new);
    const char *suffix = "/current.json";
    if (gate && len >= strlen(suffix) && !strcmp(new + len - strlen(suffix), suffix)) {
        char ready[4096], release[4096];
        snprintf(ready, sizeof(ready), "%s/ready", gate);
        snprintf(release, sizeof(release), "%s/release", gate);
        int fd = open(ready, O_CREAT | O_WRONLY, 0600);
        if (fd >= 0) close(fd);
        while (access(release, F_OK)) usleep(10000);
        if (getenv("OTX_TEST_RENAME_FAIL")) { errno = EIO; return -1; }
    }
    return real_rename(old, new);
}
""")
        library = self.base / "rename-hook.so"
        subprocess.run(["cc", "-shared", "-fPIC", "-O2", str(hook), "-o", str(library), "-ldl"], check=True)
        return gate, {"LD_PRELOAD": str(library), "OTX_TEST_RENAME_GATE": str(gate)}

    def test_revoke_serializes_with_current_commit(self):
        gate, env = self.rename_gate()
        with self.client() as owner:
            owner.check()
            owner.download()
            staged = self.staged()
            tx = json.loads(self.state.read_bytes())["staged_tx"]
            revoked = self.root / "staging" / tx / "revoked"
            activating = Client(self.base, self.home, self.source, 1, extra_env=env)
            try:
                wait_for(lambda: (gate / "ready").exists())
                self.assertFalse(self.current.exists())
                owner.command("set cl_otx_update_channel 0")
                self.assertFalse(revoked.exists(), "revocation appeared during the current.json commit")
                owner.send("quit")
                time.sleep(.2)
                self.assertIsNone(owner.process.poll(), "graceful exit lost the pending revocation")
            finally:
                (gate / "release").touch()
                if activating.process.poll() is None:
                    try:
                        wait_for(lambda: "OTX_READY" in activating.text())
                        activating.send("quit")
                        activating.process.wait(timeout=10)
                    finally:
                        if activating.process.poll() is None:
                            activating.process.kill()
                            activating.process.wait()
                activating.process.stdin.close()
            self.assertEqual(owner.process.wait(timeout=10), 0)
            self.assertEqual(json.loads(self.current.read_bytes())["active"], staged)

    def test_revoke_during_activation_before_commit(self):
        with self.client() as owner:
            owner.check()
            owner.download()
            tx = json.loads(self.state.read_bytes())["staged_tx"]
            revoked = self.root / "staging" / tx / "revoked"
            activating = Client(self.base, self.home, self.source, 1, slow=1000)
            try:
                wait_for(lambda: (self.root / "journal.json").exists())
                owner.command("set cl_otx_update_channel 0")
                self.assertTrue(revoked.exists(), "revocation must not wait for the full activation")
                wait_for(lambda: "OTX_READY" in activating.text())
                self.assertFalse(self.current.exists())
                self.assertFalse(self.staged())
            finally:
                if activating.process.poll() is None:
                    activating.process.kill()
                    activating.process.wait()
                activating.process.stdin.close()

    def test_revoke_after_committed_transaction_removed(self):
        gate, env = self.rename_gate()
        with self.client() as owner:
            owner.check()
            owner.download()
            staged = self.staged()
            tx = json.loads(self.state.read_bytes())["staged_tx"]
            activating = Client(self.base, self.home, self.source, 1, extra_env=env)
            stopped = False
            try:
                wait_for(lambda: (gate / "ready").exists())
                owner.command("set cl_otx_update_channel 0")
                os.kill(owner.process.pid, signal.SIGSTOP)
                stopped = True
                (gate / "release").touch()
                wait_for(lambda: "OTX_READY" in activating.text())
                wait_for(lambda: not (self.root / "staging" / tx).exists())
                activating.send("quit")
                self.assertEqual(activating.process.wait(timeout=10), 0)
                os.kill(owner.process.pid, signal.SIGCONT)
                stopped = False
                owner.command("set cl_otx_update_channel 1; otx_update_check")
                owner.phase("idle")
                self.assertEqual(json.loads(self.current.read_bytes())["active"], staged)
            finally:
                (gate / "release").touch()
                if stopped:
                    os.kill(owner.process.pid, signal.SIGCONT)
                if activating.process.poll() is None:
                    activating.process.kill()
                    activating.process.wait()
                activating.process.stdin.close()

    def test_revoke_on_failed_commit_then_retry(self):
        gate, env = self.rename_gate()
        env["OTX_TEST_RENAME_FAIL"] = "1"
        with self.client() as owner:
            owner.check()
            owner.download()
            staged = self.staged()
            activating = Client(self.base, self.home, self.source, 1, extra_env=env)
            try:
                wait_for(lambda: (gate / "ready").exists())
                owner.command("set cl_otx_update_channel 0")
                owner.send("quit")
                time.sleep(.2)
                self.assertIsNone(owner.process.poll())
            finally:
                (gate / "release").touch()
                if activating.process.poll() is None:
                    try:
                        wait_for(lambda: "OTX_READY" in activating.text())
                        activating.send("quit")
                        activating.process.wait(timeout=10)
                    finally:
                        if activating.process.poll() is None:
                            activating.process.kill()
                            activating.process.wait()
                activating.process.stdin.close()
            self.assertEqual(owner.process.wait(timeout=10), 0)
            self.assertFalse(self.current.exists())
        with self.client() as retry:
            self.assertFalse(self.current.exists())
            self.assertFalse(self.staged())
            retry.check()
            retry.download()
            self.assertEqual(self.staged(), staged)
        with self.client():
            self.assertEqual(json.loads(self.current.read_bytes())["active"], staged)

    def test_staged_quit_while_locked(self):
        with self.client() as game:
            game.check()
            game.download()
            self.assertTrue(self.staged())
            with (self.root / ".updater.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                game.send("set cl_otx_update_channel 0; quit")
                self.assertEqual(game.process.wait(timeout=10), 0)
        with self.client():
            self.assertFalse(self.current.exists())
            self.assertFalse(self.staged())

    def test_new_source_can_stage_without_restart(self):
        other = self.serve(options.releases)
        with self.client() as game:
            game.check()
            game.download()
            old_tx = json.loads(self.state.read_bytes())["staged_tx"]
            with (self.root / ".updater.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                game.command(f"set cl_otx_update_source {other}; otx_update_check")
                game.phase("waiting")
            game.phase("idle")
            game.download()
            self.assertEqual(self.http.read_text().count(".zip "), 2)
            self.assertTrue(self.staged())
            self.assertNotEqual(json.loads(self.state.read_bytes())["staged_tx"], old_tx)
        with self.client(other):
            self.assertTrue(self.current.exists())

    def test_new_source_auto_restart_keeps_session(self):
        other = self.serve(options.releases)
        with self.client() as game:
            game.check()
            game.download()
            game.command(f"set cl_otx_update_source {other}; otx_update_check")
            game.phase("idle")
            game.download()
            staged = self.staged()
            self.assertTrue(staged)
            self.assertIn("start with the same source", game.command("otx_update_download"))
            argv = Path(f"/proc/{game.process.pid}/cmdline")
            initial = argv.read_bytes()
            response = game.command("otx_update_test_restart")
            if "start with the same source" not in response:
                wait_for(lambda: game.text().count("OTX_READY") == 2)
                self.fail(f"restarted without warning; staged={self.staged()!r}, current={self.current.exists()}")
            time.sleep(.4)
            self.assertEqual(game.text().count("OTX_READY"), 1)
            self.assertEqual(argv.read_bytes(), initial)
            self.assertEqual(self.staged(), staged)
            self.assertFalse(self.current.exists())
        with self.client(other):
            self.assertEqual(json.loads(self.current.read_bytes())["active"], staged)

    def test_default_source_changed_before_restart(self):
        with self.client(source="") as game:
            game.command(f"set cl_otx_update_source {self.source}; otx_update_check")
            game.phase("idle")
            game.download()
            staged = self.staged()
            self.assertTrue(staged)
            self.assertIn("start with the same source", game.command("otx_update_test_restart"))
            time.sleep(.4)
            self.assertEqual(game.text().count("OTX_READY"), 1)
            self.assertEqual(self.staged(), staged)
            self.assertFalse(self.current.exists())
        with self.client():
            self.assertEqual(json.loads(self.current.read_bytes())["active"], staged)

    def test_restart_when_state_locked(self):
        with self.client() as game:
            game.check()
            game.download()
            staged = self.staged()
            with (self.root / ".updater.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertIn("cannot check the prepared update", game.command("otx_update_test_restart"))
                self.assertEqual(self.staged(), staged)
                self.assertFalse(self.current.exists())
            game.send("otx_update_test_restart")
            wait_for(lambda: game.text().count("OTX_READY") == 2)
            self.assertEqual(json.loads(self.current.read_bytes())["active"], staged)

    def check_observer_changed_choice(self, change):
        with self.client() as observer:
            self.prepare()
            observer.command("otx_update_check")
            observer.phase("idle")
            staged = self.staged()
            observer.command(change)
            response = observer.command("otx_update_download")
            if "is ready; restart" in response:
                observer.send("otx_update_test_restart")
                wait_for(lambda: observer.text().count("OTX_READY") == 2)
                self.fail(f"observer saw foreign stage as ready and restarted; staged={self.staged()!r}, current={self.current.exists()}")
            observer.command("otx_update_test_restart")
            time.sleep(.4)
            self.assertEqual(observer.text().count("OTX_READY"), 1)
            self.assertEqual(self.staged(), staged)
            self.assertFalse(self.current.exists())
            observer.command("otx_update_check")
            observer.phase("idle")
            self.assertEqual(self.staged(), staged)
        with self.client():
            self.assertEqual(json.loads(self.current.read_bytes())["active"], staged)

    def test_observer_changed_channel_cannot_restart_foreign_stage(self):
        self.check_observer_changed_choice("set cl_otx_update_channel 0")

    def test_observer_changed_source_cannot_restart_foreign_stage(self):
        other = self.serve(options.releases)
        self.check_observer_changed_choice(f"set cl_otx_update_source {other}")

    def test_observer_can_prepare_for_new_source(self):
        other = self.serve(options.releases)
        with self.client() as observer:
            self.prepare()
            observer.command("otx_update_check")
            observer.phase("idle")
            old_tx = json.loads(self.state.read_bytes())["staged_tx"]
            observer.command(f"set cl_otx_update_source {other}; otx_update_check")
            observer.phase("idle")
            observer.download()
            self.assertTrue(self.staged())
            self.assertNotEqual(json.loads(self.state.read_bytes())["staged_tx"], old_tx)
            self.assertFalse(self.current.exists())
            self.assertIn("start with the same source", observer.command("otx_update_test_restart"))
        with self.client(other):
            self.assertTrue(self.current.exists())

    def test_concurrent_sources_do_not_replace_new_stage(self):
        other = self.serve(options.releases)
        with self.client(slow=3) as first, self.client(other) as second:
            first.check()
            second.check()
            first.command("otx_update_download")
            first.phase("verifying")
            second.download()
            state = json.loads(self.state.read_bytes())
            tx = state["staged_tx"]
            first.phase("idle")
            self.assertEqual(json.loads(self.state.read_bytes())["staged_tx"], tx)
            self.assertEqual(len(list((self.root / "staging").glob("txn-*"))), 1)
            self.assertFalse(self.current.exists())
            source = other if state["staged_selection"] == hashlib.sha256((other + "\0" + "1").encode()).hexdigest() else self.source
        with self.client(source) as game:
            self.assertTrue(self.current.exists(), game.text()[-3000:])

    def test_restart_rechecks_replaced_stage(self):
        other = self.serve(options.releases)
        with self.client() as observer, self.client(other) as writer:
            observer.check()
            observer.download()
            old_tx = json.loads(self.state.read_bytes())["staged_tx"]
            writer.check()
            writer.download()
            staged = self.staged()
            self.assertNotEqual(json.loads(self.state.read_bytes())["staged_tx"], old_tx)
            observer.command("otx_update_test_restart")
            time.sleep(.5)
            if observer.text().count("OTX_READY") != 1:
                self.fail(f"stale observer restarted; staged={self.staged()!r}, current={self.current.exists()}")
            self.assertEqual(self.staged(), staged)
            self.assertFalse(self.current.exists())
        with self.client(other):
            self.assertEqual(json.loads(self.current.read_bytes())["active"], staged)

    def test_other_client_cannot_revoke(self):
        with self.client() as observer:
            self.prepare()
            observer.command("otx_update_check")
            observer.phase("idle")
            before = self.state.read_bytes()
            observer.command("set cl_otx_update_channel 0")
        self.assertEqual(self.state.read_bytes(), before)
        with self.client():
            self.assertTrue(self.current.exists())

    def test_channel_before_download(self):
        with self.client() as game:
            game.check()
            game.command("set cl_otx_update_channel 0")
            game.download()
            self.assertNotIn(".zip ", self.http.read_text())
            self.assertFalse(self.staged())

    def test_source_before_auto_download(self):
        with self.client() as game:
            game.check()
            game.command(f"set cl_otx_update_source {self.serve(self.base)}")
            game.command("set cl_otx_update_auto_download 1")
            game.phase("idle")
            self.assertNotIn("downloading ", game.text())
            self.assertNotIn(".zip ", self.http.read_text())

    def test_late_check(self):
        with self.client(self.serve(options.releases, list_delay=1)) as game:
            game.command("set cl_otx_update_auto_download 1; otx_update_check")
            wait_for(lambda: "GET /releases?" in self.http.read_text())
            game.command("set cl_otx_update_channel 0; set cl_otx_update_channel 1")
            game.phase("idle")
            self.assertNotIn(".zip ", self.http.read_text())
            self.assertFalse(self.staged())

    def test_waiting_download(self):
        with self.client() as game:
            game.check()
            with (self.root / ".updater.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                game.command("otx_update_download")
                game.phase("waiting")
                game.command("set cl_otx_update_channel 0")
            game.phase("idle")
            self.assertNotIn(".zip ", self.http.read_text())

    def test_source_during_download(self):
        with self.client(self.serve(options.releases, archive_delay=.005)) as game:
            game.check()
            game.command("otx_update_download")
            wait_for(lambda: ".zip " in self.http.read_text())
            game.command(f"set cl_otx_update_source {self.source}")
            game.phase("idle")
            self.assertFalse(self.staged())

    def test_channel_during_verification(self):
        with self.client(slow=3) as game:
            game.check()
            game.command("otx_update_download")
            game.phase("verifying")
            game.command("set cl_otx_update_channel 0")
            game.phase("idle")
            self.assertFalse(self.staged())

    def test_staged_channel(self):
        self.prepare()
        with self.client(channel=0) as game:
            self.assertFalse(self.current.exists())
            self.assertFalse(self.staged())
            self.assertIn("check again", game.text())

    def test_staged_source(self):
        self.prepare()
        with self.client(self.serve(self.base)):
            self.assertFalse(self.current.exists())
            self.assertFalse(self.staged())

    def test_unbound_stage(self):
        self.prepare()
        doc = json.loads(self.state.read_bytes())
        doc.pop("staged_selection", None)
        self.state.write_text(json.dumps(doc))
        with self.client():
            self.assertFalse(self.current.exists())
            self.assertFalse(self.staged())

    def test_offline_activation_then_revoke(self):
        self.prepare()
        staged = self.staged()
        self.server.shutdown()
        self.server.server_close()
        requests = self.http.read_bytes()
        with self.client() as game:
            self.assertIn(staged, game.command("otx_status"))
            current = self.current.read_bytes()
            self.assertEqual(json.loads(current)["active"], staged)
            self.assertFalse(self.staged())
        with self.client(self.serve(self.base), channel=0):
            self.assertEqual(self.current.read_bytes(), current)
        self.assertEqual(self.http.read_bytes(), requests)

    def test_channel_mismatch(self):
        folder = self.base / "mismatch"
        descriptor, = options.releases.glob("release-*/*.otxpkg.json")
        release = folder / descriptor.parent.name
        release.mkdir(parents=True)
        doc = json.loads(descriptor.read_bytes())
        doc["channel"] = "release"
        (release / descriptor.name).write_text(json.dumps(doc))
        archive = doc["archive"]["name"]
        (release / archive).symlink_to(descriptor.with_name(archive).resolve())
        with self.client(self.serve(folder)) as game:
            game.check()
            game.download()
            self.assertIn("manifest does not match", game.text())
            self.assertFalse(self.staged())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--pak0", type=Path, required=True)
    parser.add_argument("--releases", type=Path, required=True, help="directory with one preview release")
    options, rest = parser.parse_known_args()
    options.client = options.client.resolve(strict=True)
    unittest.main(argv=[__file__, *rest], verbosity=2)
