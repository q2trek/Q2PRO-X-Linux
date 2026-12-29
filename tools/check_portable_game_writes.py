#!/usr/bin/env python3
"""Exercise the game writers and the Debian 12 OpenAL restart cycle."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from check_demo_writer_rate_contract import function
from portability_operations import check

ROOT = Path(__file__).resolve().parents[1]


def check_game_errors(build, out):
    ip = (ROOT / "src/game/g_svcmds.c").read_text(encoding="utf-8")
    log = (ROOT / "src/game/q2prox_sp_mutator.c").read_text(encoding="utf-8")
    ip_types = ip[ip.index("typedef struct {"):ip.index("static bool StringToFilter(")]
    log_writers = log[log.index("static const char s_diag_log_path"):log.index("/* ---- hash helpers")]
    (out / "game_writers.inc").write_text(
        ip_types + function(ip, "static FILE *OpenExclusiveIPList(") + "\n\n" +
        function(ip, "static void SVCmd_WriteIP_f(") + "\n\n" + log_writers,
        encoding="utf-8",
    )
    exe = (out / "portable-game-write-errors").resolve()
    subprocess.run(
        ["cc", "-std=c11", "-DHAVE_CONFIG_H", "-D_GNU_SOURCE", "-fms-extensions",
         "-ffunction-sections", "-fdata-sections", "-I", build, "-I", ROOT / "inc",
         "-I", ROOT / "src/game", "-I", out, ROOT / "tests/test_portable_game_write_errors.c",
         ROOT / "src/shared/shared.c", "-Wl,--gc-sections", "-o", exe],
        check=True,
    )
    for folder in ("baseq2/q2pro-x", "q2pro-x", "nonempty-fs-gamedir/q2pro-x", "legacy-mod"):
        (out / folder).mkdir(parents=True, exist_ok=True)
    before = sorted(path.relative_to(out) for path in out.rglob("*"))
    subprocess.run([exe], cwd=out, check=True)
    if sorted(path.relative_to(out) for path in out.rglob("*")) != before:
        raise SystemExit("a game writer created a file outside the filesystem import")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--baseline", action="store_true")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() == 0:
        parser.error("run as an unprivileged user in the Debian 12 build image")
    args.out.mkdir(parents=True, exist_ok=True)
    args.out = Path(tempfile.mkdtemp(prefix="run-", dir=args.out))

    al = (ROOT / "src/client/sound/al.c").read_text(encoding="utf-8")
    start = al.index("static void AL_WriteBinauralConfig(void);")
    end = al.index("static void al_hrtf_compat_changed(", start)
    writer = function(al, "static void AL_WriteBinauralConfig(void)\n{")
    (args.out / "al_writer.inc").write_text(al[start:end] + writer, encoding="utf-8")
    fs = (ROOT / "src/common/files.c").read_text(encoding="utf-8")
    unix = (ROOT / "src/unix/system.c").read_text(encoding="utf-8")
    (args.out / "unix_fs.inc").write_text(
        "\n\n".join([function(fs, "int FS_CreatePath(")] + [
            function(unix, signature) for signature in
            ("void Sys_FreeLibrary(", "void *Sys_LoadLibrary(", "void *Sys_GetProcAddress(")
        ]),
        encoding="utf-8",
    )
    exe = (args.out / "portable-openal").resolve()
    subprocess.run(
        ["cc", "-std=c11", "-DHAVE_CONFIG_H", "-D_GNU_SOURCE", "-DUSE_CLIENT=1",
         "-DUSE_REF=1", "-fms-extensions", "-ffunction-sections", "-fdata-sections",
         "-I", args.build, "-I", ROOT / "inc", "-I", ROOT / "src/client", "-I", args.out,
         ROOT / "tests/test_portable_openal.c", ROOT / "src/client/sound/qal.c",
         ROOT / "src/client/sound/qal_bridge.c", ROOT / "src/shared/shared.c",
         "-Wl,--gc-sections", "-lm", "-ldl", "-o", exe],
        check=True,
    )
    modes = ("absolute", "relative", "base", "readonly", "blocked", "long", "external", "cold")
    if not args.baseline:
        modes += ("external-same", "external-alias", "empty-env")
    for mode in modes:
        case = (args.out / mode).resolve()
        case.mkdir()
        (case / "home").mkdir()
        env = {"HOME": str(case / "home"), "XDG_CONFIG_HOME": str(case / "home"),
               "ALSOFT_DRIVERS": "null", "SDL_AUDIODRIVER": "dummy"}
        command = [exe, mode]
        if args.baseline:
            command.append("baseline")
        subprocess.run(command, cwd=case, env=env, check=True)
    if not args.baseline:
        check_game_errors(args.build, args.out)
        check("write")


if __name__ == "__main__":
    main()
