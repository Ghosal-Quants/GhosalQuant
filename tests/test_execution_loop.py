import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from ghosalquant.brokerage.fills import BarParticipationFill, QueueAwareFill
from ghosalquant.brokerage.ibkr import IBKRBroker
from ghosalquant.brokerage.order_book_sim import OrderBookSimBroker
from ghosalquant.brokerage.simulation import SimulatedBroker
from ghosalquant.core.contracts import Contract, ContractRegistry
from ghosalquant.core.types import Bar, BookLevel, Liquidity, OrderBook, PublicTrade, Signal, SignalType
from ghosalquant.data_layer.list_datasource import ListDataSource
from ghosalquant.execution.execution_system import ExecutionSystem
from ghosalquant.execution.strategy_base import OrderBookStrategy
from ghosalquant.portfolio.basic_portfolio import BasicPortfolio
from ghosalquant.risk.risk_manager import RiskManager
from ghosalquant.risk.rules.rule_max_symbol_exposure import MaxSymbolExposure
from ibkr_venue import Quote, ScriptedStrategy, Venue, book as venue_book, run as run_at

T0 = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)
BUY, SELL = SignalType.BUY, SignalType.SELL


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _book(seconds: float, *, bid: float = 9.0, ask: float = 10.0, size: float = 500.0) -> OrderBook:
    return OrderBook(_at(seconds), "X", (BookLevel(bid, size),), (BookLevel(ask, size),))


def _signal(
    side: SignalType, price: float, quantity: float, *, liquidity: Liquidity = Liquidity.TAKER, at: float = 0
) -> Signal:
    return Signal(_at(at), "X", side, price, quantity=quantity, limit_price=price, liquidity=liquidity)


class Scripted(OrderBookStrategy):
    """Returns the planned signals on the nth event and records every hook."""

    def __init__(self, plan=None) -> None:
        super().__init__()
        self.plan = plan or {}
        self.events = 0
        self.calls: list[str] = []
        self.ended = 0

    def on_start(self) -> None: ...

    def on_end(self) -> None:
        self.ended += 1

    def _next(self):
        planned = self.plan.get(self.events)
        self.events += 1
        return planned

    def on_market_data(self, bar):
        return self._next()

    def on_order_book(self, book, context=None):
        self.calls.append("book")
        return self._next()

    def on_public_trade(self, trade, context=None):
        self.calls.append("print")

    def on_order_accepted(self, order, broker_order_id) -> None:
        self.calls.append("accepted")

    def on_fill(self, fill) -> None:
        self.calls.append("fill")


def _run(
    events, plan=None, *, rules=(), fill_model=None, contracts=None, cash: float = 10_000.0, strategy=None, **options
):
    strategy = strategy if strategy is not None else Scripted(plan)
    portfolio = BasicPortfolio(cash, contracts=contracts)
    broker = SimulatedBroker(fill_model if fill_model is not None else QueueAwareFill())
    asyncio.run(ExecutionSystem(
        ListDataSource(events), strategy, risk_manager=RiskManager(rules=list(rules)),
        portfolio=portfolio, broker=broker, contracts=contracts, **options,
    ).run())
    return strategy, portfolio, broker


# ----- Fills at submission ----- #

def test_a_taker_is_booked_before_the_strategys_next_order():
    strategy, portfolio, _ = _run([_book(0), _book(1)], {0: [_signal(BUY, 10.0, 2.0), _signal(BUY, 10.0, 3.0)]})

    assert strategy.calls == ["book", "accepted", "fill", "accepted", "fill", "book"]
    assert portfolio.open_qty_by_symbol == {"X": 5.0}


def test_a_taker_sent_on_the_last_event_is_booked():
    _, portfolio, _ = _run([_book(0)], {0: [_signal(BUY, 10.0, 2.0)]})

    assert portfolio.open_qty_by_symbol == {"X": 2.0}
    assert portfolio.cash_balance == pytest.approx(9_980.0)
    assert portfolio.final_balance == pytest.approx(9_999.0)


def test_a_bar_fill_is_marked_at_that_bars_close():
    flat = BarParticipationFill(
        spread_bps=0.0, slippage_mean_bps=0.0, slippage_std_bps=0.0, impact_bps_at_full_participation=0.0
    )
    bars = [Bar(_at(0), "X", 100, 100, 100, 100, 1_000), Bar(_at(60), "X", 100, 110, 100, 110, 1_000)]

    _, portfolio, _ = _run(bars, {0: [Signal(_at(0), "X", BUY, 100.0, quantity=10)]}, fill_model=flat)

    assert portfolio.last_prices["X"] == 110.0
    assert portfolio.final_balance == pytest.approx(10_100.0)


# ----- Risk counts an event's earlier orders ----- #

@pytest.mark.parametrize(
    ("price", "liquidity"), [(10.0, Liquidity.TAKER), (9.0, Liquidity.MAKER)], ids=["taking", "resting"]
)
def test_a_ladder_in_one_event_shares_one_exposure_limit(price, liquidity):
    ladder = [_signal(BUY, price, 10.0, liquidity=liquidity) for _ in range(5)]

    _, portfolio, broker = _run(
        [_book(0), _book(1)], {0: ladder}, rules=[MaxSymbolExposure(capital=10_000.0, max_notional_fraction=0.02)],
    )

    resting = sum(view.remaining_quantity * view.limit_price for view in broker.open_order_views())
    assert portfolio.open_cost_by_symbol.get("X", 0.0) + resting == pytest.approx(200.0)


def test_the_exposure_of_held_contracts_includes_their_multiplier():
    contracts = ContractRegistry([Contract("X", "X", multiplier=100.0)])

    _, portfolio, _ = _run(
        [_book(second) for second in range(4)], {second: [_signal(BUY, 10.0, 1.0, at=second)] for second in range(3)},
        rules=[MaxSymbolExposure(capital=10_000.0, max_notional_fraction=0.15)], contracts=contracts,
    )

    assert portfolio.open_cost_by_symbol["X"] <= 1_500.0 + 1e-9


def test_a_short_uses_up_no_room_to_buy():
    _, portfolio, _ = _run(
        [_book(0), _book(1), _book(2)], {0: [_signal(SELL, 9.0, 10.0)], 1: [_signal(BUY, 10.0, 10.0, at=1)]},
        rules=[MaxSymbolExposure(capital=10_000.0, max_notional_fraction=0.01)],
    )

    assert portfolio.open_qty_by_symbol == {}


@pytest.mark.parametrize("broker", [
    lambda: OrderBookSimBroker(maker_rebate_bps=0.0, taker_fee_bps=0.0, seed=3),
    lambda: Venue(IBKRBroker(), confirms_cancels=True).broker,
], ids=["simulated", "ibkr"])
def test_a_ladder_is_capped_alike_in_simulation_and_live(broker):
    strategy = ScriptedStrategy({0: [Quote(BUY, 99.0), Quote(BUY, 98.0), Quote(BUY, 97.0)]})

    run_at(
        strategy, broker(), [venue_book(0), venue_book(1)],
        risk_manager=RiskManager(rules=[MaxSymbolExposure(capital=100_000.0, max_notional_fraction=0.0197)]),
    )

    assert [(price, pytest.approx(quantity)) for _, price, quantity in strategy.resting[1]] == [
        (98.0, 10.0), (99.0, 10.0),
    ]


# ----- Prints a feed reports late ----- #

def _late_print(seconds: float, observed: float, price: float = 9.0) -> PublicTrade:
    return PublicTrade(_at(seconds), "X", price, 5.0, observed_at=_at(observed))


def test_a_late_print_fills_orders_when_it_traded_and_is_seen_when_it_was_reported():
    strategy, portfolio, _ = _run(
        [_book(0, size=0.5), _late_print(1, observed=3), _book(2, size=0.5), _book(4, size=0.5)],
        {0: [_signal(BUY, 9.0, 1.0, liquidity=Liquidity.MAKER)]},
        replay_observed_at=True,
    )

    assert strategy.calls == ["book", "accepted", "fill", "book", "print", "book"]


def test_a_late_print_marks_the_portfolio_only_once_reported():
    class Marks(BasicPortfolio):
        def __init__(self) -> None:
            super().__init__(1_000.0)
            self.marked = []

        def mark(self, symbol, price, time_stamp) -> None:
            self.marked.append((price, time_stamp))
            super().mark(symbol, price, time_stamp)

    portfolio = Marks()
    asyncio.run(ExecutionSystem(
        ListDataSource([_book(0), _late_print(1, observed=3, price=20.0), _book(2), _book(4)]), Scripted(),
        risk_manager=RiskManager(rules=[]), portfolio=portfolio, broker=SimulatedBroker(QueueAwareFill()),
        replay_observed_at=True,
    ).run())

    assert portfolio.marked == [(9.5, _at(0)), (9.5, _at(2)), (20.0, _at(3)), (9.5, _at(4))]


def test_a_print_is_delivered_at_once_unless_replaying():
    strategy, _, _ = _run([_book(0), _late_print(1, observed=3), _book(2)])

    assert strategy.calls == ["book", "print", "book"]


def test_an_order_sent_on_a_late_print_trades_on_the_next_quote():
    class BuyOnPrint(Scripted):
        def on_public_trade(self, trade, context=None):
            return _signal(BUY, 10.0, 1.0, at=3)

    _, portfolio, _ = _run(
        [_book(0), _late_print(1, observed=3), _book(2), _book(4)], strategy=BuyOnPrint(), replay_observed_at=True,
    )

    stamps = [point.time_stamp for point in portfolio.equity_curve]
    assert stamps == sorted(stamps)
    assert [trade.open_time for trade in portfolio.open_trades] == [_at(4)]


@pytest.mark.parametrize(("latency_ms", "opened"), [(0, 4), (2_000, 5)])
def test_an_order_stamped_with_a_late_prints_time_is_sent_once_it_was_reported(latency_ms, opened):
    class BuyOnPrint(Scripted):
        def on_public_trade(self, trade, context=None):
            return Signal(trade.time_stamp, "X", BUY, 10.0, quantity=1.0, limit_price=10.0, liquidity=Liquidity.TAKER)

    portfolio = BasicPortfolio(1_000.0)
    asyncio.run(ExecutionSystem(
        ListDataSource([_book(0), _late_print(1, observed=3), _book(2), _book(4), _book(5)]), BuyOnPrint(),
        risk_manager=RiskManager(rules=[]), portfolio=portfolio, replay_observed_at=True,
        broker=SimulatedBroker(QueueAwareFill(), min_latency_ms=latency_ms, max_latency_ms=latency_ms),
    ).run())

    stamps = [point.time_stamp for point in portfolio.equity_curve]
    assert stamps == sorted(stamps)
    assert [trade.open_time for trade in portfolio.open_trades] == [_at(opened)]


def test_a_print_reported_after_the_last_event_is_never_seen():
    strategy, _, _ = _run([_book(0), _late_print(1, observed=30), _book(2)], replay_observed_at=True)

    assert strategy.calls == ["book", "book"]


# ----- Ending ----- #

def test_a_run_that_fails_ends_the_strategy_once():
    class Failing(Scripted):
        def on_order_book(self, book, context=None):
            raise ValueError("no")

    strategy = Failing()
    with pytest.raises(ValueError):
        _run([_book(0)], strategy=strategy)

    assert strategy.ended == 1
