import json
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path

from backend.time_us import Instant

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "tests/fixtures/time_us.json").read_text(encoding="utf-8"))


class TimeBoundaries(unittest.TestCase):
    def test_canonical_wire(self):
        for value in CASES["valid"]:
            self.assertEqual(Instant.from_wire(value), Instant(int(value)))
            self.assertEqual(Instant(int(value)).to_wire(), value)
        for value in CASES["invalid"]:
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError, OverflowError)):
                Instant.from_wire(value)

    def test_sqlite_json_bigint_round_trip(self):
        self.assertTrue((ROOT / "frontend/js/core/time_us.js").is_file())
        instants = [Instant(int(value)) for value in CASES["valid"]]
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE events (recorded_us INTEGER NOT NULL)")
            db.executemany("INSERT INTO events VALUES (?)", [(i.unix_us,) for i in instants])
            rows = db.execute("SELECT recorded_us, typeof(recorded_us) FROM events ORDER BY rowid")
            wire = []
            for value, kind in rows:
                self.assertEqual(kind, "integer")
                wire.append(Instant(value).to_wire())
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync} from 'node:fs';
            import {parseTimeUs, formatTimeUs} from './frontend/js/core/time_us.js';
            const {valid, invalid} = JSON.parse(readFileSync(0, 'utf8'));
            for (const x of invalid) assert.throws(() => parseTimeUs(x));
            for (const x of [0, 1n << 63n, -(1n << 63n) - 1n]) assert.throws(() => formatTimeUs(x));
            console.log(JSON.stringify(valid.map(x => {
                const us = parseTimeUs(x);
                assert.equal(us, BigInt(x));
                return formatTimeUs(us);
            })));
        """
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script], cwd=ROOT,
            input=json.dumps(dict(CASES, valid=wire)), text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([Instant.from_wire(x) for x in json.loads(result.stdout)], instants)
