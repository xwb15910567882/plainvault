import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from offline import snapshot


class Offline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.current = self.root / "CURRENT.md"

    def cli(self, *args):
        return subprocess.run([sys.executable, "-IB", Path(__file__).with_name("offline.py").resolve(),
                               *args], cwd=self.root, capture_output=True)

    def test_mirror(self):
        data = b"<!-- current-brief:start -->\r\nabc\r\n<!-- current-brief:end -->"
        self.current.write_bytes(data)
        result = self.cli("brief", "CURRENT.md")
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"short_revision_id: BA7816BF", result.stdout)
        mirror = self.root / "mirror.md"
        mirror.write_bytes(result.stdout)
        args = ("brief", "CURRENT.md", "--compare", "mirror.md")
        self.assertEqual(self.cli(*args).returncode, 0)
        mirror.write_bytes(result.stdout + b"extra")
        self.assertIn(b"POINTER_MISMATCH", self.cli(*args).stderr)
        self.assertEqual(self.current.read_bytes(), data)
        for bad in (data * 2, data[:30], data.replace(b"abc", b" ")):
            self.current.write_bytes(bad)
            self.assertNotEqual(self.cli("brief", "CURRENT.md").returncode, 0)

    def test_boundary(self):
        for path in ("../CURRENT.md", str(self.current), "missing.md"):
            self.assertIn(b"UNKNOWN", self.cli("brief", path).stderr)

    def test_snapshot(self):
        now = datetime(2030, 1, 8, tzinfo=timezone.utc)
        row = dict(source=dict(path="演示"), endTime="2030-01-01T00:00:00Z", stats=dict(errorCount=0))
        self.assertEqual(snapshot(row, "演示", 7, now), "RECENT_REPORT")
        self.assertEqual(snapshot(row, "演示", 6, now), "STALE")
        self.assertEqual(snapshot([row, row], "演示", 7, now), "UNKNOWN")
        latest = dict(row, endTime="2030-01-02T00:00:00Z", stats=dict(errorCount=1))
        self.assertEqual(snapshot([latest, row], "演示", 7, now), "SNAPSHOT_ERRORS")
        (self.root / "samples.json").write_text(json.dumps(row, ensure_ascii=False), encoding="utf8")
        result = self.cli("snapshot", "samples.json", "--source", "其他", "--days", "7")
        self.assertIn(b"NO_SNAPSHOT", result.stderr)


if __name__ == "__main__":
    unittest.main()
