from datetime import datetime, timedelta, timezone

import pytest

from ghosalquant.core.contracts import Contract, ContractRegistry
from ghosalquant.core.types import Fill, SignalType
from ghosalquant.metrics import Markout, markouts

T0 = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)
NOW, MINUTE, HOUR = timedelta(0), timedelta(minutes=1), timedelta(hours=1)


def _fill(seconds: float, side: SignalType, quantity: float, price: float, symbol: str = "X") -> Fill:
    return Fill(T0 + timedelta(seconds=seconds), symbol, side, quantity, price)


def _marks(*points):
    return {"X": [(T0 + timedelta(seconds=seconds), price) for seconds, price in points]}


def test_a_fill_is_worth_what_the_mark_did_in_our_favour():
    marks = _marks((0, 100.0), (60, 101.0), (3600, 99.0))

    bought = markouts([_fill(0, SignalType.BUY, 1.0, 100.0)], marks, [NOW, MINUTE, HOUR])
    sold = markouts([_fill(0, SignalType.SELL, 1.0, 100.0)], marks, [NOW, MINUTE, HOUR])

    assert [value.bps for value in bought] == pytest.approx([0.0, 100.0, -100.0])
    assert [value.bps for value in sold] == pytest.approx([0.0, -100.0, 100.0])


def test_the_edge_at_the_fill_is_the_markout_at_once():
    marks = _marks((-5, 100.0), (60, 100.0))

    assert markouts([_fill(0, SignalType.BUY, 1.0, 99.5)], marks, [NOW])[0].bps == pytest.approx(0.5 / 99.5 * 10_000)


def test_fills_weigh_by_notional():
    marks = _marks((0, 100.0), (60, 101.0), (90, 101.0))
    fills = [_fill(0, SignalType.BUY, 1.0, 100.0), _fill(1, SignalType.SELL, 3.0, 100.0)]

    assert markouts(fills, marks, [MINUTE]) == (Markout(MINUTE, 2, pytest.approx(400.0), pytest.approx(-50.0)),)


def test_a_fill_weighs_by_its_contracts_multiplier():
    marks = {symbol: [(T0, 100.0), (T0 + MINUTE, price)] for symbol, price in (("X", 101.0), ("FUT", 99.0))}
    fills = [_fill(0, SignalType.BUY, 1.0, 100.0), _fill(0, SignalType.BUY, 1.0, 100.0, symbol="FUT")]
    contracts = ContractRegistry([Contract("FUT", "IDX", multiplier=9.0)])

    markout, = markouts(fills, marks, [MINUTE], contracts=contracts)

    assert (markout.notional, markout.bps) == (pytest.approx(1_000.0), pytest.approx(-80.0))


def test_a_fill_the_marks_do_not_reach_is_left_out():
    marks = _marks((0, 100.0), (90, 101.0))
    fills = [
        _fill(0, SignalType.BUY, 1.0, 100.0),
        _fill(60, SignalType.BUY, 1.0, 100.0),
        _fill(-60, SignalType.BUY, 1.0, 1.0),
    ]

    at_once, later = markouts(fills, marks, [NOW, MINUTE])

    assert at_once.fills == 2
    assert (later.fills, later.notional) == (2, 101.0)


def test_nothing_to_measure_has_no_value():
    assert markouts([], {}, [MINUTE]) == (Markout(MINUTE, 0, 0.0, None),)
    assert markouts([_fill(0, SignalType.BUY, 1.0, 100.0, symbol="Y")], _marks((0, 1.0)), [NOW])[0].bps is None
