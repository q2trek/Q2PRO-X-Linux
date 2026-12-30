#!/usr/bin/env python3
"""Exercise on-demand BSP installation with a real, trusted local bot package."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import unittest

import test_update_selection as client


class MapChange(client.ClientCase):
    def play(self, conflict):
        self.prepare()
        target = self.home / "baseq2/maps/koldduel1.bsp"
        with self.client() as game:
            reply = game.command("set cl_otx_cfg_start_map q2duel5; set cl_otx_cfg_bot_warmup 2; otx_play")
            self.assertNotIn("bot data missing", reply)
            client.wait_for(lambda: "Player entered the game" in game.text(), 25)
            self.assertFalse(target.exists(), "only the requested map should be installed")
            if conflict:
                target.write_bytes(b"player map")
            game.command("cmd join; wait 4; cmd ready")
            client.wait_for(lambda: "PHASE playing" in game.command("echo PHASE $otx_session_phase"), 25)
            offset = len(game.text())
            game.command("cmd vote map koldduel1")
            client.wait_for(lambda: "ERROR:" in game.text()[offset:] or
                            "Reconnect history: active session" in game.text()[offset:], 25)
            registry = json.loads((self.root / "installed_maps.json").read_bytes())
            copied = [row for row in registry["maps"] if row["id"] == "koldduel1"]
            if conflict:
                self.assertEqual(copied, [])
                self.assertIn("a different koldduel1.bsp is installed", game.text()[offset:])
                self.assertEqual(target.read_bytes(), b"player map")
            else:
                self.assertNotIn("ERROR:", game.text()[offset:])
                package = json.loads(self.current.read_bytes())["active"]
                source = self.root / "runtime/versions" / package / "server/baseq2/maps/koldduel1.bsp"
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), digest)
                self.assertEqual(copied, [dict(id="koldduel1", package=package, sha256=digest)])
                self.assertIn("MAP koldduel1", game.command("echo MAP $cl_mapname"))
                client.wait_for(lambda: "Local game: koldduel1" in game.command("otx_status"), 8)
                self.assertRegex(game.command("otx_status"), r"koldduel1, .* [1-9]\d* bots")
            game.command("otx_stop")
            client.wait_for(lambda: "PHASE none" in game.command("echo PHASE $otx_session_phase"))

    def test_new_map(self):
        self.play(False)

    def test_long_profile(self):
        # The profile fits the engine, but Beta 19.5 movement files and the
        # second BSP exceed MAX_OSPATH when prefixed with the package path.
        padding = 150 - len(os.fsencode(self.home))
        if padding > 0:
            self.set_profile(self.home.with_name(self.home.name + "x" * padding))
        self.play(False)

    def test_conflict_after_start(self):
        self.play(True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--pak0", type=Path, required=True)
    parser.add_argument("--releases", type=Path, required=True, help="trusted Beta 14 Final or Beta 19.5 release")
    client.options, rest = parser.parse_known_args()
    client.options.client = client.options.client.resolve(strict=True)
    unittest.main(argv=[__file__, *rest], verbosity=2)
