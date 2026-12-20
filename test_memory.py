"""Bounded loading of large archives and dashboard samples."""

import gc
import hashlib
import json
import shutil
import subprocess
import tempfile
import tracemalloc
import unittest
from datetime import datetime
from pathlib import Path

from core import BEIJING, Store


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = datetime(2026, 11, 8, 12, tzinfo=BEIJING).timestamp()
        self.store = Store(self.root / "quota.sqlite3", clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_compact_samples_keep_every_rendered_point_in_all_chart_modes(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required to compare the actual chart function")
        self.store.set("current", {"account": "one"})
        with self.store.connect() as db:
            # Cover exact hour boundaries, missing hours, null weekly readings,
            # and minute/check timestamps that fall into different hour buckets.
            for index in range(10081):
                minute = self.now - (10080 - index) * 60
                if index % 287 in range(190, 270):
                    continue
                secondary = None if index % 17 == 0 else index % 101
                db.execute(
                    "INSERT INTO quota_samples VALUES (?,?,?,?,?)",
                    ("one", minute, minute + (0 if index % 3 == 0 else 13), index % 101, secondary),
                )
        full = self.store.quota_history(now=self.now + 13)
        compact = self.store.quota_history(now=self.now + 13, compact=True)
        self.assertLessEqual(len(compact), 640)
        self.assertGreater(len(full), len(compact) * 10)
        script = r"""
const fs = require('node:fs'), assert = require('node:assert/strict');
const {chartData: chart} = require('./chart-data.js');
const {full, compact, now} = JSON.parse(fs.readFileSync(0, 'utf8'));
for (const key of ['primaryRemaining', 'secondaryRemaining']) {
  const duration = key === 'primaryRemaining' ? 18000 : 7 * 86400;
  for (const planning of [false, true]) {
    for (const offset of [0, 1, 59, 3600, duration - 60]) {
      const start = now - duration + offset, end = now;
      assert.deepEqual(chart(compact, start, end, key, planning), chart(full, start, end, key, planning));
    }
  }
}
"""
        result = subprocess.run(
            [node, "-e", script],
            input=json.dumps({"full": full, "compact": compact, "now": self.now + 13}),
            capture_output=True,
            text=True,
            cwd=Path(__file__).resolve().parent,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_large_legacy_archive_merges_with_bounded_memory_and_exact_backup(self):
        legacy = self.root / "triggers"
        legacy.mkdir()
        source = legacy / "quota-triggers-2026-11.jsonl"
        record = {
            "time": "2026-11-08T00:00:00+08:00",
            "kind": "trigger",
            "detail": {"text": "x" * 4096},
        }
        with source.open("w", encoding="utf-8") as output:
            for number in range(1000):
                output.write(json.dumps(dict(record, id=number)) + "\n")
        with source.open("rb") as content:
            expected_digest = hashlib.file_digest(content, "sha256").hexdigest()
        gc.collect()
        tracemalloc.start()
        try:
            self.store._archive_events()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertIsNone(self.store._archive_error)
        self.assertLess(peak, 2 * 1024 * 1024)
        self.assertFalse(source.exists())
        target = self.store.log_dir / "quota-starter-2026-11.jsonl"
        with target.open(encoding="utf-8") as content:
            for number, line in enumerate(content):
                self.assertEqual(json.loads(line), dict(record, id=number))
        self.assertEqual(number, 999)
        backups = list((self.root / "legacy-archive-backups").glob("*.bak"))
        self.assertEqual(len(backups), 1)
        with backups[0].open("rb") as saved:
            self.assertEqual(hashlib.file_digest(saved, "sha256").hexdigest(), expected_digest)


if __name__ == "__main__":
    unittest.main()
