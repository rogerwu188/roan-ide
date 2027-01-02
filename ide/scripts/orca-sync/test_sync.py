import tempfile
import unittest
from pathlib import Path

from sync import merge, normalize, rename


class SyncTest(unittest.TestCase):
    def test_identity(self):
        self.assertEqual(rename("src/orcad/OrcaSession.ts"), "src/roand/RoanSession.ts")
        self.assertEqual(normalize("source.ts", b"Orca @orca/core ORCA_TMP /tmp/orca-id isOrcaSession com.stablyai.orca"),
                         b"ROAN IDE @roan/core ROAN_TMP /tmp/roan-id isRoanSession life.roan.ide")
        for path, data in [
            ("src/LICENSE.md", b"Orca"),
            ("file", b"orca\0"),
            ("file", b"Copyright 2026 Orca\nhttps://github.com/stablyai/orca/releases\nOrca Security"),
        ]:
            self.assertEqual(normalize(path, data), data)

    def test_three_way(self):
        base = ("100644", b"one\ntwo\nthree\n")
        local = ("100644", b"local\ntwo\nthree\n")
        with tempfile.TemporaryDirectory() as d:
            temp = Path(d)
            self.assertEqual(merge(base, local, None, temp), ("modify/delete", None))
            self.assertEqual(merge(base, base, None, temp), ("delete", None))
            self.assertEqual(merge(base, local, ("100644", b"one\ntwo\nnew\n"), temp),
                             ("merge", ("100644", b"local\ntwo\nnew\n")))
            self.assertEqual(merge(base, local, ("100644", b"new\ntwo\nthree\n"), temp)[0], "content")
