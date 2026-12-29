#!/usr/bin/env python3
"""Verify that the PTT analyzer detects a frame straddling a window boundary."""

import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from tone_check import peak_band_rms


class ToneCheckTest(unittest.TestCase):
    def test_short_frame_and_silence(self):
        rate = 48000
        limit = 0.00182
        frame = struct.pack("<480h", *(
            round(32768 * 0.08 * math.sin(math.tau * 440 * i / rate))
            for i in range(480)
        ))
        with tempfile.TemporaryDirectory() as output:
            wav = Path(output) / "probe.wav"
            for start in (None, round(1.045 * rate), 3 * rate - 480):
                with self.subTest(start=start):
                    pcm = bytearray(3 * rate * 2)
                    if start is not None:
                        pcm[2 * start:2 * start + len(frame)] = frame
                    with wave.open(str(wav), "wb") as fd:
                        fd.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                        fd.writeframes(pcm)
                    self.assertEqual(peak_band_rms(wav, 440, 0, 3) >= limit,
                                     start is not None)


if __name__ == "__main__":
    unittest.main()
