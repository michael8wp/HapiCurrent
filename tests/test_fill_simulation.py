"""EX-03 paper fill simulation: pure fill-model contract, Standard Conservative Queue, store wiring (v11)."""

import ast
import json
import math
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from backend import fill_model
from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.clocks import ManualClock, WallSample
from backend.exchange_evidence import CB, KR
from backend.fill_model import (Channel, ComparativeAnchoredQueue, ConservativeQueueModel, Eligibility, FillContext,
                                FillModel, LiquidityLedger, MarketView, PriceCrossingReference, Residual, SimClock,
                                SimEnvironment, SimOrder, depth_key, evaluate_batch, proposal_violation)
from backend.fill_store import SIM_TABLES
from backend.manual_funding import FundingRequest, Initiator
from backend.market_evidence import (COINBASE_US_INTRO, COINBASE_US_INTRO_SOURCE, DepthLevel, DepthSnapshot, FeeTier,
                                     RateQuality, RateSource, TradePrint, VenueProfile)
from backend.orders import OrderIntent, OrderSide, OrderState, OrderType, TimeInForce, TradingMode
from backend.performance import CostMethod, Mark
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook

BTC = 10**8
T0 = 10_000_000
SRC = 'https://example.test/evidence'
PERF, SHADOW, DIAG = SimEnvironment.PERFORMANCE, SimEnvironment.SHADOW, SimEnvironment.DIAGNOSTIC
ASKS = (('100', '0.5'), ('101', '1'))
BIDS = (('99', '1'), ('98', '2'))
GTC, GTD, IOC, FOK = TimeInForce.GTC, TimeInForce.GTD, TimeInForce.IOC, TimeInForce.FOK
LIMIT, MARKET = OrderType.LIMIT, OrderType.MARKET
SIDES = (('BUY', 'buy'), ('SELL', 'sell'))
MODEL = ConservativeQueueModel(aggressor=SIDES)
LATER = (T0 + 1_000_000, 0)


def levels(rows):
    return tuple(DepthLevel(p, s) for p, s in rows)


def snap(bids=BIDS, asks=ASKS, *, received=(T0, 0), source=(T0 - 50_000, None), family=CB, instrument='BTC-USD',
         limit=5, cursor=None):
    return DepthSnapshot(family, instrument, levels(bids), levels(asks), limit, Instant(received[0]), received[1], SRC,
                         None if source[0] is None else Instant(source[0]), source[1], None, cursor)


def trade(tid, price, size, side='SELL', at=T0 + 200_000, ns=None):
    return TradePrint(str(tid), price, size, side, None if at is None else Instant(at), ns)


def profile(**changes):
    base = VenueProfile(CB, 'BTC-USD', 'BTC', 'USD', 1, Instant(1000), None, COINBASE_US_INTRO_SOURCE[0], 'online',
                        '0.01', '0.00000001', '0.01', '0.00000001', '1', None, 'USD', (COINBASE_US_INTRO,), 'intro',
                        RateQuality.ESTIMATE, RateSource.PUBLIC_SCHEDULE)
    return replace(base, **changes)


def order(units=BTC, price='100.5', side='buy', kind=LIMIT, tif=GTC, *, client='o1', seq=1, filled=0, expires=None,
          budget=None, submitted=(T0 - 100_000, 0)):
    exp_us, exp_ns = (None, None) if expires is None else (Instant(expires[0]), expires[1])
    return SimOrder(client, seq, OrderSide(side), kind, tif, units, filled, price, 'BTC', 'USD', 8, 2,
                    Instant(submitted[0]), submitted[1], exp_us, exp_ns, budget)


def market(snapshot='default', trades=(), *, gaps=(), refilled=None, channel=Channel.REST, offset=0, mono=None,
           family=CB, instrument='BTC-USD'):
    snapshot = snap() if snapshot == 'default' else snapshot
    return MarketView(family, instrument, snapshot, None if snapshot is None else 'depth-1',
                      None if snapshot is None else channel, mono, tuple(trades), ('batch-1',) if trades else (),
                      tuple(gaps), refilled, offset)


def ctx(o, view=None, *, queue=None, ledger=None, now=(T0 + 100_000, 0), mono=None, prof='default', env=PERF,
        strategy=('trend', 'v1'), risk=None):
    return FillContext(o, view or market(), profile() if prof == 'default' else prof, SimClock(Instant(now[0]), now[1], mono),
                       queue, ledger or LiquidityLedger(), env, 'dev-abc123', strategy, risk)


def anchored(o, model=MODEL, **kw):
    first = model.evaluate(ctx(o, **kw))
    assert first.residual is Residual.REST and first.fill is None, first
    return first.queue_after


def step(o, queue, trades, model=MODEL, now=LATER, **kw):
    return model.evaluate(ctx(o, market(None, trades, **kw), queue=queue, now=now))


class FillModelTests(unittest.TestCase):
    def test_sell_reserve_checks_fee_against_both_position_and_free_asset(self):
        from backend.fee_reservation import plan_base_sell
        prof = profile(fee_currency='BTC')
        args: dict = dict(profile=prof, principal=100, max_fills=2, position_units=152,
                    other_principal=49, other_fees=1, free_units=102)
        hold = plan_base_sell(**args)
        self.assertEqual((hold.principal, hold.fees, hold.total), (100, 2, 102))
        for change, reason in [({'position_units': 151}, 'position'), ({'free_units': 101}, 'free'),
                               ({'other_fees': 2}, 'position'), ({'max_fills': None}, 'bound')]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                plan_base_sell(**{**args, **change})

    def test_sell_reserve_split_replay_release_and_profile_drift(self):
        from backend.fee_reservation import plan_base_sell, SellCharge, replay_sell
        prof = profile(fee_currency='BTC')
        budget = plan_base_sell(profile=prof, principal=100, max_fills=2, position_units=102,
                                other_principal=0, other_fees=0, free_units=102)
        first = SellCharge(execution='a', profile=prof, role='maker', units=1, asset='BTC', fee=1)
        last = replace(first, execution='b', units=99, role='taker')
        partial = replay_sell(budget, [first])
        self.assertEqual((partial.remaining.principal, partial.remaining.fees, partial.released), (99, 1, 0))
        filled = replay_sell(budget, [first, last])
        self.assertEqual((filled.remaining.total, filled.paid, filled.released), (0, 2, 0))
        self.assertEqual(filled, replay_sell(budget, [first, last]))
        self.assertEqual(replay_sell(budget, [first], cancel=True).released, 100)
        self.assertEqual(replay_sell(budget, [replace(first, units=100)]).released, 1)
        for bad, why in [(first, 'duplicate'), (replace(last, units=98), 'fill limit'),
                         (replace(last, asset='USD'), 'asset'), (replace(last, fee=0), 'fee'),
                         (replace(last, units=100), 'quantity'), (replace(last, fee=True), 'fee'),
                         (replace(last, profile=replace(prof, version=2)), 'profile'),
                         (replace(last, profile=replace(prof, tier=None)), 'profile')]:
            with self.subTest(why=why), self.assertRaisesRegex(ValueError, why):
                replay_sell(budget, [first, bad])
        with self.assertRaisesRegex(ValueError, 'terminal'):
            replay_sell(budget, [first, last], cancel=True)

    def test_sell_reserve_matches_model_rounding_for_each_role(self):
        from backend.fee_reservation import plan_base_sell, SellCharge, replay_sell
        prof = profile(fee_currency='BTC')
        resting = order(BTC, '101', side='sell')
        view = market(None, [trade(1, '101', '1.30000001', 'BUY')])
        maker = MODEL.evaluate(ctx(resting, view, queue=anchored(resting, prof=prof), now=LATER, prof=prof)).fill
        taker = MODEL.evaluate(ctx(order(BTC // 2, '99', side='sell'), prof=prof)).fill
        for fill, expected_role in ((maker, 'maker'), (taker, 'taker')):
            assert fill is not None and fill.fee_units is not None and fill.fee_asset is not None
            self.assertEqual(fill.liquidity, expected_role)
            initial = plan_base_sell(profile=prof, principal=fill.base_units, max_fills=1,
                                     position_units=BTC, other_principal=0, other_fees=0, free_units=BTC)
            charge = SellCharge(execution='one', profile=prof, role=fill.liquidity,
                                units=fill.base_units, asset=fill.fee_asset, fee=fill.fee_units)
            result = replay_sell(initial, [charge])
            self.assertEqual(result.paid, fill.fee_units)
            self.assertEqual(initial.total, fill.base_units + result.paid + result.released)
            self.assertEqual(result.remaining.total, 0)

    def test_base_denomination_uses_executed_quantity_not_quote_notional(self):
        prof = profile(fee_currency='BTC')
        for side, price in [('buy', '100'), ('sell', '99')]:
            with self.subTest(side=side):
                fill = MODEL.evaluate(ctx(order(BTC // 2, price, side=side), prof=prof)).fill
                assert fill is not None
                self.assertEqual((fill.fee_asset, fill.fee_exact, fill.fee_units),
                                 ('BTC', Fraction(450000), 450000))
        resting = order(BTC, '99')
        view = market(None, [trade(1, '99', '1.30000001')])
        fill = MODEL.evaluate(ctx(resting, view, queue=anchored(resting, prof=prof), now=LATER, prof=prof)).fill
        assert fill is not None
        self.assertEqual((fill.fee_exact, fill.fee_units), (Fraction(30000001, 200), 150001))

    def test_marketable_limit_walks_visible_depth_within_its_limit(self):
        p = MODEL.evaluate(ctx(order(BTC, '100.5')))
        self.assertEqual((p.eligibility, p.residual, p.residual_units), (Eligibility.ELIGIBLE, Residual.REST, BTC // 2))
        f = p.fill
        self.assertEqual((f.liquidity, f.base_units, f.quote_exact, f.quote_units), ('taker', BTC // 2, Fraction(5000), 5000))
        self.assertEqual((f.fee_exact, f.fee_units, f.fee_asset, f.fee_quality, f.fee_source),
                         (Fraction(45), 45, 'USD', 'estimate', 'public_schedule'))
        self.assertEqual((f.executed_us, f.executed_ns, f.average_price), (Instant(T0 + 100_000), 0, Fraction(100)))
        self.assertEqual((p.queue_after.price, p.queue_after.ahead_initial), ('100.5', 0))
        self.assertEqual([(u.amount, u.displayed, u.prior) for u in p.uses], [(BTC // 2, BTC // 2, None)])
        full = MODEL.evaluate(ctx(order(BTC, '101')))
        self.assertEqual((full.fill.base_units, full.fill.quote_units, full.residual, full.residual_units),
                         (BTC, 10050, Residual.NONE, 0))
        self.assertEqual((full.fill.average_price, full.queue_after, len(full.fill.parts)), (Fraction(201, 2), None, 2))
        sell = MODEL.evaluate(ctx(order(2 * BTC, '98.5', side='sell')))
        self.assertEqual((sell.fill.base_units, sell.fill.quote_units, sell.residual_units), (BTC, 9900, BTC))
        rest = MODEL.evaluate(ctx(order(BTC, '99.5')))
        self.assertEqual((rest.fill, rest.residual, rest.queue_after.ahead_initial, rest.uses), (None, Residual.REST, 0, ()))

    def test_market_ioc_fok_and_quote_sized_market_buys(self):
        mkt = MODEL.evaluate(ctx(order(2 * BTC, None, kind=MARKET, tif=IOC)))
        self.assertEqual((mkt.fill.base_units, mkt.fill.quote_units, mkt.residual, mkt.residual_units, mkt.reasons),
                         (3 * BTC // 2, 15100, Residual.CANCEL, BTC // 2, ('market_residual',)))
        fok = MODEL.evaluate(ctx(order(2 * BTC, '101', tif=FOK)))
        self.assertEqual((fok.fill, fok.residual, fok.residual_units, fok.reasons, fok.uses),
                         (None, Residual.CANCEL, 2 * BTC, ('fok_unfilled',), ()))
        whole = MODEL.evaluate(ctx(order(3 * BTC // 2, '101', tif=FOK)))
        self.assertEqual((whole.fill.quote_units, whole.residual), (15100, Residual.NONE))
        ioc = MODEL.evaluate(ctx(order(BTC, '100', tif=IOC)))
        self.assertEqual((ioc.fill.base_units, ioc.residual, ioc.reasons), (BTC // 2, Residual.CANCEL, ('ioc_residual',)))
        miss = MODEL.evaluate(ctx(order(BTC, '99', tif=IOC)))
        self.assertEqual((miss.fill, miss.residual, miss.reasons), (None, Residual.CANCEL, ('no_marketable_liquidity',)))
        budget = MODEL.evaluate(ctx(order(None, None, kind=MARKET, tif=IOC, budget=7500)))
        extra = 2500 * BTC // 10100
        exact_quote = 5000 + Fraction(extra * 10100, BTC)
        self.assertEqual((budget.fill.base_units, budget.fill.quote_exact, budget.fill.quote_units, budget.residual),
                         (BTC // 2 + extra, exact_quote, math.ceil(exact_quote), Residual.NONE))
        tiny = MODEL.evaluate(ctx(order(None, None, kind=MARKET, tif=IOC, budget=50)))
        self.assertEqual((tiny.eligibility, tiny.reasons, tiny.residual, tiny.fill),
                         (Eligibility.REJECTED, ('below_minimum_quote',), Residual.CANCEL, None))
        for bad in (dict(kind=MARKET, tif=GTC, price=None), dict(kind=LIMIT, price=None), dict(kind=MARKET, price='100'),
                    dict(units=None), dict(units=1.0), dict(price=100.5)):
            args = dict(units=BTC, price='100.5', kind=LIMIT, tif=IOC) | bad
            with self.subTest(bad=bad), self.assertRaises((TypeError, ValueError)):
                order(args['units'], args['price'], kind=args['kind'], tif=args['tif'])

    def test_two_bots_racing_on_one_snapshot_share_consumed_liquidity(self):
        a, b = order(2 * BTC // 5, '100', client='a', seq=1), order(2 * BTC // 5, '100', client='b', seq=2)
        pa, pb = evaluate_batch(MODEL, [ctx(b), ctx(a)])
        self.assertEqual((pa.order.client_order_id, pa.fill.base_units), ('a', 40_000_000))
        self.assertEqual((pb.order.client_order_id, pb.fill.base_units, pb.residual_units), ('b', 10_000_000, 30_000_000))
        key = depth_key(CB, 'BTC-USD', 'ask', '100')
        self.assertEqual(pb.uses[0].prior, (BTC // 2, 40_000_000))
        self.assertEqual((pb.ledger.available(key, BTC // 2), LiquidityLedger().entries), (0, ()))
        c = order(BTC // 10, '100', client='c', seq=3)
        same = MODEL.evaluate(ctx(c, ledger=pb.ledger))
        self.assertIsNone(same.fill)
        self.assertIn('consumed_liquidity', same.provenance.flags)
        grown = MODEL.evaluate(ctx(c, market(snap(asks=(('100', '0.6'),))), ledger=pb.ledger))
        self.assertEqual(grown.fill.base_units, BTC // 10)
        self.assertEqual(snap().asks[0].size, '0.5')
        with self.assertRaises(ValueError):
            evaluate_batch(MODEL, [ctx(a), ctx(replace(b, sequence=1))])
        with self.assertRaises(ValueError):
            evaluate_batch(MODEL, [ctx(a), ctx(b, env=DIAG)])

    def test_conservative_queue_starts_at_100_percent_and_advances_on_correct_executions(self):
        o = order(BTC, '99')
        q = anchored(o)
        self.assertEqual((q.price, q.ahead_initial, q.ahead_remaining, q.fraction), ('99', BTC, BTC, '1'))
        p1 = step(o, q, [trade(1, '99', '0.6'), trade(2, '99', '0.4')])
        self.assertEqual((p1.fill, p1.queue_after.ahead_remaining, p1.queue_after.cursor), (None, 0, '2'))  # exact threshold
        p2 = step(o, p1.queue_after, [trade(2, '99', '0.4'), trade(3, '99', '0.3', at=T0 + 300_000, ns=7)])
        f = p2.fill
        self.assertEqual((f.liquidity, f.base_units, f.quote_units, f.fee_exact, f.fee_units), ('maker', 3 * BTC // 10, 2970,
                                                                                                Fraction(1485, 100), 15))
        self.assertEqual((f.executed_us, f.executed_ns, p2.residual, p2.residual_units), (Instant(T0 + 300_000), 7,
                                                                                          Residual.REST, 7 * BTC // 10))
        o2 = replace(o, filled_units=3 * BTC // 10)
        p3 = step(o2, p2.queue_after, [trade(3, '99', '0.3'), trade(4, '99', '1', 'BUY'), trade(5, '99.5', '1')])
        self.assertEqual((p3.fill, p3.queue_after.cursor, p3.queue_after.ahead_remaining), (None, '5', 0))
        zero = anchored(order(BTC, '98.5'))
        self.assertEqual(zero.ahead_initial, 0)
        self.assertEqual(step(order(BTC, '98.5'), zero, [trade(1, '98.5', '0.25')]).fill.base_units, BTC // 4)
        self.assertEqual(step(o, q, [trade(1, '99', '1.5')]).fill.base_units, BTC // 2)  # crossing within one event

    def test_shared_priority_never_credits_one_print_twice(self):
        a, b = order(BTC, '99', client='a', seq=1), order(BTC, '99', client='b', seq=2)
        qa, qb = anchored(a), anchored(b)
        prints = [trade(1, '99', '1.5')]
        pa, pb = evaluate_batch(MODEL, [ctx(a, market(None, prints), queue=qa, now=LATER),
                                        ctx(b, market(None, prints), queue=qb, now=LATER)])
        self.assertEqual((pa.fill.base_units, pb.fill, pb.queue_after.ahead_remaining), (BTC // 2, None, 0))
        later = step(b, pb.queue_after, [trade(2, '99', '0.2')])
        self.assertEqual(later.fill.base_units, BTC // 5)

    def test_trade_through_policy_is_explicit(self):
        o = order(BTC, '99')
        q = anchored(o)
        p = step(o, q, [trade(1, '98.9', '0.2', 'X')])
        self.assertEqual((p.fill.base_units, p.fill.quote_units, p.queue_after.ahead_remaining), (BTC // 5, 1980, 0))
        self.assertIn('trade_through', p.provenance.flags)
        clear = ConservativeQueueModel(aggressor=SIDES, trade_through='clear_queue')
        c = step(o, q, [trade(1, '98.9', '0.2')], model=clear)
        self.assertEqual((c.fill, c.queue_after.ahead_remaining), (None, 0))
        self.assertIn('trade_through', c.provenance.flags)
        self.assertEqual(step(o, c.queue_after, [trade(2, '99', '0.1')], model=clear).fill.base_units, BTC // 10)
        with self.assertRaises(ValueError):
            ConservativeQueueModel(aggressor=SIDES, trade_through='assume')

    def test_trade_cursor_alignment_skips_and_flags_the_uncertainty_band(self):
        o = order(BTC, '98.5')
        q = anchored(o)  # anchor boundary: snapshot source time T0-50ms (after submission)
        s = T0 - 50_000
        same = step(o, q, [trade(1, '98.5', '0.1', at=s)])
        self.assertEqual(same.fill, None)
        self.assertIn('uncertainty_band', same.provenance.uncertainty)
        self.assertEqual(same.provenance.confidence, 'reduced')
        self.assertEqual(step(o, q, [trade(1, '98.5', '0.1', at=s + 1)]).fill.base_units, BTC // 10)
        before = step(o, q, [trade(1, '98.5', '0.1', at=s - 1)])
        self.assertEqual((before.fill, before.provenance.uncertainty, before.queue_after.cursor), (None, (), '1'))
        banded = ConservativeQueueModel(aggressor=SIDES, uncertainty_us=1000)
        qb = anchored(o, banded)
        for at, filled, flagged in ((s + 500, None, True), (s - 500, None, True), (s + 1001, BTC // 10, False),
                                    (s - 1001, None, False)):
            p = step(o, qb, [trade(1, '98.5', '0.1', at=at)], model=banded)
            with self.subTest(at=at):
                self.assertEqual(None if p.fill is None else p.fill.base_units, filled)
                self.assertEqual('uncertainty_band' in p.provenance.uncertainty, flagged)
        late = order(BTC, '98.5', submitted=(T0 + 10_000, 0))
        ql = anchored(late, now=(T0 + 20_000, 0))
        self.assertIsNone(step(late, ql, [trade(1, '98.5', '0.1', at=T0)]).fill)  # after snapshot, before submission
        qc = anchored(o, view=market(snap(cursor='10')))
        self.assertIsNone(step(o, qc, [trade(10, '98.5', '0.1')]).fill)
        self.assertEqual(step(o, qc, [trade(11, '98.5', '0.1', at=s)]).fill.base_units, BTC // 10)
        odd = step(o, q, [trade(1, '98.5', '0.1', 'X')])
        self.assertEqual((odd.fill, odd.queue_after.cursor), (None, '1'))
        self.assertIn('unknown_aggressor', odd.provenance.uncertainty)
        self.assertIn('trade_time_unknown', step(o, q, [trade(1, '98.5', '0.1', at=None)]).provenance.uncertainty)
        self.assertEqual(MarketView.__name__, 'MarketView')

    def test_two_gate_freshness_rejects_or_holds_and_records_ages(self):
        def gate(view=None, now=(T0 + 100_000, 0), mono=None, prof='default', o=None):
            return MODEL.evaluate(ctx(o or order(BTC, '101'), view, now=now, mono=mono, prof=prof))
        ok = gate(now=(T0 + 1_000_000, 0))
        self.assertEqual((ok.eligibility, dict(ok.provenance.freshness)['receipt_age_ns'],
                          dict(ok.provenance.freshness)['receipt_basis']), (Eligibility.ELIGIBLE, 1_000_000_000, 'wall'))
        stale = gate(now=(T0 + 1_000_000, 1))
        self.assertEqual((stale.eligibility, stale.reasons, stale.fill, stale.uses), (Eligibility.HELD, ('stale_evidence',), None, ()))
        unknown = market(snap(received=(T0, None)))
        self.assertEqual(gate(unknown, now=(T0 + 999_999, None)).eligibility, Eligibility.ELIGIBLE)
        self.assertEqual(gate(unknown, now=(T0 + 1_000_000, None)).reasons, ('stale_evidence',))  # unknown ns fails closed
        kraken = market(snap(family=KR, instrument='XXBTZUSD'), family=KR, instrument='XXBTZUSD')
        kp = profile(family=KR, instrument='XXBTZUSD')
        self.assertEqual(gate(kraken, now=(T0 + 2_900_000, 0), prof=kp).eligibility, Eligibility.ELIGIBLE)
        self.assertEqual(gate(kraken, now=(T0 + 3_000_001, 0), prof=kp).reasons, ('stale_evidence',))
        ws = market(channel=Channel.WS)
        self.assertEqual(gate(ws, now=(T0 + 2_400_000, 0)).eligibility, Eligibility.ELIGIBLE)
        self.assertEqual(gate(ws, now=(T0 + 2_600_000, 0)).reasons, ('stale_evidence',))
        mono = gate(market(mono=5_000), now=(T0 + 5_000_000, 0), mono=5_000 + 400_000_000)
        self.assertEqual((mono.eligibility, dict(mono.provenance.freshness)['receipt_age_ns'],
                          dict(mono.provenance.freshness)['receipt_basis']), (Eligibility.ELIGIBLE, 400_000_000, 'monotonic'))
        self.assertEqual(gate(market(snap(received=(T0 + 200_000, 0), source=(T0 + 150_000, None)))).reasons,
                         ('future_evidence',))
        warn = gate(market(snap(source=(T0 - 800_000, None))))
        self.assertEqual((warn.eligibility, dict(warn.provenance.freshness)['source_age_us']), (Eligibility.ELIGIBLE, 800_000))
        self.assertIn('source_age_warn', warn.provenance.flags)
        self.assertNotIn('source_age_warn', gate().provenance.flags)
        self.assertEqual(gate(market(snap(source=(T0 - 3_000_001, None)))).reasons, ('source_stale',))
        self.assertEqual(gate(market(snap(source=(T0 - 2_000_001, None)), channel=Channel.WS)).reasons, ('source_stale',))
        self.assertIn('source_age_warn', gate(market(snap(source=(T0 - 600_000, None)), channel=Channel.WS)).provenance.flags)
        self.assertEqual(gate(market(snap(source=(T0 + 2_000_001, None)), channel=Channel.WS)).reasons, ('source_future',))
        shifted = gate(market(offset=-40_000))
        self.assertEqual(dict(shifted.provenance.freshness)['source_age_us'], 10_000)
        self.assertIn('clock_uncalibrated', gate(market(offset=None)).provenance.uncertainty)
        blind = gate(market(snap(source=(None, None))))
        self.assertEqual((blind.eligibility, dict(blind.provenance.freshness)['source_age_us']), (Eligibility.ELIGIBLE, None))
        self.assertIn('source_time_unavailable', blind.provenance.uncertainty)
        self.assertEqual(gate(market(None)).reasons, ('no_depth',))
        self.assertEqual(gate(prof=None).reasons, ('no_venue_profile',))

    def test_trade_id_gaps_tag_fills_or_fail_closed_without_halting_the_book(self):
        o = order(BTC, '99')
        q = anchored(o)
        prints = [trade(3, '99', '1.2')]
        tagged = step(o, q, prints, gaps=(('2', '2'),), refilled=True)
        self.assertEqual(tagged.fill.base_units, BTC // 5)
        self.assertIn('evidence_gap', tagged.provenance.flags)
        held = step(o, q, prints, gaps=(('2', '2'),), refilled=False)
        self.assertEqual((held.eligibility, held.reasons, held.fill, held.queue_after), (Eligibility.HELD,
                                                                                         ('evidence_gap_unrefilled',), None, q))
        taker = MODEL.evaluate(ctx(order(BTC, '101'), market(trades=prints, gaps=(('2', '2'),), refilled=False)))
        self.assertEqual(taker.fill.base_units, BTC)
        self.assertNotIn('evidence_gap', taker.provenance.flags)
        for gaps, refilled in (((('2', '2'),), None), ((), True)):
            with self.assertRaises(ValueError):
                market(None, prints, gaps=gaps, refilled=refilled)

    def test_simulated_fee_schedule_and_coinbase_intro_estimate(self):
        self.assertEqual((COINBASE_US_INTRO.name, COINBASE_US_INTRO.maker_rate, COINBASE_US_INTRO.taker_rate),
                         ('intro', '0.005', '0.009'))
        self.assertEqual(COINBASE_US_INTRO_SOURCE, (
            'https://www.coinbase.com/blog/were-lowering-fees-for-many-active-traders-on-coinbase-advanced', '2026-09-16'))
        paper = profile(tiers=(FeeTier('paper', '0', '0.001', '0.002'),), tier='paper', rate_source=RateSource.SIMULATED,
                        source='user-paper-schedule')
        p = MODEL.evaluate(ctx(order(BTC, '101'), prof=paper))
        self.assertEqual((p.fill.fee_exact, p.fill.fee_units, p.fill.fee_quality, p.fill.fee_source),
                         (Fraction(201, 10), 21, 'estimate', 'simulated'))
        for bad in (dict(rate_quality=RateQuality.EXACT), dict(rate_quality=RateQuality.UNAVAILABLE, tiers=(), tier=None)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                profile(rate_source=RateSource.SIMULATED, **bad)
        for prof, reason in ((profile(tiers=(), tier=None, rate_quality=RateQuality.UNAVAILABLE,
                                      rate_source=RateSource.NONE), 'rates_unavailable'),
                             (profile(tier=None), 'unknown_tier'), (profile(fee_currency=None), 'fee_currency_unknown'),
                             (profile(fee_currency='EUR'), 'fee_currency_unsupported')):
            f = MODEL.evaluate(ctx(order(BTC, '101'), prof=prof)).fill
            with self.subTest(reason=reason):
                self.assertEqual((f.base_units, f.fee_exact, f.fee_units, f.fee_asset, f.fee_reason),
                                 (BTC, None, None, None, reason))

    def test_order_size_and_increment_rules(self):
        small = MODEL.evaluate(ctx(order(BTC // 200, '100')))
        self.assertEqual((small.eligibility, small.reasons, small.residual, small.fill),
                         (Eligibility.REJECTED, ('below_minimum_quote',), Residual.CANCEL, None))
        for flag in ('notional_check_exchange_documented', 'notional_check_advanced_unverified'):
            self.assertIn(flag, small.provenance.flags)
            self.assertIn(flag, MODEL.evaluate(ctx(order(BTC, '101'))).provenance.flags)
        cases = ((order(BTC, '100.001'), profile(), 'price_increment'),
                 (order(BTC, '101'), profile(minimum_base='2'), 'below_minimum_base'),
                 (order(BTC, '101'), profile(base_step=None), 'unknown_base_increment'),
                 (order(BTC, None, kind=MARKET, tif=IOC), profile(base_step=None), 'unknown_base_increment'),
                 (order(BTC, None, kind=MARKET, tif=IOC), profile(minimum_base='2'), 'below_minimum_base'),
                 (order(None, None, kind=MARKET, tif=IOC, budget=7501), profile(quote_step='0.05'), 'quote_increment'))
        for o, prof, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(MODEL.evaluate(ctx(o, prof=prof)).reasons, (reason,))
        offline = MODEL.evaluate(ctx(order(BTC, '101'), prof=profile(status='offline')))
        self.assertEqual((offline.eligibility, offline.reasons), (Eligibility.HELD, ('venue_not_online',)))

    def test_gtd_expiry_and_time05_never_fabricate_zero_ns(self):
        e = T0 + 500_000
        o = order(BTC, '99', tif=GTD, expires=(e, None))
        q = anchored(o)
        p = step(o, q, [trade(1, '99', '1.2', at=e - 1), trade(2, '99', '1', at=e)], now=(e, None))
        self.assertEqual((p.fill.base_units, p.fill.executed_ns, p.residual, p.residual_units),
                         (BTC // 5, None, Residual.EXPIRE, 4 * BTC // 5))
        unknown = MODEL.evaluate(ctx(order(BTC, '99', tif=GTD, expires=(e, 300)), now=(e, None)))
        self.assertEqual((unknown.residual, unknown.reasons, unknown.fill), (Residual.EXPIRE, ('expired',), None))
        known = MODEL.evaluate(ctx(order(BTC, '99', tif=GTD, expires=(e, 300)), now=(e, 200)))
        self.assertEqual(known.residual, Residual.REST)
        taker = MODEL.evaluate(ctx(order(BTC, '101'), now=(T0 + 100_000, None)))
        self.assertEqual((taker.fill.executed_us, taker.fill.executed_ns), (Instant(T0 + 100_000), None))

    def test_provenance_and_model_substitution_contract(self):
        p = MODEL.evaluate(ctx(order(BTC, '100.5'), risk=('risk-7', 'approved')))
        pv = p.provenance
        self.assertEqual((pv.model.model_id, pv.model.version, pv.model.authoritative, pv.model.seed),
                         ('standard.conservative_queue', '2', True, None))
        config = json.loads(pv.model.config)
        self.assertEqual((config['queue_ahead'], config['trade_through'], config['freshness']['rest_receipt_us']),
                         ('1', 'fill', {CB: 1_000_000, KR: 3_000_000}))
        self.assertEqual((pv.environment, pv.strategy, pv.risk, pv.implementation_revision),
                         (PERF, ('trend', 'v1'), ('risk-7', 'approved'), 'dev-abc123'))
        self.assertEqual((pv.requested_units, pv.available_units, pv.average_price, pv.confidence),
                         (BTC, BTC // 2, '100', 'observed'))
        self.assertEqual((dict(pv.freshness)['receipt_age_ns'], dict(pv.freshness)['source_age_us']), (100_000_000, 50_000))
        self.assertEqual(pv.evidence, (('depth', 'depth-1'),))
        text = json.dumps(p.to_wire(), sort_keys=True)
        json.loads(text, parse_float=lambda v: self.fail('float ' + v))
        comparative = ComparativeAnchoredQueue(Fraction(4, 5), aggressor=SIDES)
        reference = PriceCrossingReference()
        for fixture in (order(BTC, '99'), order(BTC, '101'), order(BTC, '100.5', tif=IOC)):
            c = ctx(fixture, env=SHADOW)
            for model in (MODEL, comparative, reference):
                with self.subTest(model=model.model_id, price=fixture.limit_price):
                    proposal = model.evaluate(c)
                    self.assertIsNone(proposal_violation(proposal, c.order, c.queue, c.ledger))
                    self.assertEqual((proposal.provenance.model.model_id, proposal.provenance.environment),
                                     (model.model_id, SHADOW))
        self.assertEqual(comparative.evaluate(ctx(order(BTC, '99'))).queue_after.ahead_initial, 4 * BTC // 5)
        self.assertEqual((comparative.info().authoritative, reference.info().authoritative), (False, False))
        self.assertEqual(reference.evaluate(ctx(order(BTC, '101'))).fill.quote_units, 10100)
        with self.assertRaises(ValueError):
            ComparativeAnchoredQueue(Fraction(1), aggressor=SIDES)

        class Coin(FillModel):
            model_id, version, stochastic = 'test.coin', '0', True

            def evaluate(self, context):
                raise AssertionError

        with self.assertRaisesRegex(ValueError, 'seed_required'):
            Coin()
        self.assertEqual(Coin(seed=7).info().seed, 7)
        c = ctx(order(BTC, '100.5'))
        self.assertEqual(proposal_violation(replace(p, residual_units=p.residual_units + 1), c.order, None, c.ledger),
                         'residual_mismatch')
        self.assertEqual(proposal_violation(replace(p, fill=replace(p.fill, quote_units=5026)), c.order, None, c.ledger),
                         'limit_violated')
        self.assertEqual(proposal_violation(p, c.order, None, p.ledger), 'stale_liquidity')

    def test_exact_math_and_no_network_or_float_code(self):
        root = Path(__file__).resolve().parents[1] / 'backend'
        banned = {'socket', 'http', 'urllib', 'requests', 'aiohttp', 'websockets', 'ssl', 'random', 'httpx'}
        for name in ('fill_model.py', 'fill_store.py'):
            tree = ast.parse((root / name).read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                with self.subTest(module=name, line=getattr(node, 'lineno', None)):
                    self.assertFalse(isinstance(node, ast.Constant) and type(node.value) is float)
                    self.assertFalse(isinstance(node, ast.Name) and node.id == 'float')
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or '']
                        self.assertFalse({n.split('.')[0] for n in names} & banned)
        with self.assertRaises((TypeError, ValueError)):
            SimClock(Instant(T0), 1.5)
        with self.assertRaises((TypeError, ValueError)):
            ConservativeQueueModel(aggressor=SIDES, uncertainty_us=0.5)


MANUAL, BOT = Initiator.MANUAL_USER, Initiator.BOT


class FillStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(T0 - 100_000), 0))
        self.store = self.connect()
        self.wide = set()
        self.store.open(OpenPaperBook.model_validate(dict(
            account_id='parent', book_id='main', command_id='open-main',
            opening_balances=[dict(asset='USD', amount='1000.00', decimal_places=2)])))
        actions = {Action('asset', 'USD', 'allocate'), Action('product', 'BTC-USD', 'limit.buy')}
        self.scope = Scope('coinbase_advanced', 'parent', 'wallet', 'bot', 'key-bot')
        self.profile = PaperProfile(self.scope, actions, actions,
                                    {a: Grant(True, Instant(10), Instant(10**9)) for a in actions})
        self.store.set_cost_policy(CostMethod.FIFO, command_id='global', initiator=MANUAL)
        self.store.fund(FundingRequest('parent', 'main', 'bot', 'USD', 2, 90000), command_id='f0',
                        selected_book=('parent', 'main'), scope=self.scope, profile=self.profile, initiator=MANUAL)

    def connect(self):
        return SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})

    def submit(self, client, units=BTC, price='101', tif=GTC, expires=None):
        intent = OrderIntent('parent', 'main', client, 'bot', BOT, 'BTC', 8, 'USD', 2, OrderSide.BUY, units, LIMIT,
                             price, tif, None if expires is None else Instant(expires), TradingMode.PAPER)
        from backend.admission import DecisionRefs, RiskDecision, RiskOutcome
        zero = profile(tiers=(FeeTier('zero', '0', '0', '0'),), tier='zero', rate_source=RateSource.SIMULATED)
        return self.store.submit_order(intent, scope=self.scope, profile=self.profile,
                                       decision=RiskDecision('rd-' + client, RiskOutcome.APPROVE),
                                       refs=DecisionRefs('sig-' + client, None, 'rd-' + client, 'cfg-1'),
                                       fee_profile=zero,
                                       marks=(Mark.parse('BTC', 'USD', '101', Instant(1000)),),
                                       mark_max_age_us=10**12, **self.widen())

    def widen(self):
        # Not about exposure: lift the 25% default to 100% for this account.
        if 'parent' not in self.wide:
            self.store.set_exposure_ceiling('parent', 'BTC-USD', '100', source='test-setup')
            self.wide.add('parent')
        return {}

    def context(self, client, view=None, store=None, **kw):
        store = store or self.store
        return ctx(store.sim_order('parent', 'main', client), view, queue=store.sim_queue('parent', client),
                   ledger=store.sim_ledger(), **kw)

    def apply(self, proposal, command, store=None):
        return (store or self.store).apply_simulation('parent', 'main', proposal, command_id=command)

    def usd(self):
        state = self.store.allocation('parent', 'main', 'USD')
        bot = next(b for b in state.bots if b.bot_id == 'bot')
        return bot.free_units, bot.reserved_units

    def count(self, table, where=''):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute(f'SELECT count(*) FROM {table} {where}').fetchone()[0]

    def test_inventory_audit_simulated_partial_ioc_requires_matching_close(self):
        self.submit('ioc', price='100', tif=IOC)
        result = self.apply(MODEL.evaluate(self.context('ioc')), 'sim-part')
        self.assertEqual((result.order.state, result.order.filled_units), (OrderState.CANCELLED, BTC // 2))
        self.assertEqual(self.store.inventory_audit('parent', 'main').status, 'healthy')
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('DROP TRIGGER prevent_UPDATE_order_events')
            db.execute("UPDATE order_events SET binding='[]' WHERE kind='cancelled'")
        self.assertEqual(self.store.inventory_audit('parent', 'main').status, 'indeterminate')

    def test_marketable_fill_persists_fee_provenance_and_consumed_liquidity(self):
        self.submit('o1')
        self.assertEqual(self.usd(), (90000 - 10100, 10100))
        p = MODEL.evaluate(self.context('o1'))
        r = self.apply(p, 'sim-1')
        self.assertEqual((r.order.state, r.order.filled_units, r.execution_id, r.eligibility, r.residual),
                         (OrderState.FILLED, BTC, 'sim-1', Eligibility.ELIGIBLE, Residual.NONE))
        self.assertEqual(self.usd(), (90000 - 10050 - 91, 0))
        self.assertEqual(self.apply(p, 'sim-1'), r)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.apply(replace(p, reasons=('other',)), 'sim-1')
        self.assertEqual((self.count('sim_evaluations'), self.count('sim_liquidity')), (1, 2))
        with closing(sqlite3.connect(self.store.path)) as db:
            stored = json.loads(db.execute('SELECT provenance FROM sim_evaluations').fetchone()[0],
                                parse_float=lambda v: self.fail('float ' + v))
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("UPDATE sim_evaluations SET eligibility='held'")
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute('DELETE FROM sim_liquidity')
        self.assertEqual((stored['model']['model_id'], stored['implementation_revision'], stored['strategy']),
                         ('standard.conservative_queue', 'dev-abc123', ['trend', 'v1']))
        ledger = self.connect().sim_ledger()
        self.assertEqual(ledger.available(depth_key(CB, 'BTC-USD', 'ask', '100'), BTC // 2), 0)
        self.assertEqual(ledger.available(depth_key(CB, 'BTC-USD', 'ask', '101'), BTC), BTC // 2)

    def test_racing_proposals_from_the_same_ledger_cannot_consume_twice(self):
        self.submit('a', 2 * BTC // 5, '100')
        self.submit('b', 2 * BTC // 5, '100')
        pa, pb = MODEL.evaluate(self.context('a')), MODEL.evaluate(self.context('b'))
        self.assertEqual((pa.fill.base_units, pb.fill.base_units), (2 * BTC // 5, 2 * BTC // 5))
        self.apply(pa, 's-a')
        with self.assertRaisesRegex(ValueError, 'stale_liquidity'):
            self.apply(pb, 's-b')
        self.assertEqual((self.count('sim_evaluations'), self.store.order('parent', 'main', 'b').state), (1, OrderState.OPEN))
        again = MODEL.evaluate(self.context('b'))
        r = self.apply(again, 's-b')
        self.assertEqual((r.order.state, r.order.filled_units, r.residual), (OrderState.PARTIALLY_FILLED, BTC // 10,
                                                                             Residual.REST))

    def test_resting_queue_persists_across_restart_and_stale_state_is_refused(self):
        self.submit('r1', BTC, '99')
        p0 = MODEL.evaluate(self.context('r1'))
        r0 = self.apply(p0, 's0')
        self.assertEqual((r0.order.state, r0.queue), (OrderState.OPEN, p0.queue_after))
        restarted = self.connect()
        self.assertEqual(restarted.sim_queue('parent', 'r1'), p0.queue_after)
        p1 = MODEL.evaluate(self.context('r1', market(None, [trade(1, '99', '1.3')]), store=restarted, now=LATER))
        with self.assertRaisesRegex(ValueError, 'stale_queue_state'):
            self.apply(p0, 's0-again', store=restarted)
        r1 = self.apply(p1, 's1', store=restarted)
        self.assertEqual((r1.order.state, r1.order.filled_units, r1.order.reserved_units),
                         (OrderState.PARTIALLY_FILLED, 3 * BTC // 10, 6930))
        with self.assertRaisesRegex(ValueError, 'stale_order_state'):
            self.apply(replace(p1, queue_before=p1.queue_after), 's2', store=restarted)

    def test_diagnostic_and_shadow_runs_never_touch_operational_ledgers(self):
        self.submit('d1')
        c = self.context('d1')
        runs = (PriceCrossingReference().evaluate(replace(c, environment=DIAG)),
                ComparativeAnchoredQueue(Fraction(4, 5), aggressor=SIDES).evaluate(replace(c, environment=SHADOW)),
                ComparativeAnchoredQueue(Fraction(3, 5), aggressor=SIDES).evaluate(c),
                MODEL.evaluate(replace(c, environment=DIAG)))
        for i, p in enumerate(runs):
            with self.subTest(i=i), self.assertRaisesRegex(ValueError, 'diagnostic_isolation'):
                self.apply(p, f'x{i}')
        self.assertEqual([self.count(t) for t in ('sim_evaluations', 'sim_liquidity', 'trades')], [0, 0, 0])
        self.assertEqual(self.store.order('parent', 'main', 'd1').state, OrderState.OPEN)

    def test_rejected_expired_held_and_unattributed_outcomes(self):
        # Minimum notional moved to admission (Kryso 2026-12-14): rejected before any hold.
        small = self.submit('small', BTC // 200, '101')
        self.assertEqual((small.state, small.reason, small.reserved_units),
                         (OrderState.REJECTED, 'venue_below_minimum_quote', 0))
        with self.assertRaisesRegex(ValueError, 'order_terminal'):
            self.apply(MODEL.evaluate(self.context('small')), 'sx')
        self.submit('g', BTC, '99', GTD, T0 + 500_000)
        self.apply(MODEL.evaluate(self.context('g')), 'g0')
        e = self.apply(MODEL.evaluate(self.context('g', market(None), now=(T0 + 500_000, 0))), 'g1')
        self.assertEqual((e.order.state, e.residual), (OrderState.EXPIRED, Residual.EXPIRE))
        self.submit('h')
        h = self.apply(MODEL.evaluate(self.context('h', now=(T0 + 2_000_000, 0))), 'h0')
        self.assertEqual((h.order.state, h.eligibility, h.execution_id), (OrderState.OPEN, Eligibility.HELD, None))
        self.assertEqual(self.count('sim_evaluations', "WHERE eligibility='held'"), 1)
        with self.assertRaisesRegex(ValueError, 'strategy_provenance_required'):
            self.apply(MODEL.evaluate(self.context('h', strategy=None)), 'h1')

    def test_book_deletion_exports_and_removes_its_simulation_rows(self):
        self.submit('x')
        self.apply(MODEL.evaluate(self.context('x')), 'sim-x')
        self.store.archive('parent', 'main', command_id='reset', initiator=MANUAL)
        warning = self.store.deletion_warning('parent', 'main')
        target = self.root / 'export.json'
        self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL, confirmation=warning.token,
                                  export_path=target)
        document = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual([row['command'] for row in document['tables']['sim_evaluations']], ['sim-x'])
        self.assertEqual((self.count('sim_evaluations'), self.count('sim_liquidity')), (0, 2))

    def test_schema_v11_upgrade_rebuilds_rate_source_check_and_damaged_v10_stays(self):
        public = profile()
        self.store.record_profile(public, command_id='p1')
        with closing(sqlite3.connect(self.store.path)) as db, db:
            for table in ('exposure_ceilings', 'order_admissions') + tuple(SIM_TABLES):
                db.execute(f'DROP TABLE {table}')
            db.execute('PRAGMA user_version=10')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        self.assertEqual(migrated.profile_at(CB, 'BTC-USD', Instant(10**9), None), public)
        paper = profile(version=2, effective_us=Instant(2000), rate_source=RateSource.SIMULATED, source='paper')
        self.assertEqual(migrated.record_profile(paper, command_id='p2'), paper)
        with self.assertRaisesRegex(ValueError, 'account'):
            migrated.record_profile(profile(version=3, rate_source=RateSource.ACCOUNT, rate_quality=RateQuality.EXACT),
                                    command_id='p3')
        with closing(sqlite3.connect(migrated.path)) as db:
            for sql in ("UPDATE venue_profiles SET rate_source='none'",
                        "INSERT INTO venue_profiles VALUES ('p9','coinbase_advanced','BTC-USD',9,1,NULL,'estimate',"
                        "'simulated','{}',1,0)",
                        "INSERT INTO venue_profiles VALUES ('p3','coinbase_advanced','BTC-USD',3,1,NULL,'exact',"
                        "'account','{}',1,0)"):
                with self.subTest(sql=sql[:30]), self.assertRaises(sqlite3.DatabaseError):
                    db.execute(sql)
        with closing(sqlite3.connect(self.store.path)) as db:
            for table in ('exposure_ceilings', 'order_admissions') + tuple(SIM_TABLES):
                db.execute(f'DROP TABLE {table}')
            db.execute('DROP TRIGGER prevent_UPDATE_market_depth')
            db.execute('PRAGMA user_version=10')
            db.commit()
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (10,))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='sim_evaluations'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='venue_profiles'").fetchone())


if __name__ == '__main__':
    unittest.main()