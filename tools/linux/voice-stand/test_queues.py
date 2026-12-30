#!/usr/bin/env python3
"""Exercise the two LiveKit queues, a stalled OpenAL source and a pre-shutdown fatal exit."""

from pathlib import Path
import subprocess
import sys
import tempfile

TOOLS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TOOLS))
from check_demo_writer_rate_contract import function

SRC = TOOLS.parent / "src"


def production():
    lk = (SRC / "client/voicechat_lk.cpp").read_text()
    vc = (SRC / "client/voicechat.c").read_text()
    unix = (SRC / "unix/system.c").read_text()
    return "\n".join([
        lk[lk.index("#include <atomic>"):lk.index("namespace {")],
        lk[lk.index("struct vc_attempt_t"):lk.index("/* Rooms whose confirmed leave")],
        function(lk, "bool lk_gen_live("),
        function(lk, "std::shared_ptr<vc_attempt_t> lk_attempt_spawn("),
        function(lk, "void lk_attempt_reap("),
        lk[lk.index("enum class EventType"):lk.index("class Q2RoomDelegate")],
        "struct Delegate : livekit::RoomDelegate {",
        function(lk, "void onTrackSubscribed("),
        "};",
        function(lk, "void vc_lk_frame("),
        lk[lk.index("static bool skip_exit_handlers"):lk.index("void vc_lk_shutdown(")],
        function(unix, "static q_noreturn void Sys_Exit("),
        function(unix, "void Sys_Error("),
        vc[vc.index("#define VC_MAX_PARTICIPANTS"):vc.index("} vc_participant_t;") + len("} vc_participant_t;")],
        "static vc_participant_t s_participants[VC_MAX_PARTICIPANTS];",
        "static void vc_destroy_participant_audio(vc_participant_t *p);",
        vc[vc.index("static vc_participant_t *vc_find_participant("):vc.index("   OpenAL capture\n")].rsplit("/*", 1)[0],
        function(vc, "static void vc_clear_room("),
        function(vc, "static void lk_on_disconnected("),
    ])


def main():
    with tempfile.TemporaryDirectory() as out:
        root = Path(out)
        (root / "voice.inc").write_text(production())
        exe = root / "queues"
        subprocess.run(["c++", "-std=c++17", "-pthread", "-I", root, "-I", SRC / "client",
                        Path(__file__).with_suffix(".cpp"), "-o", exe], check=True)
        subprocess.run([exe], check=True, timeout=10)
        result = subprocess.run([exe, "fatal"], capture_output=True, text=True, timeout=10)
        print(result.stdout, result.stderr, f"Sys_Error exit={result.returncode}", sep="")
        if result.returncode != 1 or "FATAL: LiveKit job active" not in result.stderr:
            raise SystemExit("fatal path failed")


if __name__ == "__main__":
    main()
