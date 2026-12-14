import asyncio
from datetime import datetime, timedelta

import pytest

from ghosalquant.brokerage.order_book_sim import OrderBookSimBroker
from ghosalquant.core.types import (
    Bar,
    BookLevel,
    DataPoint,
    Fill,
    Liquidity,
    Order,
    OrderBook,
    PublicTrade,
    Signal,
    SignalType,
)
from ghosalquant.data_layer.list_datasource import ListDataSource
from ghosalquant.data_layer.merge import merge_datasources
from ghosalquant.execution.context import StrategyContext
from ghosalquant.execution.execution_system import ExecutionSystem
from ghosalquant.execution.strategy_base import OrderBookStrategy
from ghosalquant.portfolio.basic_portfolio import BasicPortfolio
from ghosalquant.portfolio.marks import MarkPolicy
from ghosalquant.risk.risk_manager import RiskManager
from ghosalquant.risk.types import OrderDraft, RiskContext

T0 = datetime(2025, 11, 15, 9, 30, 0)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _book(seconds: float, bids=((100.0, 50.0),), asks=((100.02, 50.0),), symbol: str = "TEST") -> OrderBook:
    return OrderBook(
        time_stamp=_at(seconds),
        symbol=symbol,
        bids=tuple(BookLevel(p, q) for p, q in bids),
        asks=tuple(BookLevel(p, q) for p, q in asks),
    )


def _bar(seconds: float, close: float, symbol: str = "TEST") -> Bar:
    return Bar(time_stamp=_at(seconds), symbol=symbol, open=close, high=close, low=close, close=close, volume=1000.0)


def _data(seconds: float, symbol: str = "ACME", **values) -> DataPoint:
    return DataPoint(time_stamp=_at(seconds), symbol=symbol, dataset="signals", values=values or {"score": 1.0})


def _sim_broker(**overrides) -> OrderBookSimBroker:
    settings = dict(maker_rebate_bps=0.0, taker_fee_bps=0.0, seed=3)
    settings.update(overrides)
    return OrderBookSimBroker(**settings)


def _run(execution: ExecutionSystem) -> None:
    asyncio.run(execution.run())


class PassThroughRule:
    """Risk rule that keeps the draft and records every context it sees."""

    def __init__(self) -> None:
        self.contexts: list[RiskContext] = []

    def apply(self, _draft: OrderDraft, context: RiskContext) -> bool:
        self.contexts.append(context)
        return True


class DataStrategy(OrderBookStrategy):
    """
    Records what the loop hands it. With ``buy_on_data`` it buys that many at the last best ask as a
    taker when a data point arrives; with ``rest_bid`` it rests one bid on the first book.
    """

    def __init__(self, *, buy_on_data: float | None = None, rest_bid: bool = False) -> None:
        super().__init__()
        self.buy_on_data = buy_on_data
        self.rest_bid = rest_bid
        self.points: list[DataPoint] = []
        self.data_contexts: list[StrategyContext] = []
        self.books: dict[str, OrderBook] = {}
        self.fills: list[Fill] = []
        self.accepted: list[tuple[Order, str | None]] = []
        self.expired: list[tuple[str, datetime]] = []

    def on_start(self) -> None: ...

    def on_end(self) -> None: ...

    def on_order_book(self, book: OrderBook, context: StrategyContext):
        first = book.symbol not in self.books
        self.books[book.symbol] = book
        if self.rest_bid and first and book.best_bid is not None:
            return Signal(
                time_stamp=book.time_stamp, symbol=book.symbol, signal_type=SignalType.BUY,
                ref_price=book.best_bid.price, quantity=1.0, limit_price=book.best_bid.price,
            )
        return None

    def on_data(self, data: DataPoint, context: StrategyContext):
        self.points.append(data)
        self.data_contexts.append(context)
        book = self.books.get(data.symbol)
        if self.buy_on_data is None or book is None or book.best_ask is None:
            return None
        return Signal(
            time_stamp=data.time_stamp, symbol=data.symbol, signal_type=SignalType.BUY,
            ref_price=book.best_ask.price, quantity=self.buy_on_data,
            limit_price=book.best_ask.price, liquidity=Liquidity.TAKER,
        )

    def on_fill(self, fill: Fill) -> None:
        self.fills.append(fill)

    def on_order_accepted(self, order: Order, broker_order_id: str | None) -> None:
        self.accepted.append((order, broker_order_id))

    def on_order_expired(self, order: Order, broker_order_id: str, expired_at: datetime, context: StrategyContext):
        self.expired.append((broker_order_id, expired_at))
        return None


class FlipStrategy(OrderBookStrategy):
    """Buys at the ask when flat and sells at the bid when long, as a taker on every book."""

    def on_start(self) -> None: ...

    def on_end(self) -> None: ...

    def on_order_book(self, book: OrderBook, context: StrategyContext):
        buying = context.position_quantity == 0.0
        level = book.best_ask if buying else book.best_bid
        return Signal(
            time_stamp=book.time_stamp, symbol=book.symbol,
            signal_type=SignalType.BUY if buying else SignalType.SELL,
            ref_price=level.price, quantity=1.0, limit_price=level.price, liquidity=Liquidity.TAKER,
        )


class RecordingBroker(OrderBookSimBroker):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.events: list = []

    def on_market_event(self, event):
        self.events.append(event)
        return super().on_market_event(event)


class RecordingMarker:
    def __init__(self) -> None:
        self.observed: list = []

    def observe(self, event) -> None:
        self.observed.append(event)

    def price(self, event, at, **kwargs):
        return MarkPolicy.MID.price(event, at, **kwargs)


class MarkOnlyPortfolio(BasicPortfolio):
    """A portfolio that prices positions from marks alone, never from its own fills."""

    async def process_fill(self, fill: Fill) -> None:
        await super().process_fill(fill)
        self._last_prices.pop(fill.symbol, None)


def _system(events, strategy, *, broker=None, portfolio=None, rule=None, **options) -> ExecutionSystem:
    return ExecutionSystem(
        data_src=ListDataSource(events),
        strategy=strategy,
        risk_manager=RiskManager(rules=[rule or PassThroughRule()]),
        portfolio=portfolio if portfolio is not None else BasicPortfolio(init_capital=100_000.0),
        broker=broker if broker is not None else _sim_broker(),
        **options,
    )


def test_on_data_receives_each_point_with_the_context_for_its_symbol():
    strategy = DataStrategy()
    _run(_system([_book(0), _data(1, "TEST"), _data(2, "ACME")], strategy))

    assert [(point.symbol, point.time_stamp) for point in strategy.points] == [("TEST", _at(1)), ("ACME", _at(2))]
    assert [context.symbol for context in strategy.data_contexts] == ["TEST", "ACME"]


def test_a_data_point_never_reaches_the_broker_marks_mark_policy_or_price_history():
    strategy = DataStrategy()
    broker = RecordingBroker(maker_rebate_bps=0.0, taker_fee_bps=0.0, seed=3)
    marker = RecordingMarker()
    portfolio = BasicPortfolio(init_capital=100_000.0)
    _run(_system(
        [_book(0), _data(1, "TEST"), _bar(2, 100.01), _data(3, "ACME")],
        strategy, broker=broker, portfolio=portfolio, mark_policy=marker,
    ))

    assert len(strategy.points) == 2
    assert not any(isinstance(event, DataPoint) for event in broker.events)
    assert not any(isinstance(event, DataPoint) for event in marker.observed)
    assert "ACME" not in portfolio.last_prices
    assert strategy.data_contexts[0].risk.price_history is None
    assert dict(strategy.data_contexts[1].risk.price_history) == {"TEST": [100.01]}


def test_signals_from_on_data_are_risk_checked_submitted_and_filled():
    strategy = DataStrategy(buy_on_data=5.0)
    rule = PassThroughRule()
    portfolio = BasicPortfolio(init_capital=100_000.0)
    _run(_system([_book(0), _book(5), _data(5, "TEST")], strategy, portfolio=portfolio, rule=rule))

    assert len(rule.contexts) == 1
    assert [(fill.time_stamp, fill.quantity, fill.price) for fill in strategy.fills] == [(_at(5), 5.0, 100.02)]
    assert len(strategy.accepted) == 1
    assert portfolio.open_qty_by_symbol["TEST"] == 5.0
    last = list(portfolio.equity_curve)[-1]
    assert last.time_stamp == _at(5)
    assert last.num_open_trades == 1


def test_a_data_point_at_an_orders_expiry_expires_it_and_calls_on_order_expired():
    strategy = DataStrategy(rest_bid=True)
    _run(_system([_book(0), _data(15, "TEST")], strategy, broker=_sim_broker(max_order_age_seconds=10.0)))

    assert [expired_at for _, expired_at in strategy.expired] == [_at(10)]
    assert strategy.expired[0][0] == strategy.accepted[0][1]
    assert strategy.data_contexts[-1].open_orders == ()


def test_data_points_a_strategy_ignores_change_no_fill_order_or_equity_point():
    books = [
        _book(0),
        _book(1, bids=((100.1, 50.0),), asks=((100.2, 50.0),)),
        _book(2, bids=((99.9, 50.0),), asks=((100.0, 50.0),)),
        _book(3, bids=((100.3, 50.0),), asks=((100.4, 50.0),)),
    ]
    with_data = books[:1] + [_data(0.5, "TEST")] + books[1:3] + [_data(2.5, "ACME"), _data(2.7, "TEST")] + books[3:]

    def run(events):
        portfolio = BasicPortfolio(init_capital=100_000.0)
        _run(_system(events, FlipStrategy(), portfolio=portfolio))
        return list(portfolio.closed_trades), list(portfolio.equity_curve), portfolio.cash_balance

    assert run(with_data) == run(books)


@pytest.mark.parametrize("late", [_book(6), _bar(6, 100.01)], ids=["book", "bar"])
def test_the_equity_curve_never_steps_back_in_time(late):
    strategy = DataStrategy(buy_on_data=5.0)
    portfolio = BasicPortfolio(init_capital=100_000.0)
    _run(_system([_book(0), _book(7), _data(7, "TEST"), late], strategy, portfolio=portfolio))

    times = [point.time_stamp for point in portfolio.equity_curve]
    assert len(strategy.fills) == 1
    assert times == sorted(times)
    assert times[-1] == _at(7)


def test_a_late_data_point_that_trades_never_turns_the_clock_back():
    strategy = DataStrategy(buy_on_data=5.0)
    portfolio = BasicPortfolio(init_capital=100_000.0)
    _run(_system([_book(0), _book(7), _data(6, "TEST")], strategy, portfolio=portfolio))

    times = [point.time_stamp for point in portfolio.equity_curve]
    assert [fill.time_stamp for fill in strategy.fills] == [_at(7)]
    assert times == sorted(times)


class BuyOnSecondBook(OrderBookStrategy):
    def on_start(self) -> None: ...

    def on_end(self) -> None: ...

    def on_order_book(self, book: OrderBook, context: StrategyContext):
        if book.time_stamp != _at(1):
            return None
        return Signal(
            time_stamp=book.time_stamp, symbol=book.symbol, signal_type=SignalType.BUY,
            ref_price=book.best_ask.price, quantity=10.0, limit_price=book.best_ask.price,
            liquidity=Liquidity.TAKER,
        )


def test_an_order_from_data_is_marked_as_one_from_a_book_is():
    wide = dict(bids=((100.0, 50.0),), asks=((101.0, 50.0),))
    from_data = BasicPortfolio(init_capital=100_000.0)
    from_book = BasicPortfolio(init_capital=100_000.0)
    _run(_system([_book(0, **wide), _book(1, **wide), _data(1, "TEST")], DataStrategy(buy_on_data=10.0),
                 portfolio=from_data))
    _run(_system([_book(0, **wide), _book(1, **wide)], BuyOnSecondBook(), portfolio=from_book))

    assert from_data.last_prices == from_book.last_prices == {"TEST": 100.5}
    assert from_data.equity_curve[-1].equity == from_book.equity_curve[-1].equity


def test_a_run_without_data_keeps_an_out_of_order_equity_curve_as_it_was():
    bars = [_bar(day, 100.0 + day, symbol) for symbol in ("AAA", "BBB") for day in (2, 3, 4)]
    portfolio = BasicPortfolio(init_capital=100_000.0)
    _run(_system(bars, DataStrategy(), portfolio=portfolio))

    assert [point.time_stamp for point in portfolio.equity_curve] == [bar.time_stamp for bar in bars]


def test_a_fill_from_data_on_a_symbol_with_no_mark_takes_no_snapshot():
    strategy = DataStrategy(buy_on_data=5.0)
    portfolio = MarkOnlyPortfolio(init_capital=100_000.0)
    _run(_system([_book(5, bids=()), _data(5, "TEST")], strategy, portfolio=portfolio))

    # The portfolio's own point for the fill, taken while it still knew the fill's price.
    assert [point.time_stamp for point in portfolio.equity_curve] == [_at(5)]
    assert portfolio.open_qty_by_symbol["TEST"] == 5.0
    assert "TEST" not in portfolio.last_prices


def _trade(seconds: float, price: float = 100.01, symbol: str = "TEST") -> PublicTrade:
    return PublicTrade(time_stamp=_at(seconds), symbol=symbol, price=price, quantity=1.0)


def _collect(source) -> list:
    async def collect():
        return [event async for event in source]

    return asyncio.run(collect())


class SeenAtBook(OrderBookStrategy):
    """Records, for each book, the data points it had been given by then."""

    def __init__(self) -> None:
        super().__init__()
        self.points: list[DataPoint] = []
        self.seen_at_book: dict[datetime, list[DataPoint]] = {}

    def on_start(self) -> None: ...

    def on_end(self) -> None: ...

    def on_order_book(self, book: OrderBook, context: StrategyContext):
        self.seen_at_book[book.time_stamp] = list(self.points)
        return None

    def on_data(self, data: DataPoint, context: StrategyContext):
        self.points.append(data)
        return None


def test_merge_puts_a_data_point_after_every_market_event_at_the_same_time():
    merged = _collect(merge_datasources(
        ListDataSource([_data(5)]), ListDataSource([_trade(5), _book(5), _bar(5, 100.01)]),
    ))

    assert [type(event) for event in merged] == [PublicTrade, OrderBook, Bar, DataPoint]


def test_a_strategy_handling_a_book_has_not_seen_data_stamped_at_its_time():
    strategy = SeenAtBook()
    _run(ExecutionSystem(
        data_src=merge_datasources(ListDataSource([_data(5, "TEST")]), ListDataSource([_book(5)])),
        strategy=strategy,
    ))

    assert strategy.seen_at_book == {_at(5): []}
    assert len(strategy.points) == 1
