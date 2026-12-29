#!/usr/bin/env python3
"""Run the IP-filter and SP-log matrix in Debian 12, with SDL offscreen."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time


IP_FIRST = "192.0.2.1"
IP_SECOND = "198.51.100.2"
IP_THIRD = "203.0.113.3"
LIST = "listip.cfg"
LOG = "q2pro-x/sp_mutator_debug.log"
LOG_NAME = Path(LOG).name


def ip_bytes(address, filterban):
    return f"set filterban {filterban}\nsv addip {address}\n".encode()


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def snapshot(case):
    return {
        str(path.relative_to(case)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(case.rglob("*"))
        if path.name in (LIST, LOG_NAME, "alsoft.ini") and path.is_file()
    }


def deny_writes(directory):
    for path in sorted(directory.rglob("*"), reverse=True):
        if not path.is_symlink():
            path.chmod(path.stat().st_mode & ~0o222)
    directory.chmod(0o555)
    try:
        (directory / "write-probe").touch(exist_ok=False)
    except PermissionError:
        return
    raise AssertionError(f"test uid {os.geteuid()} can write to {directory}")


class Game:
    def __init__(self, case, executable, mod, profile, *, config_readonly=False, log_name="game.log"):
        self.case = case
        self.name = executable
        self.log = case / log_name
        flags = {
            "s_enable": "0", "sys_console": "1", "sys_exitonerror": "1",
            "basedir": case / "base", "libdir": case / "lib", "homedir": profile,
            "game": mod, "net_ip": "127.0.0.1", "net_enable_ipv6": "0",
            "vid_driver": "sdl", "vid_geometry": "640x480", "vid_fullscreen": "0",
            "developer": "1", "cl_sp_mutate_debug": "1",
            "q2prox_config_readonly": str(int(config_readonly)),
        }
        if executable == "Q2PRO-X":
            flags.update(deathmatch="0", coop="0", cl_sp_mutate_items="1")
        argv = [str(case / "bin" / executable)]
        for key, value in flags.items():
            argv += ["+set", key, str(value)]
        argv += ["+map", "base1"]
        env = {
            "PATH": os.defpath, "HOME": str(case / "home"), "TMPDIR": str(case),
            "SDL_VIDEODRIVER": "offscreen", "SDL_AUDIODRIVER": "dummy",
            "ALSOFT_DRIVERS": "null", "LP_NUM_THREADS": "2",
        }
        for key in ("config", "cache", "data", "state", "runtime"):
            directory = case / key
            directory.mkdir(mode=0o700, exist_ok=True)
            name = "XDG_RUNTIME_DIR" if key == "runtime" else f"XDG_{key.upper()}_HOME"
            env[name] = str(directory)
        with self.log.open("wb") as stream:
            self.proc = subprocess.Popen(
                argv, cwd=case / "launch", env=env, stdin=subprocess.PIPE,
                stdout=stream, stderr=subprocess.STDOUT,
            )
        self.command_id = 0

    def wait_for(self, marker):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            text = self.log.read_text(errors="replace")
            if marker in text:
                return text
            if self.proc.poll() is not None:
                break
            time.sleep(0.03)
        raise AssertionError(f"{marker!r} missing in {self.log}")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.proc.poll() is None:
            try:
                self.proc.communicate(b"quit\n", timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.communicate()
                raise
        require(self.proc.returncode == 0, f"game exit {self.proc.returncode}: {self.log}")

    def send(self, *commands):
        self.command_id += 1
        marker = f"write_paths_step_{self.command_id:04}"
        previous = self.log.stat().st_size
        self.proc.stdin.write(("\n".join((*commands, f"echo {marker}")) + "\n").encode())
        self.proc.stdin.flush()
        self.wait_for(marker)
        return self.log.read_bytes()[previous:].decode(errors="replace")

    def ready(self, gamedir):
        self.wait_for("SpawnServer: base1")
        text = self.send("echo write_paths_ready")
        full = self.log.read_text(errors="replace")
        expected = self.case / "lib" / gamedir / "q2pro-x/gamex86_64.so"
        require(f"Loaded game library from {expected}\n" in full, f"wrong game module: {self.log}")
        if self.name == "Q2PRO-X":
            require("Using SDL video driver: offscreen" in full and
                    "Sound initialization disabled." in full, f"wrong client mode: {self.log}")
        cwd = Path(f"/proc/{self.proc.pid}/cwd").readlink()
        require(cwd == self.case / "bin", f"unexpected runtime cwd: {cwd}")
        return {"pid": self.proc.pid, "uid": os.geteuid(), "cwd_before": str(self.case / "launch"),
                "cwd_after": str(cwd), "module": str(expected), "ready": text.strip()}


def cell(case, build, pak, resources, executable, mod, mode, baseline):
    gamedir = mod or "baseq2"
    case.mkdir()
    for directory in ("bin/baseq2/q2pro-x", "bin/q2pro-x", f"bin/{gamedir}",
                      "base/baseq2", f"base/{gamedir}/q2pro-x", f"lib/{gamedir}/q2pro-x",
                      "launch", "home", f"profile/{gamedir}/q2pro-x"):
        (case / directory).mkdir(parents=True, exist_ok=True)
    (case / "base/baseq2/pak0.pak").symlink_to(pak)
    if resources:
        for path in sorted((resources / "baseq2").rglob("*")):
            dest = case / "base" / path.relative_to(resources)
            if path.is_dir():
                dest.mkdir(exist_ok=True)
            elif dest.name != "pak0.pak":
                if path.suffix in (".pak", ".avsm"):
                    dest.symlink_to(path)
                else:
                    shutil.copyfile(path, dest)
    shutil.copy2(build / executable, case / "bin" / executable)
    shutil.copy2(build / "gamex86_64.so", case / "lib" / gamedir / "q2pro-x/gamex86_64.so")
    for directory in ("base", "bin", "launch", "profile"):
        (case / directory / "alsoft.ini").write_bytes(f"control-{directory}\n".encode())
    # Keep recognizable old copies at targets the new profile must leave alone.
    if mode != "base":
        (case / "base" / gamedir / LIST).write_bytes(b"// old installation list\n")
        (case / "base" / gamedir / LOG).write_bytes(b"old installation log\n")
    protected = ("base", "bin", "launch") if mode == "readonly" else ("profile",) if mode == "blocked" else ()
    for directory in protected:
        deny_writes(case / directory)
    profile = "" if mode == "base" else case / "profile"
    target = case / ("base" if mode == "base" else "profile") / gamedir
    before = snapshot(case)
    receipt = {"before": before, "readonly": protected}
    try:
        with Game(case, executable, mod, profile) as game:
            receipt.update(game.ready(gamedir))
            log = game.send(f"sv addip {IP_FIRST}", "sv writeip")
            found = snapshot(case)
            receipt["after_write"] = found
            if baseline:
                require(not (target / LIST).exists() and not (target / LOG).exists(),
                        "baseline unexpectedly writes inside selected profile")
                if mode == "readonly":
                    require(found == before and "Couldn't open" in log and
                            "diag log FAILED to open" in game.log.read_text(errors="replace"),
                            "expected refusal with read-only bin and launch")
                else:
                    old_list = case / "bin" / gamedir / LIST
                    old_log = case / "bin" / "baseq2" / LOG
                    require(old_list.read_bytes() == ip_bytes(IP_FIRST, 1), f"old list bytes: {old_list}")
                    require(old_log.read_bytes().startswith(b"==== q2px_sp_mutator OnMapLoad map=base1 ====\n"),
                            f"old log header: {old_log}")
                    require(set(found) - set(before) == {
                        str(old_list.relative_to(case)), str(old_log.relative_to(case))
                    }, "unexpected baseline copies")
                return

            if mode == "blocked":
                require(found == before and "Couldn't open listip.cfg" in log and
                        "couldn't open q2pro-x/sp_mutator_debug.log:" in
                        game.log.read_text(errors="replace"), "writes must refuse blocked profile")
                return

            require((target / LIST).is_file(),
                    f"{target / LIST} missing, observed output paths {sorted(set(found) - set(before))}")
            require((target / LIST).read_bytes() == ip_bytes(IP_FIRST, 1), "first IP list differs")
            log_path = target / LOG
            map_one = log_path.read_bytes()
            require(map_one.startswith(b"==== q2px_sp_mutator OnMapLoad map=base1 ====\n") and
                    b"dispatch worldspawn" in map_one and map_one.endswith(b"\n"),
                    "first SP journal is not available before quit")
            require(set(found) - set(before) == {
                str((target / LIST).relative_to(case)), str(log_path.relative_to(case))
            }, f"extra target copies: {sorted(set(found) - set(before))}")
            require(all(found[path] == checksum for path, checksum in before.items()),
                    "installation, launch or alsoft control was modified")
            if executable == "Q2PRO-X":
                require(b"active=1  dm=0 coop=0" in map_one, "SP test must use SP rules")
                require(map_one.endswith(b"dispatch light @ (1328,272,24) active=1 frame=0\n"),
                        "base1 final dispatch is missing before quit")
                game.send("map base2")
                map_two = log_path.read_bytes()
                require(map_two.startswith(b"==== q2px_sp_mutator OnMapLoad map=base2 ====\n") and
                        b"dispatch worldspawn" in map_two and
                        map_two.endswith(b"dispatch target_goal @ (616,-1864,48) active=1 frame=0\n"),
                        "SP journal is not replaced and flushed on map change")
                receipt["last_sp_line"] = [log.splitlines()[-1].decode() for log in (map_one, map_two)]
                map_two_tree = snapshot(case)
                game.send("cl_sp_mutate_debug 0", "map base1")
                require(snapshot(case) == map_two_tree, "debug=0 changed journal bytes or produced another file")
                receipt["after_debug_off"] = map_two_tree
                require(re.search(r"^0 failures, [1-9][0-9]* strings tested$", game.send("mdfourtest"), re.M),
                        "mdfourtest failed")
                layout = game.send("game_stats_fixture layout")
                require("asserted, 0 failed" in layout, "game_stats_fixture layout failed")
            if executable == "q2proded":
                game.send(f"sv removeip {IP_FIRST}", "set filterban 0", f"sv addip {IP_SECOND}", "sv writeip")
                require((target / LIST).read_bytes() == ip_bytes(IP_SECOND, 0), "IP list was not replaced")
                restored = game.send(f"sv removeip {IP_SECOND}", "set filterban 1", "exec listip.cfg",
                                     "sv listip", "filterban")
                entry = ".".join(f"{int(part):3d}" for part in IP_SECOND.split("."))
                filters = re.findall(r"^ *(?:[0-9]{1,3}\.[ ]*){3}[0-9]{1,3}$", restored, re.M)
                require("Filter list:" in restored and filters == [entry] and
                        'filterban" is "0"' in restored, f"IP filter restoration differs: {restored}")
                receipt["restored"] = restored
        if executable == "q2proded" and not baseline:
            previous = snapshot(case)
            with Game(case, executable, mod, profile, config_readonly=True, log_name="protected.log") as game:
                receipt["protected"] = game.ready(gamedir)
                blocked = game.send(f"sv addip {IP_THIRD}", "sv writeip")
                require("Couldn't open listip.cfg" in blocked, "cfg protection did not report refusal")
                # The SP journal can reopen at server start. Check the cfg bytes
                # and the full set of candidate paths independently.
                current = snapshot(case)
                require(current.keys() == previous.keys() and
                        all(current[path] == checksum for path, checksum in previous.items()
                            if not path.endswith(LOG_NAME)), "cfg protection changed the previous list or wrote a copy")
                receipt["after_protected_write"] = current
            readonly_before = snapshot(case)
            protected += ("profile",)
            deny_writes(case / "profile")
            with Game(case, executable, mod, profile, log_name="readonly-profile.log") as game:
                receipt["readonly_profile"] = game.ready(gamedir)
                blocked = game.send(f"sv addip {IP_THIRD}", "sv writeip")
                require("Couldn't open listip.cfg" in blocked, "read-only profile did not report refusal")
                current = snapshot(case)
                require(current == readonly_before, "read-only profile changed a file or wrote a copy")
                receipt["after_readonly_profile_write"] = current
    finally:
        receipt["after"] = snapshot(case)
        (case / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        for directory in protected:
            (case / directory).chmod(0o755)
            for path in (case / directory).rglob("*"):
                if path.is_dir() and not path.is_symlink():
                    path.chmod(0o755)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--pak0", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--resources", type=Path)
    parser.add_argument("--baseline", action="store_true")
    args = parser.parse_args()
    require(os.geteuid() != 0, "test must run as an unprivileged user")
    require(args.pak0.is_file(), f"missing read-only stock PAK: {args.pak0}")
    args.out.mkdir(parents=True, exist_ok=True)
    if args.baseline:
        cells = [("Q2PRO-X", "", mode) for mode in ("profile", "readonly")]
    else:
        cells = [("Q2PRO-X", mod, mode) for mod in ("", "porttest")
                 for mode in ("base", "profile", "readonly", "blocked")]
    if args.baseline:
        cells.append(("q2proded", "porttest", "profile"))
    cells.append(("q2proded", "porttest", "readonly"))
    failures = 0
    for executable, mod, mode in cells:
        label = f"{executable}-{mod or 'baseq2'}-{mode}"
        try:
            cell(args.out.resolve() / label, args.build.resolve(), args.pak0.resolve(), args.resources,
                 executable, mod, mode, args.baseline)
        except (AssertionError, OSError, subprocess.SubprocessError) as error:
            print(f"FAIL {label}: {error}", flush=True)
            failures += 1
        else:
            print(f"{'EXPECTED BASELINE DEFECT' if args.baseline else 'PASS'} {label}", flush=True)
    raise SystemExit(bool(failures))


if __name__ == "__main__":
    main()
