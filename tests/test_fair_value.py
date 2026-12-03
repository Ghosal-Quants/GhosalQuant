import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from ghosalquant.brokerage.fills import QueueAwareFill
from ghosalquant.brokerage.simulation import SimulatedBroker
from ghosalquant.core.types import BookLevel, Liquidity, OrderBook, PublicTrade, Signal, SignalType
from ghosalquant.data_layer.list_datasource import ListDataSource
from ghosalquant.execution.execution_system import ExecutionSystem
from ghosalquant.execution.strategy_base import OrderBookStrategy
from ghosalquant.portfolio.basic_portfolio import BasicPortfolio
from ghosalquant.portfolio.fair_value import FairValueConfig, FairValueMarks
from ghosalquant.risk.risk_manager import RiskManager

T0 = datetime(2026, 6, 1, tzinfo=timezone.utc)


def _trade(
    hours: float, price: float, quantity: float = 1.0, trade_id: str | None = None, symbol: str = "X"
) -> PublicTrade:
    return PublicTrade(T0 + timedelta(hours=hours), symbol, price, quantity, trade_id=trade_id)


def _book(hours: float, bids=(), asks=(), symbol: str = "X") -> OrderBook:
    return OrderBook(
        T0 + timedelta(hours=hours), symbol,
        tuple(BookLevel(*level) for level in bids), tuple(BookLevel(*level) for level in asks),
    )


def _marks(*events, **config) -> FairValueMarks:
    marks = FairValueMarks(FairValueConfig(depth=10.0, **config))
    for event in events:
        marks.observe(event)
    return marks


def _price(marks: FairValueMarks, hours: float) -> float | None:
    value = marks.estimate("X", T0 + timedelta(hours=hours))
    return None if value is None else value.price


STEADY = [_trade(hour, 100.0) for hour in range(0, 48, 6)]


# ----- Trades ----- #

def test_one_odd_print_does_not_move_the_price():
    assert _price(_marks(*STEADY, _trade(47, 20.0)), 48) == 100.0


def test_a_repricing_is_followed_within_a_day():
    marks = _marks(*STEADY)
    for hour in range(48, 72, 4):
        marks.observe(_trade(hour, 60.0))

    assert _price(marks, 72) == 60.0


def test_the_fills_of_one_order_count_as_one_trade():
    swept = [replace(_trade(47, 20.0), time_stamp=T0 + timedelta(hours=47, seconds=second)) for second in range(30)]

    marks = _marks(*[_trade(hour, 100.0, 5.0) for hour in range(44, 47)], *swept)

    assert marks.estimate("X", T0 + timedelta(hours=48)).readings == (20.0, 100.0, 100.0)


def test_a_price_that_keeps_trading_is_more_than_one_trade():
    steady = [_trade(minute / 120, 100.0) for minute in range(24 * 120)]

    marks = _marks(*steady, _trade(24.1, 150.0), history=timedelta(hours=6))

    assert _price(marks, 24.2) == 100.0


@pytest.mark.parametrize("seconds", [(0, 50, 105), (0, 50, 20, 105)])
def test_prints_merge_only_within_a_minute_of_the_first(seconds):
    marks = _marks(*[_trade(second / 3600, 100.0) for second in seconds])

    assert len(marks.to_dict()["X"]["trades"]) == 2


def test_a_time_without_a_timezone_is_in_utc():
    start = datetime(1970, 1, 1)
    marks = _marks(PublicTrade(start, "X", 100.0, 1.0))

    assert marks.estimate("X", start).price == 100.0


def test_a_bigger_trade_weighs_more_but_less_than_its_size():
    marks = _marks(_trade(0, 90.0), _trade(0.1, 90.0), _trade(0.2, 90.0), _trade(0.3, 110.0, 4.0), min_trades=1)
    assert _price(marks, 1) == 90.0

    assert _price(_marks(_trade(0.1, 90.0), _trade(0.3, 110.0, 4.0), min_trades=1), 1) == 110.0


def test_a_print_reported_twice_counts_once():
    marks = _marks(_trade(0, 100.0, trade_id="a"), _trade(1, 20.0, 9.0, trade_id="b"))
    marks.observe(_trade(1, 20.0, 9.0, trade_id="b"))

    assert marks.estimate("X", T0 + timedelta(hours=2)).readings[0] == 20.0
    assert len(marks.to_dict()["X"]["trades"]) == 2


def test_a_print_reported_late_takes_its_place_in_time():
    marks = _marks(_trade(0, 100.0), _trade(2, 102.0), _trade(1, 50.0))

    assert marks.estimate("X", T0 + timedelta(hours=3)).readings[0] == 102.0


def test_a_market_silent_for_weeks_keeps_its_last_trades():
    marks = _marks(_trade(0, 100.0), _trade(1, 101.0), _trade(2, 99.0))

    assert marks.estimate("X", T0 + timedelta(days=25)).readings == (99.0, 100.0, 100.0)


def test_size_outweighs_time_once_no_trade_is_recent():
    marks = _marks(_trade(0, 90.0, 900.0), _trade(100, 95.0), half_lives=(timedelta(hours=1),), min_trades=2)

    assert marks.estimate("X", T0 + timedelta(hours=101)).readings == (95.0, 95.0)
    assert marks.estimate("X", T0 + timedelta(hours=200)).readings == (95.0, 90.0)


def test_an_estimate_does_not_depend_on_what_was_asked_before():
    config = dict(half_lives=(timedelta(hours=1), timedelta(hours=24)), min_trades=2)
    events = [_trade(0, 80.0, 1e8), _trade(103.9, 100.0, 4.0), _trade(104, 90.0), _trade(104.01, 90.0, 900.0)]
    asked, seen = _marks(**config), []
    for hour in range(99, 300):
        while events and events[0].time_stamp <= T0 + timedelta(hours=hour):
            seen.append(events.pop(0))
            asked.observe(seen[-1])
            asked.estimate("X", seen[-1].time_stamp)
        at = T0 + timedelta(hours=hour)
        assert asked.estimate("X", at) == _marks(*seen, **config).estimate("X", at)


def test_trades_past_the_history_say_nothing():
    assert _price(_marks(*STEADY), 24 * 40) is None


# ----- The book's band ----- #

def test_no_mark_is_above_where_size_is_offered():
    assert _price(_marks(*STEADY, _book(47.9, [(20.0, 10.0)], [(40.0, 10.0)])), 48) == 40.0


def test_no_mark_is_below_where_size_is_bid():
    assert _price(_marks(*STEADY, _book(47.9, [(130.0, 10.0)], [(150.0, 10.0)])), 48) == 130.0


def test_levels_too_thin_to_trade_on_do_not_count():
    book = _book(47.9, [(20.0, 10.0)], [(40.0, 1.0), (150.0, 9.0)])

    assert _price(_marks(*STEADY, book), 48) == 100.0


def test_a_book_that_flickers_is_read_at_its_median():
    books = [
        _book(47.1 + minute / 60, [(20.0, 10.0)], [(40.0 if minute == 5 else 150.0, 10.0)]) for minute in range(20)
    ]

    assert _price(_marks(*STEADY, *books), 48) == 100.0


def test_a_band_older_than_its_window_is_forgotten():
    assert _price(_marks(*STEADY, _book(40, [(20.0, 10.0)], [(40.0, 10.0)])), 48) == 100.0


def test_a_crossed_book_is_ignored():
    assert _price(_marks(*STEADY, _book(47.9, [(45.0, 10.0)], [(40.0, 10.0)])), 48) == 100.0


def test_without_trades_the_band_midpoint_is_unsupported():
    value = _marks(_book(0, [(20.0, 10.0)], [(40.0, 10.0)])).estimate("X", T0)

    assert (value.price, value.supported, value.low, value.high, value.readings) == (30.0, False, 20.0, 40.0, ())


def test_without_trades_or_both_sides_there_is_no_value():
    assert _marks(_book(0, [(20.0, 10.0)])).estimate("X", T0) is None
    assert _marks().estimate("X", T0) is None


def test_dispersion_is_how_far_the_readings_are_apart():
    marks = _marks(*STEADY, _trade(47, 80.0))

    assert marks.estimate("X", T0 + timedelta(hours=48)).dispersion == pytest.approx(0.2)


# ----- Restarts and marking ----- #

def test_the_evidence_survives_a_restart():
    marks = _marks(*STEADY, _trade(47, 70.0, 3.0, trade_id="a"), _book(47.9, [(20.0, 10.0)], [(90.0, 10.0)]))
    config = FairValueConfig(depth=10.0)

    restored = FairValueMarks.from_dict(marks.to_dict(), config)
    restored.observe(_trade(47, 70.0, 3.0, trade_id="a"))

    at = T0 + timedelta(hours=48)
    assert restored.estimate("X", at) == marks.estimate("X", at)


def test_the_execution_system_values_positions_at_the_estimate():
    class BuyOnce(OrderBookStrategy):
        sent = False

        def on_start(self) -> None: ...

        def on_end(self) -> None: ...

        def on_order_book(self, book, context=None):
            if self.sent:
                return None
            self.sent = True
            return Signal(
                book.time_stamp, "X", SignalType.BUY, 104.0, quantity=2.0, limit_price=104.0, liquidity=Liquidity.TAKER,
            )

    quotes = ([(96.0, 10.0)], [(104.0, 10.0)])
    portfolio = BasicPortfolio(1_000.0)
    asyncio.run(ExecutionSystem(
        ListDataSource([*STEADY, _book(48, *quotes), _trade(48.1, 300.0), _book(48.2, *quotes)]), BuyOnce(),
        risk_manager=RiskManager(rules=[]), portfolio=portfolio, broker=SimulatedBroker(QueueAwareFill()),
        mark_policy=FairValueMarks(FairValueConfig(depth=10.0)),
    ).run())

    assert portfolio.last_prices["X"] == 100.0
    assert portfolio.final_balance == pytest.approx(1_000.0 - 2.0 * 4.0)


def test_a_print_the_strategy_trades_on_is_evidence_once():
    class BuyOnPrint(OrderBookStrategy):
        def on_start(self) -> None: ...

        def on_end(self) -> None: ...

        def on_order_book(self, book, context=None): ...

        def on_public_trade(self, trade, context=None):
            return Signal(
                trade.time_stamp, "X", SignalType.BUY, 104.0,
                quantity=1.0, limit_price=104.0, liquidity=Liquidity.TAKER,
            )

    marks = FairValueMarks(FairValueConfig(depth=10.0))
    portfolio = BasicPortfolio(1_000.0)
    book = _book(0, [(96.0, 10.0)], [(104.0, 10.0)])
    asyncio.run(ExecutionSystem(
        ListDataSource([book, replace(_trade(0, 100.0, 3.0), time_stamp=T0)]), BuyOnPrint(),
        risk_manager=RiskManager(rules=[]), portfolio=portfolio, broker=SimulatedBroker(QueueAwareFill()),
        mark_policy=marks,
    ).run())

    assert portfolio.open_qty_by_symbol == {"X": 1.0}
    assert portfolio.last_prices["X"] == 100.0
    assert [trade[2] for trade in marks.to_dict()["X"]["trades"]] == [3.0]


def test_the_config_rejects_what_makes_no_sense():
    for bad in ({"depth": 0.0}, {"min_trades": 0}, {"half_lives": ()}):
        with pytest.raises(ValueError):
            FairValueConfig(**({"depth": 10.0} | bad))
