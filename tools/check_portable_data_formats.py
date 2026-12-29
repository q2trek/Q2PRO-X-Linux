#!/usr/bin/env python3
"""Exercise the portable format boundaries without opening a game window."""

import argparse
from pathlib import Path
import subprocess

from check_demo_writer_rate_contract import function
from portability_operations import check

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    fragments = {
        "geometry": ("src/client/refresh.c", ("bool VID_GetGeometry(", "void VID_SetGeometry(")),
        "md5": ("src/refresh/models.c", ("static uint32_t MD5_ParseUint(", "static int32_t MD5_ParseInt(")),
        "dmflags": ("src/client/frag_feed.c", ("void FragFeed_OnServerStatus(",)),
        "protocol": ("src/client/main.c", ("static int CL_ProtocolMask(",)),
        "route": ("src/client/arena_hud.c", ("static void load_best(", "static void save_best(")),
        "hud": ("src/client/opentdm_team_hud.c", ("static bool oth_parse_id_view_line(",)),
        "entities": ("src/client/online_music_promodj.c",
                     ("static char om_lower(", "static bool ci_prefix(", "static void decode_entities(")),
        "demo": ("src/client/demo.c", ("bool CL_WriteDemoMessage(", "void CL_Stop_f(void)\n{", "static int read_next_message(")),
        "message": ("src/common/msg.c", ("void MSG_WriteLong(", "byte *MSG_ReadData_From(", "int MSG_ReadLong_From(")),
        "save": ("src/game/g_save.c", ("static void write_data(", "static void write_int(",
                                      "static void read_data(", "static int read_int(")),
    }
    for name, (path, signatures) in fragments.items():
        source = (ROOT / path).read_text(encoding="utf-8")
        (args.out / f"{name}.inc").write_text(
            "\n\n".join(function(source, signature) for signature in signatures) + "\n",
            encoding="utf-8",
        )

    exe = args.out / "portable-data-formats"
    subprocess.run(
        ["cc", "-std=c11", "-DHAVE_CONFIG_H", "-D_GNU_SOURCE", "-DUSE_CLIENT=1",
         "-DUSE_REF=1", "-fms-extensions", "-ffunction-sections", "-fdata-sections",
         "-I", args.build, "-I", ROOT / "inc", "-I", ROOT / "src/client", "-I", args.out,
         ROOT / "tests/test_portable_data_formats.c", ROOT / "src/shared/shared.c",
         ROOT / "src/common/sizebuf.c", "-Wl,--gc-sections", "-lm", "-lz", "-o", exe],
        check=True,
    )
    subprocess.run([exe, args.out / "field.sav.gz"], check=True)
    check("long")


if __name__ == "__main__":
    main()
