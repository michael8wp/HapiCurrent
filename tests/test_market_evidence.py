import ast
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.clocks import ManualClock, WallSample
from backend.exchange_evidence import CB, KR, normalize
from backend.market_evidence import (DepthLevel, DepthSnapshot, FeeTier, Freshness, RateQuality, RateSource,
                                     TimeBasis, TradeBatch, TradePrint, VenueProfile, conformance,
                                     depth_from_evidence, fee_estimate, profile_from_evidence,
                                     trades_from_evidence, walk)
from backend.orders import OrderSide
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant

FIXTURES = Path(__file__).parent / 'fixtures' / 'exchanges'
MARKET_TABLES = ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_depth', 'market_trades', 'market_batches', 'venue_profiles')
SRC = 'https://example.test/evidence'


def evidence(name):
    return normalize((FIXTURES / (name + '.json')).read_text(encoding='utf-8'))


def book(bids=(('100', '1'),), asks=(('101', '1'),), *, family=CB, instrument='BTC-USD', limit=5,
         received=(1000, None), seq=None, source_time=(None, None), cursor=None):
    def levels(rows):
        return tuple(DepthLevel(p, s) for p, s in rows)
    src_us, src_ns = source_time
    return DepthSnapshot(family, instrument, levels(bids), levels(asks), limit, Instant(received[0]),
                         received[1], SRC, source_us=None if src_us is None else Instant(src_us),
                         source_remainder_ns=src_ns, sequence=seq, trade_cursor=cursor)


def prints(*rows, family=KR, instrument='XXBTZUSD', cursor=None, received=(5000, None)):
    trades = tuple(TradePrint(str(i), price, '0.1', 'b', Instant(t), None) for i, price, t in rows)
    return TradeBatch(family, instrument, trades, Instant(received[0]), received[1], SRC, cursor=cursor)


TIERS = (FeeTier('base', '0', '0.004', '0.006'), FeeTier('t1', '10000', '0.0025', '0.004'))


def profile(**changes):
    base = VenueProfile(family=CB, instrument='BTC-USD', base='BTC', quote='USD', version=1,
                        effective_us=Instant(1000), effective_remainder_ns=None, source=SRC, status='online',
                        price_step='0.01', base_step='0.00000001', quote_step='0.01', minimum_base='0.00000001',
                        minimum_quote='1', minimum_cost=None, fee_currency=None, tiers=TIERS, tier='base',
                        rate_quality=RateQuality.ESTIMATE, rate_source=RateSource.PUBLIC_SCHEDULE)
    return replace(base, **changes)


class MarketContractTests(unittest.TestCase):
    def test_base_sell_fee_bound_covers_split_rounding_and_both_roles(self):
        from backend.market_evidence import base_sell_fee_bound
        prof = profile(fee_currency='BTC', tiers=(FeeTier('base', '0', '0.006', '0.004'),))
        self.assertEqual(fee_estimate(prof, 100, 'maker').reason, 'base_quantity_required')
        self.assertEqual(base_sell_fee_bound(prof, 100, max_charges=1), 1)
        self.assertEqual(base_sell_fee_bound(prof, 100, max_charges=2), 2)
        self.assertEqual(base_sell_fee_bound(prof, 1000, max_charges=1), 6)
        zero = replace(prof, tiers=(FeeTier('base', '0', '0', '0'),))
        self.assertEqual(base_sell_fee_bound(zero, 100, max_charges=5), 0)
        for n in (None, 0, -1, True, 1.1):
            with self.assertRaises(ValueError):
                base_sell_fee_bound(prof, 100, max_charges=n)
        for unknown in (replace(prof, tier=None), profile(), profile(fee_currency='EUR')):
            with self.assertRaises(ValueError):
                base_sell_fee_bound(unknown, 100, max_charges=2)


    def test_depth_from_fixtures_keeps_exact_levels_and_precision(self):
        cb = depth_from_evidence(evidence('coinbase_book'))
        self.assertEqual((cb.family, cb.instrument, cb.depth_limit), (CB, 'BTC-USD', 5))
        self.assertEqual((cb.bids[0].price, cb.bids[0].size, cb.asks[0].price), ('47831.14', '0.00471068', '47831.15'))
        # Microsecond text: floor microseconds known, nanosecond remainder unknown, never 0.
        self.assertEqual((cb.source_us, cb.source_remainder_ns), (Instant(1797127072506467), None))
        self.assertEqual((cb.received_us, cb.received_remainder_ns), (Instant(1797127073281980), None))
        self.assertTrue(cb.truncated)
        kr = depth_from_evidence(evidence('kraken_book'))
        self.assertIsNone(kr.source_us)
        self.assertEqual((kr.asks[0].price, kr.bids[0].time_us, kr.bids[0].time_remainder_ns),
                         ('47826.10000', Instant(1797127083000000), None))
        self.assertTrue(kr.truncated)
        self.assertIsNone(kr.sequence)
        with self.assertRaises(ValueError):
            depth_from_evidence(evidence('kraken_trades'))

    def test_malformed_depth_is_rejected(self):
        cases = dict(
            crossed=dict(bids=(('101', '1'),), asks=(('101', '1'),)),
            disordered_bids=dict(bids=(('99', '1'), ('100', '1'))),
            duplicate_price=dict(asks=(('101', '1'), ('101', '2'))),
            disordered_asks=dict(asks=(('102', '1'), ('101', '1'))),
            excess_depth=dict(asks=(('101', '1'), ('102', '1')), limit=1),
            zero_size=dict(bids=(('100', '0'),)),
            negative_price=dict(bids=(('-1', '1'),)),
            exponent=dict(bids=(('1e2', '1'),)),
            empty=dict(bids=(), asks=()),
            family=dict(family='binance'),
            remainder=dict(received=(1000, 1000)),
            fake_remainder=dict(source_time=(None, 5)),
            sequence=dict(seq=-1),
            cursor=dict(cursor=' x'),
        )
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises((ValueError, TypeError)):
                book(**change)
        with self.assertRaises(TypeError):
            DepthLevel(100.0, '1')
        self.assertFalse(book(asks=()).truncated)  # one-sided is allowed and explicit

    def test_freshness_is_explicit_and_never_fabricates_nanoseconds(self):
        snap = book(received=(1000, None))
        fresh = lambda us, ns, **kw: snap.freshness(Instant(us), ns, max_age_us=10, **kw)
        self.assertIs(fresh(1009, None), Freshness.FRESH)
        self.assertIs(fresh(1010, 999), Freshness.STALE)  # unknown receipt remainder fails closed
        self.assertIs(fresh(1011, None), Freshness.STALE)
        self.assertIs(fresh(999, None), Freshness.FUTURE)
        self.assertIs(fresh(1000, 0), Freshness.FRESH)  # same microsecond is not provably future
        self.assertIs(fresh(1000, None, basis=TimeBasis.SOURCE), Freshness.UNKNOWN)
        exact = book(received=(1000, 500))
        self.assertIs(exact.freshness(Instant(1010), 500, max_age_us=10), Freshness.FRESH)
        self.assertIs(exact.freshness(Instant(1010), 501, max_age_us=10), Freshness.STALE)
        self.assertIs(exact.freshness(Instant(1000), 499, max_age_us=10), Freshness.FUTURE)
        sourced = book(source_time=(900, 1))
        self.assertIs(sourced.freshness(Instant(950), None, max_age_us=10, basis=TimeBasis.SOURCE), Freshness.STALE)
        with self.assertRaises(TypeError):
            snap.freshness(Instant(1000), None)  # no default threshold before D4
        with self.assertRaises(ValueError):
            snap.freshness(Instant(1000), None, max_age_us=-1)

    def test_walking_depth_is_exact_and_the_only_slippage(self):
        snap = book(bids=(('100', '1'), ('99', '3')), asks=(('101', '1'), ('102', '2')))
        buy = walk(snap, OrderSide.BUY, Fraction(2))
        self.assertEqual((buy.filled, buy.cost, buy.levels, buy.exhausted), (2, 203, 2, False))
        self.assertEqual(buy.impact, Fraction(1))  # 203 - 2 * 101; no separate slippage term exists
        self.assertEqual(walk(snap, OrderSide.SELL, Fraction(1, 3)).cost, Fraction(100, 3))
        sell = walk(snap, OrderSide.SELL, Fraction(5))
        self.assertEqual((sell.filled, sell.cost, sell.exhausted, sell.truncated), (4, 397, True, False))
        self.assertTrue(walk(book(asks=(('101', '1'),), limit=1), OrderSide.BUY, Fraction(2)).truncated)
        with self.assertRaises(ValueError):
            walk(snap, OrderSide.BUY, Fraction(0))
        with self.assertRaises(TypeError):
            walk(snap, OrderSide.BUY, 1.5)
        self.assertFalse([f for f in VenueProfile.__dataclass_fields__ if 'slippage' in f])
        fee = fee_estimate(profile(), buy.cost, 'taker')
        self.assertEqual((fee.amount, fee.quality), (Fraction(203) * Fraction('0.006'), RateQuality.ESTIMATE))

    def test_trade_batches_normalize_ids_and_keep_nanoseconds(self):
        kr = trades_from_evidence(evidence('kraken_trades'))
        self.assertEqual([t.trade_id for t in kr.trades], [str(i) for i in range(121409349, 121409354)])
        first = kr.trades[0]
        self.assertEqual((first.time_us, first.time_remainder_ns), (Instant(1797127080830379), 200))
        self.assertEqual(kr.cursor, '1797127086209908736')
        self.assertEqual(kr.id_gaps, ())
        cb = trades_from_evidence(evidence('coinbase_trades'))
        self.assertEqual([t.trade_id for t in cb.trades], [str(i) for i in range(1184123095, 1184123100)])
        self.assertIsNone(cb.trades[0].time_remainder_ns)
        self.assertEqual(prints((1, '1', 10), (2, '1', 11), (5, '1', 12)).id_gaps, (('3', '4'),))
        with self.assertRaises(ValueError):
            prints((1, '1', 10), (1, '1', 10))
        with self.assertRaises(ValueError):  # time order contradicts trade IDs
            prints((1, '1', 11), (2, '1', 10))
        with self.assertRaises(ValueError):
            prints((1, '1.0e1', 10))
        with self.assertRaises(ValueError):
            trades_from_evidence(evidence('kraken_book'))

    def test_profile_rates_are_never_exact_without_account_evidence(self):
        cb = profile_from_evidence(evidence('coinbase_product'), version=1,
                                   effective_us=Instant(1797127070243258), effective_remainder_ns=None)
        self.assertEqual((cb.price_step, cb.base_step, cb.quote_step, cb.minimum_quote, cb.minimum_base),
                         ('0.01', '0.00000001', '0.01', '1', '0.00000001'))
        self.assertIs(cb.rate_quality, RateQuality.UNAVAILABLE)
        self.assertEqual((cb.tiers, cb.tier, cb.fee_currency), ((), None, None))
        unavailable = fee_estimate(cb, Fraction(100), 'taker')
        self.assertEqual((unavailable.amount, unavailable.reason), (None, 'rates_unavailable'))
        kr = profile_from_evidence(evidence('kraken_product'), version=1, effective_us=Instant(1),
                                   effective_remainder_ns=None)
        # Never derive Kraken order steps from display precision.
        self.assertEqual((kr.price_step, kr.base_step, kr.minimum_base, kr.minimum_cost), ('0.1', None, '0.00006', '0.5'))
        for bad in (dict(rate_quality=RateQuality.EXACT),
                    dict(rate_quality=RateQuality.ESTIMATE, tiers=()),
                    dict(rate_quality=RateQuality.UNAVAILABLE),
                    dict(rate_source=RateSource.ACCOUNT),
                    dict(tier='missing'),
                    dict(tiers=(FeeTier('a', '5', '0.1', '0.1'),), tier='a'),
                    dict(tiers=(FeeTier('a', '0', '0.1', '0.1'), FeeTier('b', '0', '0.1', '0.1')), tier='a'),
                    dict(price_step='0'), dict(version=0), dict(minimum_quote='-1'), dict(fee_currency='')):
            with self.subTest(bad), self.assertRaises((ValueError, TypeError)):
                profile(**bad)
        with self.assertRaises(ValueError):
            FeeTier('a', '0', '1', '0.1')  # rates must stay below 1
        estimate = profile()
        self.assertEqual(fee_estimate(estimate, Fraction(1000), None).reason, 'unknown_liquidity')
        self.assertIsNone(fee_estimate(estimate, Fraction(1000), None).amount)
        self.assertEqual(fee_estimate(replace(estimate, tier=None), Fraction(1000), 'maker').reason, 'unknown_tier')
        maker = fee_estimate(estimate, Fraction(1000), 'maker')
        self.assertEqual((maker.amount, maker.quality, maker.currency, maker.reason),
                         (Fraction(4), RateQuality.ESTIMATE, None, None))
        self.assertIsNotNone(profile(rate_source=RateSource.ACCOUNT, rate_quality=RateQuality.EXACT))

    def test_increments_and_minimums_are_exact(self):
        cb = profile()
        self.assertIsNone(conformance(cb, Fraction('0.001'), Fraction('47831.14')))
        self.assertEqual(conformance(cb, Fraction('0.001'), Fraction('47831.145')), 'price_increment')
        self.assertEqual(conformance(cb, Fraction('0.000000001'), Fraction('47831.14')), 'base_increment')
        self.assertEqual(conformance(cb, Fraction('0.00001'), Fraction('47831.14')), 'below_minimum_quote')
        kr = profile(family=KR, instrument='XXBTZUSD', base='XXBT', quote='ZUSD', price_step='0.1', base_step=None,
                     quote_step=None, minimum_base='0.00006', minimum_quote=None, minimum_cost='0.5')
        self.assertEqual(conformance(kr, Fraction('0.001'), Fraction('47826.1')), 'unknown_base_increment')
        kr = replace(kr, base_step='0.00000001')
        self.assertEqual(conformance(kr, Fraction('0.00005'), Fraction('47826.1')), 'below_minimum_base')
        self.assertEqual(conformance(replace(kr, minimum_base='0.000001'), Fraction('0.000001'), Fraction('47826.1')),
                         'below_minimum_cost')

    def test_market_modules_are_offline_and_paper_only(self):
        banned = {'socket', 'http', 'urllib', 'requests', 'httpx', 'aiohttp', 'websocket', 'websockets'}
        for name in ('market_evidence', 'market_store'):
            tree = ast.parse((Path(__file__).parents[1] / 'backend' / (name + '.py')).read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    roots = [a.name.split('.')[0] for a in node.names] if isinstance(node, ast.Import) else [
                        (node.module or '').split('.')[0]]
                    self.assertFalse(banned & set(roots), name)


class MarketStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(5000), 7))
        self.store = self.connect()

    def connect(self):
        return SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})

    def test_depth_round_trips_retries_and_is_append_only(self):
        cb = depth_from_evidence(evidence('coinbase_book'))
        rec = self.store.record_depth(cb, command_id='d1')
        self.assertEqual((rec.revision, rec.sequence_gap, rec.recorded), (1, False, WallSample(Instant(5000), 7)))
        self.assertEqual(self.store.record_depth(cb, command_id='d1'), rec)
        with self.assertRaises(ValueError):
            self.store.record_depth(replace(cb, trade_cursor='other'), command_id='d1')
        self.assertEqual(self.connect().latest_depth(CB, 'BTC-USD').snapshot, cb)
        self.assertIsNone(self.store.latest_depth(KR, 'XXBTZUSD'))
        with closing(sqlite3.connect(self.store.path)) as db:
            for sql in ('UPDATE market_depth SET source=source', 'DELETE FROM market_depth'):
                with self.assertRaises(sqlite3.DatabaseError):
                    db.execute(sql)
            self.assertEqual(db.execute('SELECT count(*) FROM market_depth').fetchone(), (1,))

    def test_depth_rejects_out_of_order_and_flags_sequence_gaps(self):
        record = lambda snap, cmd: self.store.record_depth(snap, command_id=cmd)
        self.assertFalse(record(book(seq=10, received=(1000, None)), 's10').sequence_gap)
        for cmd, snap in (('again', book(seq=10, received=(1001, None))), ('older', book(seq=9, received=(1002, None)))):
            with self.subTest(cmd), self.assertRaisesRegex(ValueError, 'out-of-order'):
                record(snap, cmd)
        self.assertTrue(record(book(seq=12, received=(1003, None)), 's12').sequence_gap)
        self.assertFalse(record(book(seq=13, received=(1004, None)), 's13').sequence_gap)
        with self.assertRaisesRegex(ValueError, 'out-of-order'):  # receipt provably earlier
            record(book(received=(1003, None)), 'early')
        same = record(book(received=(1004, 0)), 'same-us')  # same microsecond, unknown remainder
        self.assertEqual((same.revision, same.sequence_gap), (4, False))
        other = record(book(family=KR, instrument='XXBTZUSD', seq=1, received=(1, None)), 'kr')
        self.assertEqual(other.revision, 1)
        self.assertEqual(self.store.latest_depth(CB, 'BTC-USD').snapshot.sequence, None)
        with self.assertRaises(ValueError):
            record(book(seq=20, received=(2000, None)), 's10')  # command IDs are global

    def test_trade_batches_dedupe_flag_gaps_and_reject_stale_replays(self):
        kr = trades_from_evidence(evidence('kraken_trades'))
        first = self.store.record_trades(kr, command_id='t1')
        self.assertEqual((first.revision, first.new, first.overlap, first.gap), (1, 5, 0, None))
        self.assertEqual(self.store.trade_state(KR, 'XXBTZUSD'), ('121409353', '1797127086209908736'))
        self.assertEqual(self.store.record_trades(kr, command_id='t1'), first)
        base = 1797127090000000
        nxt = replace(kr, trades=kr.trades[-2:] + tuple(
            TradePrint(str(i), '47826.1', '0.1', 'b', Instant(base + i % 10), None) for i in (121409354, 121409355)),
            cursor='c2')
        second = self.store.record_trades(nxt, command_id='t2')
        self.assertEqual((second.new, second.overlap, second.gap), (2, 2, None))
        gapped = prints((121409358, '47826.1', base + 20), cursor='c3')
        self.assertEqual(self.store.record_trades(gapped, command_id='t3').gap, ('121409356', '121409357'))
        self.assertEqual(self.store.trade_state(KR, 'XXBTZUSD'), ('121409358', 'c3'))
        with self.assertRaisesRegex(ValueError, 'out-of-order'):
            self.store.record_trades(prints((121409350, '47826.1', base)), command_id='t4')
        conflict = replace(kr.trades[-1], price='1')
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            self.store.record_trades(replace(gapped, trades=(conflict, TradePrint('121409359', '47826.1', '0.1', 'b', Instant(base + 30), None))), command_id='t5')
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM market_trades').fetchone(), (8,))
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute('DELETE FROM market_trades')
        empty = self.store.record_trades(prints(cursor='c4'), command_id='t6')
        self.assertEqual((empty.new, empty.gap), (0, None))
        self.assertEqual(self.store.trade_state(KR, 'XXBTZUSD'), ('121409358', 'c4'))

    def test_profile_versions_and_time05_effective_lookup(self):
        v1 = profile()
        v2 = profile(version=2, effective_us=Instant(2000), effective_remainder_ns=500, tier='t1')
        self.assertEqual(self.store.record_profile(v1, command_id='p1'), v1)
        self.assertEqual(self.store.record_profile(v1, command_id='p1'), v1)
        self.store.record_profile(v2, command_id='p2')
        for cmd, bad in (('skip', profile(version=4, effective_us=Instant(3000))),
                         ('dup', profile(version=2, effective_us=Instant(3000))),
                         ('back', profile(version=3, effective_us=Instant(2000), effective_remainder_ns=499))):
            with self.subTest(cmd), self.assertRaises(ValueError):
                self.store.record_profile(bad, command_id=cmd)
        at = lambda us, ns: self.store.profile_at(CB, 'BTC-USD', Instant(us), ns)
        self.assertIsNone(at(999, None))
        self.assertEqual(at(1999, None), v1)
        self.assertEqual(at(2000, 499), v1)
        self.assertEqual(at(2000, 500), v2)
        self.assertEqual(at(2000, None), v2)  # same microsecond, unknown remainder: floor comparison
        self.assertEqual(self.connect().profile_at(CB, 'BTC-USD', Instant(10**9), None), v2)
        with self.assertRaisesRegex(ValueError, 'account'):
            self.store.record_profile(profile(version=3, effective_us=Instant(4000), rate_source=RateSource.ACCOUNT,
                                              rate_quality=RateQuality.EXACT), command_id='acct')
        with closing(sqlite3.connect(self.store.path)) as db, self.assertRaises(sqlite3.DatabaseError):
            db.execute("UPDATE venue_profiles SET rate_quality='exact'")

    def test_upgrade_v9_to_v10_and_damaged_v9_stays(self):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            for table in MARKET_TABLES:
                db.execute(f'DROP TABLE {table}')
            db.execute('PRAGMA user_version=9')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        self.assertEqual(migrated.record_depth(book(), command_id='d1').revision, 1)
        with closing(sqlite3.connect(self.store.path)) as db:
            for table in MARKET_TABLES:
                db.execute(f'DROP TABLE {table}')
            db.execute('DROP TRIGGER order_event_order')
            db.execute('PRAGMA user_version=9')
            db.commit()
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (9,))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='market_depth'").fetchone())


if __name__ == '__main__':
    unittest.main()
