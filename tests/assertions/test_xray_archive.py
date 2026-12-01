import gzip
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


PROGRAM = Path(__file__).resolve().parents[2] / "roles/deploy-rw-by-lynx/files/xray-archive.py"


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.queue = Path(tmp.name) / "queue"
        self.archive = Path(tmp.name) / "archive"
        self.queue.mkdir()
        self.archive.mkdir()

    def invoke(self, count=10, budget=65536, success=True):
        result = subprocess.run([sys.executable, PROGRAM, self.queue, self.archive, "1", str(count), str(budget)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)

    def block(self, number, data, suffix="s"):
        source = self.queue / f"@{number:024x}.{suffix}"
        source.write_bytes(data)
        return source, self.archive / (source.name + ".gz")

    def test_completed_and_legacy_blocks_and_interrupted_publish(self):
        private = ("current", "lock", "state", "previous", "processed", "newstate", "unrelated.s")
        for name in private:
            (self.queue / name).write_bytes(b"untouched")
        source, target = self.block(1, b"record\n")
        target.write_bytes(gzip.compress(source.read_bytes()))  # interrupted after publishing
        legacy = gzip.compress(b"old record\n")
        _, older = self.block(2, legacy)
        _, crash = self.block(3, b"crash record\n", "u")
        (self.archive / ".xray-archive.tmp").write_bytes(b"partial")
        self.invoke()
        self.invoke()
        self.assertEqual(sorted(p.name for p in self.queue.iterdir()), sorted(private))
        self.assertEqual(gzip.decompress(target.read_bytes()), b"record\n")
        self.assertEqual(older.read_bytes(), legacy)
        self.assertEqual(gzip.decompress(crash.read_bytes()), b"crash record\n")
        self.assertEqual(stat.S_IMODE(crash.stat().st_mode), 0o600)

    def test_collision_and_corrupt_legacy_preserve_source(self):
        source, target = self.block(1, b"first")
        target.write_bytes(gzip.compress(b"different"))
        self.invoke(success=False)
        self.assertEqual(source.read_bytes(), b"first")
        self.assertEqual(gzip.decompress(target.read_bytes()), b"different")
        target.unlink()
        source.write_bytes(gzip.compress(b"bad")[:-5])
        healthy, copied = self.block(2, b"still collected")
        self.invoke(success=False)
        self.assertTrue(source.exists())
        self.assertFalse(target.exists())
        self.assertFalse(healthy.exists())
        self.assertEqual(gzip.decompress(copied.read_bytes()), b"still collected")

    def test_count_bytes_and_oversized_block(self):
        blocks = [self.block(i, os.urandom(500)) for i in range(5)]
        self.invoke(count=3)
        self.assertEqual(sorted(self.archive.glob("*.gz")), [p for _, p in blocks[-3:]])
        newest = blocks[-1][1]
        self.invoke(budget=newest.stat().st_size)
        self.assertEqual(list(self.archive.glob("*.gz")), [newest])
        big, target = self.block(6, os.urandom(2048))
        self.invoke(budget=1024, success=False)
        self.assertTrue(big.exists())
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
