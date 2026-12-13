import json
import subprocess
import unittest
from pathlib import Path

from backend.clocks import WallSample
from backend.time_us import Instant

ROOT = Path(__file__).resolve().parents[1]


class PrecisionTests(unittest.TestCase):
    def test_exact_pair_and_negative_epoch(self):
        for ns in (-2**63 * 1000, -1001, -1, 0, 1, 999, 1000, 2**63 * 1000 - 1):
            sample = WallSample.from_epoch_ns(ns)
            self.assertEqual(sample.epoch_ns(), ns)
            self.assertEqual(WallSample.from_wire(json.loads(json.dumps(sample.to_wire()))), sample)
        self.assertEqual(WallSample.from_epoch_ns(-1), WallSample(Instant(-1), 999))
        for ns in (2**63 * 1000, -2**63 * 1000 - 1):
            with self.assertRaises(OverflowError):
                WallSample.from_epoch_ns(ns)
        for invalid in (True, 0.5, -1, 1000, None, "1"):
            with self.assertRaises(ValueError):
                WallSample.from_wire({"unix_us": "0", "remainder_ns": invalid})

    def test_exchange_source_text_and_precision(self):
        from backend.source_time import SourceTime
        def first(name):
            data = (ROOT / f"tests/fixtures/exchanges/{name}_trades.json").read_text()
            return json.loads(data, parse_float=str)["payload"]
        token = first("kraken")["result"]["XXBTZUSD"][0][2]
        ts = SourceTime.seconds(token)
        self.assertEqual(ts.raw, token)
        self.assertEqual(ts.exact(), WallSample(Instant(1797127080830379), 200))
        self.assertEqual(ts.fraction_digits, 7)
        utc = first("coinbase")["trades"][0]["time"]
        self.assertEqual(SourceTime.utc(utc).exact().remainder_ns, 0)
        self.assertEqual(SourceTime.utc("1969-12-31T23:59:59.999999999Z").exact(),
                         SourceTime.seconds("-0.000000001").exact())
        finer = SourceTime.seconds("1.0000000001")
        self.assertEqual(finer.raw, "1.0000000001")
        with self.assertRaises(ValueError):
            finer.exact()
        self.assertEqual(SourceTime.seconds("1.0000000000").exact().epoch_ns(), 10**9)
        for bad in json.loads('[null, 1.2, "1e-9", "nan", " 123", "01.1"]'):
            with self.assertRaises((TypeError, ValueError)):
                SourceTime.seconds(bad)
        with self.assertRaises(ValueError):
            SourceTime.utc("2026-01-01T00:00:00")

    def test_bigint_wire_parity(self):
        values = [-2**63 * 1000, -1, 0, 1, 1797127080830379200, 2**63 * 1000 - 1]
        wire = [WallSample.from_epoch_ns(v).to_wire() for v in values]
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync} from 'node:fs';
            import {parsePreciseTime, formatPreciseTime} from './frontend/js/core/time_us.js';
            for (const r of [null, false, -1, 1.5, 1000, '2'])
                assert.throws(() => parsePreciseTime({unix_us:'0', remainder_ns:r}));
            assert.throws(() => formatPreciseTime(2n ** 63n * 1000n));
            console.log(JSON.stringify(JSON.parse(readFileSync(0, 'utf8')).map(pair => {
                const ns = parsePreciseTime(pair);
                assert.deepEqual(formatPreciseTime(ns), pair);
                return ns.toString();
            })));
        """
        run = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT,
                             text=True, input=json.dumps(wire), capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), [str(v) for v in values])

    def test_exchange_remainder_requires_time_and_does_not_order_events(self):
        from backend.journal_order import JournalEvent, replay_order
        def event(sequence, ns, when=Instant(5)):
            return JournalEvent("a", sequence, str(sequence), Instant(0), Instant(1),
                                exchange_time_us=when, exchange_remainder_ns=ns)
        for ns in (-1, True, 1000):
            with self.assertRaises(ValueError):
                event(1, ns)
        with self.assertRaises(ValueError):
            event(1, 0, None)
        a, b = event(1, 900), event(2, 100)
        self.assertEqual(replay_order([b, a]), (a, b))

    def test_exchange_evidence_round_trip_does_not_invent_precision(self):
        from backend.source_time import SourceTime
        from backend.journal_order import JournalEvent, replay_order
        def event(token):
            evidence = SourceTime.seconds(token)
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("CREATE TABLE evidence (source TEXT NOT NULL)")
                db.execute("INSERT INTO evidence VALUES (?)", (json.dumps(evidence.to_wire()),))
                wire = db.execute("SELECT source FROM evidence").fetchone()[0]
            decoded = SourceTime.from_wire(json.loads(wire))
            return JournalEvent("stream", 1, "command", Instant(1), Instant(2),
                                exchange_source=decoded)
        coarse = event("1.2300")
        self.assertEqual(coarse.exchange_time_us, Instant(1230000))
        assert coarse.exchange_source is not None
        self.assertEqual(coarse.exchange_source.fraction_digits, 4)
        precise = event("-0.000000001")
        self.assertEqual(precise.exchange_remainder_ns, 999)
        finer = replay_order([event("1.0000000001")])[0]
        assert finer.exchange_source is not None
        self.assertEqual(finer.exchange_source.raw, "1.0000000001")
        self.assertIsNone(finer.exchange_time_us)
        self.assertIsNone(finer.exchange_remainder_ns)
        with self.assertRaises(ValueError):
            JournalEvent("stream", 1, "command", Instant(1), Instant(2),
                         exchange_time_us=Instant(0), exchange_source=SourceTime.seconds("1"))
