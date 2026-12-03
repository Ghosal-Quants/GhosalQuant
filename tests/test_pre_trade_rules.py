from datetime import datetime, timezone

import pytest

from ghosalquant.brokerage.ibkr import IBKRBroker
from ghosalquant.brokerage.order_book_sim import OrderBookSimBroker
from ghosalquant.core import metadata_keys
from ghosalquant.core.contracts import Contract, ContractRegistry
from ghosalquant.core.types import Liquidity, OpenOrderView, Order, Signal, SignalType
from ghosalquant.risk import BuyingPower, LongOnly, OrderDraft, PriceCollar, RiskContext, RiskManager
from ghosalquant.risk.buying_power import affordable_quantity
from ghosalquant.risk.builder import build_risk_manager
from ghosalquant.util.config import RiskConfig, RiskRuleConfig
from ibkr_venue import Quote, ScriptedStrategy, Venue, book as venue_book, run as run_at

T0 = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)
BUY, SELL = SignalType.BUY, SignalType.SELL
FUTURE = ContractRegistry([Contract("FUT", "IDX", multiplier=10.0, initial_margin=0.2)])


def _draft(side=BUY, quantity=10.0, price=100.0, *, symbol="X", limit=None, **metadata) -> OrderDraft:
    return OrderDraft(T0, symbol, side, quantity, price, metadata=metadata, limit_price=limit)


def _resting(side, quantity, price, *, symbol="X") -> OpenOrderView:
    order = Order(T0, symbol, side, quantity, price, limit_price=price)
    return OpenOrderView("1", order, quantity, T0, limit_price=price)


# ----- What the account can carry ----- #

def test_a_buy_is_affordable_up_to_the_cash_not_already_resting():
    context = RiskContext(cash=1_000.0, open_orders=(_resting(BUY, 3.0, 100.0, symbol="Y"), _resting(BUY, 2.0, 90.0)))

    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx((1_000.0 - 300.0 - 180.0) / 100.0)


def test_a_fully_paid_position_neither_adds_to_nor_takes_from_cash():
    context = RiskContext(cash=1_000.0, open_qty_by_symbol={"X": 50.0, "Y": 5.0}, last_prices={"X": 90.0, "Y": 200.0})

    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx(10.0)


def test_the_proceeds_of_a_short_are_not_spendable():
    context = RiskContext(cash=5_000.0, open_qty_by_symbol={"Y": -20.0}, last_prices={"Y": 100.0})

    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx(10.0)


def test_covering_a_short_is_always_affordable():
    context = RiskContext(cash=0.0, open_qty_by_symbol={"X": -20.0})

    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx(20.0)


def test_a_cover_already_resting_is_not_affordable_twice():
    context = RiskContext(cash=0.0, open_qty_by_symbol={"X": -20.0}, open_orders=(_resting(BUY, 15.0, 100.0),))

    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx(5.0)


def test_a_margined_contract_ties_up_its_margin():
    context = RiskContext(cash=10_000.0, contracts=FUTURE)

    assert affordable_quantity("FUT", BUY, 100.0, context) == pytest.approx(10_000.0 / (100.0 * 10.0 * 0.2))
    assert affordable_quantity("FUT", SELL, 100.0, context) == pytest.approx(10_000.0 / (100.0 * 10.0 * 0.2))


def test_the_cash_a_margined_position_went_through_is_not_its_cost():
    context = RiskContext(
        cash=-10_000.0, open_qty_by_symbol={"FUT": 20.0}, last_prices={"FUT": 100.0}, contracts=FUTURE,
    )

    assert affordable_quantity("FUT", BUY, 100.0, context) == pytest.approx(30.0)
    assert affordable_quantity("FUT", SELL, 100.0, context) == pytest.approx(20.0 + 50.0)
    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx(60.0)


def test_a_loss_on_a_margined_position_reduces_what_is_left():
    context = RiskContext(
        cash=-10_000.0, open_qty_by_symbol={"FUT": 20.0}, last_prices={"FUT": 80.0}, contracts=FUTURE,
    )

    equity, margin = -10_000.0 + 20.0 * 80.0 * 10.0, 20.0 * 80.0 * 10.0 * 0.2
    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx((equity - margin) / 100.0)


def test_quotes_on_both_sides_of_a_margined_contract_tie_up_the_larger():
    context = RiskContext(
        cash=10_000.0, contracts=FUTURE,
        open_orders=(_resting(BUY, 10.0, 99.0, symbol="FUT"), _resting(SELL, 5.0, 101.0, symbol="FUT")),
    )

    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx((10_000.0 - 10.0 * 99.0 * 10.0 * 0.2) / 100.0)
    assert affordable_quantity("FUT", SELL, 100.0, context) == pytest.approx((10_000.0 - 5.0 * 101.0 * 2.0) / 200.0)


def test_every_quote_resting_on_a_side_ties_up_its_margin():
    context = RiskContext(
        cash=10_000.0, contracts=FUTURE,
        open_orders=(_resting(BUY, 10.0, 99.0, symbol="FUT"), _resting(BUY, 5.0, 98.0, symbol="FUT")),
    )

    margin = (10.0 * 99.0 + 5.0 * 98.0) * 10.0 * 0.2
    assert affordable_quantity("X", BUY, 100.0, context) == pytest.approx((10_000.0 - margin) / 100.0)
    assert affordable_quantity("FUT", BUY, 100.0, context) == pytest.approx((10_000.0 - margin) / 200.0)


@pytest.mark.parametrize("limit", [95.0, 100.0, 105.0])
def test_a_position_is_valued_at_its_mark(limit):
    context = RiskContext(
        cash=-10_000.0, open_qty_by_symbol={"FUT": 20.0}, last_prices={"FUT": 100.0}, contracts=FUTURE,
    )

    equity, margin = -10_000.0 + 20.0 * 1_000.0, 20.0 * 1_000.0 * 0.2
    assert affordable_quantity("FUT", BUY, limit, context) == pytest.approx((equity - margin) / (limit * 10.0 * 0.2))


def test_covering_above_the_mark_costs_cash():
    context = RiskContext(cash=5_000.0, open_qty_by_symbol={"X": -20.0}, last_prices={"X": 100.0})

    assert affordable_quantity("X", BUY, 110.0, context) == pytest.approx(20.0 + (5_000.0 - 20.0 * 110.0) / 110.0)


def test_a_margin_must_be_positive():
    with pytest.raises(ValueError, match="initial_margin"):
        Contract("FUT", "IDX", initial_margin=0.0)


# ----- BuyingPower ----- #

def test_buying_power_trims_an_order_to_what_the_account_can_carry():
    draft = _draft(quantity=50.0, price=100.0, limit=110.0)

    assert BuyingPower(buffer=0.1).apply(draft, RiskContext(cash=1_210.0, current_equity=1_210.0))
    assert draft.quantity == pytest.approx((1_210.0 * 0.9) / 110.0)


def test_buying_power_drops_an_order_the_account_can_carry_none_of():
    assert not BuyingPower().apply(_draft(), RiskContext(cash=0.0))


def test_buying_power_uses_the_all_in_cost_a_strategy_states():
    draft = _draft(quantity=50.0, price=100.0, **{metadata_keys.RISK_UNIT_COST: 101.0})

    BuyingPower().apply(draft, RiskContext(cash=1_010.0))

    assert draft.quantity == pytest.approx(10.0)


@pytest.mark.parametrize("broker", [
    lambda: OrderBookSimBroker(maker_rebate_bps=0.0, taker_fee_bps=0.0, seed=3),
    lambda: Venue(IBKRBroker(), confirms_cancels=True).broker,
], ids=["simulated", "ibkr"])
def test_buying_power_holds_a_ladder_to_the_cash_in_simulation_and_live(broker):
    strategy = ScriptedStrategy({0: [Quote(BUY, 90.0, 800.0), Quote(BUY, 80.0, 800.0)]})

    run_at(
        strategy, broker(), [venue_book(0), venue_book(1)], risk_manager=RiskManager(rules=[BuyingPower()]),
    )

    assert strategy.resting[1] == [("BUY", 80.0, pytest.approx(350.0)), ("BUY", 90.0, 800.0)]


def test_a_target_weight_in_a_future_is_sized_on_margin():
    context = RiskContext(
        cash=-10_000.0, current_equity=10_000.0, open_qty_by_symbol={"FUT": 20.0}, last_prices={"FUT": 100.0},
        contracts=FUTURE,
    )
    signal = Signal(T0, "FUT", BUY, 100.0, metadata={metadata_keys.TARGET_WEIGHT: 3.0})

    order = RiskManager(rules=[], cash_buffer=0.0).evaluate(signal, context)

    assert order.quantity == pytest.approx(10.0)


# ----- LongOnly ----- #

def test_a_sell_is_trimmed_to_what_no_resting_sell_covers():
    draft = _draft(SELL, 10.0)
    context = RiskContext(
        open_qty_by_symbol={"X": 12.0}, open_orders=(_resting(SELL, 5.0, 101.0), _resting(BUY, 4.0, 99.0))
    )

    assert LongOnly().apply(draft, context)
    assert draft.quantity == pytest.approx(7.0)


@pytest.mark.parametrize("held", [0.0, -5.0, 5.0])
def test_a_sell_of_nothing_left_is_dropped(held):
    context = RiskContext(open_qty_by_symbol={"X": held}, open_orders=(_resting(SELL, 5.0, 101.0),))

    assert not LongOnly().apply(_draft(SELL, 1.0), context)


def test_buys_pass_long_only():
    assert LongOnly().apply(_draft(BUY, 10.0), RiskContext())


def test_two_exits_sent_together_cannot_add_up_to_a_short():
    strategy = ScriptedStrategy({
        0: [Quote(BUY, 101.0, 10.0, Liquidity.TAKER)],
        1: [Quote(SELL, 102.0, 10.0), Quote(SELL, 103.0, 10.0)],
    })
    run_at(
        strategy, OrderBookSimBroker(maker_rebate_bps=0.0, taker_fee_bps=0.0, seed=3),
        [venue_book(second) for second in range(3)], risk_manager=RiskManager(rules=[LongOnly()]),
    )

    assert strategy.resting[2] == [("SELL", 102.0, 10.0)]


# ----- PriceCollar ----- #

@pytest.mark.parametrize(("side", "limit", "passes"), [
    (BUY, 104.0, True), (BUY, 106.0, False), (BUY, 50.0, True),
    (SELL, 96.0, True), (SELL, 94.0, False), (SELL, 150.0, True),
])
def test_a_limit_far_through_the_last_price_is_dropped(side, limit, passes):
    context = RiskContext(last_prices={"X": 100.0})

    assert PriceCollar(max_deviation=0.05).apply(_draft(side, limit=limit), context) is passes


def test_the_collar_needs_a_price_and_a_limit():
    collar = PriceCollar(max_deviation=0.05)

    assert collar.apply(_draft(limit=1_000.0), RiskContext())
    assert collar.apply(_draft(), RiskContext(last_prices={"X": 100.0}))


def test_the_collar_reads_the_portfolios_marks():
    strategy = ScriptedStrategy({1: [Quote(BUY, 1_000.0), Quote(BUY, 99.0)]})
    run_at(
        strategy, OrderBookSimBroker(maker_rebate_bps=0.0, taker_fee_bps=0.0, seed=3),
        [venue_book(second) for second in range(3)], risk_manager=RiskManager(rules=[PriceCollar(max_deviation=0.1)]),
    )

    assert strategy.accepted == [("BUY", 99.0)]


def test_the_collar_must_be_positive():
    with pytest.raises(ValueError, match="max_deviation"):
        PriceCollar(max_deviation=0.0)


# ----- Configuration ----- #

def test_the_rules_are_available_to_a_config():
    manager = build_risk_manager(RiskConfig(rules=[
        RiskRuleConfig(name="BuyingPower", params={"buffer": 0.02}),
        RiskRuleConfig(name="LongOnly", params={}),
        RiskRuleConfig(name="PriceCollar", params={"max_deviation": 0.05}),
    ]))

    assert [type(rule) for rule in manager.rules] == [BuyingPower, LongOnly, PriceCollar]
    assert manager.rules[0].buffer == 0.02
