import pytest

from ghosalquant.brokerage.broker_base import Broker
from ghosalquant.brokerage.ibkr import IBKRBroker
from ghosalquant.brokerage.order_book_sim import OrderBookSimBroker
from ghosalquant.core import metadata_keys
from ghosalquant.core.types import SignalType
from ghosalquant.risk.risk_manager import RiskManager
from ghosalquant.risk.rules.rule_max_symbol_exposure import MaxSymbolExposure
from ibkr_venue import Quote, ScriptedStrategy, Venue, at_second, book, run

BUY, SELL = SignalType.BUY, SignalType.SELL
REPLACE_ENTRIES = {metadata_keys.REPLACE_ENTRY_ORDERS: True}
REPLACE_EXITS = {metadata_keys.REPLACE_EXIT_ORDERS: True}


def _slot(name: str, *, replaces: str | None = None) -> dict:
    metadata = {metadata_keys.ORDER_SLOT: name}
    if replaces is not None:
        metadata |= REPLACE_ENTRIES | {metadata_keys.REPLACE_ORDER_SLOTS: (replaces,)}
    return metadata


def _simulated() -> OrderBookSimBroker:
    return OrderBookSimBroker(maker_rebate_bps=0.0, taker_fee_bps=0.0, seed=3)


def _both_ways(plan, last_second: int = 3, *, rules=()):
    events = [book(second) for second in range(last_second + 1)]
    simulated = ScriptedStrategy(plan)
    run(simulated, _simulated(), events, risk_manager=RiskManager(rules=list(rules)))
    live = ScriptedStrategy(plan)
    run(
        live, Venue(IBKRBroker(), confirms_cancels=True).broker, events,
        risk_manager=RiskManager(rules=list(rules)),
    )
    assert live.resting == simulated.resting
    assert live.accepted == simulated.accepted
    return simulated


# ----- The same in simulation and at IB when cancels confirm at once ----- #

def test_a_replacing_order_cancels_its_own_side_first():
    strategy = _both_ways({
        0: [Quote(BUY, 99.0), Quote(BUY, 98.0), Quote(SELL, 101.0)],
        1: [Quote(BUY, 99.5, metadata=REPLACE_ENTRIES)],
    })

    assert strategy.resting[2] == [("BUY", 99.5, 10.0), ("SELL", 101.0, 10.0)]


def test_a_replacing_exit_leaves_the_entries():
    strategy = _both_ways({
        0: [Quote(BUY, 99.0), Quote(SELL, 101.0), Quote(SELL, 102.0)],
        1: [Quote(SELL, 100.5, metadata=REPLACE_EXITS)],
    })

    assert strategy.resting[2] == [("BUY", 99.0, 10.0), ("SELL", 100.5, 10.0)]


def test_a_ladder_keeps_every_rung_it_sends_in_one_event():
    strategy = _both_ways({
        0: [Quote(BUY, 99.0)],
        1: [Quote(BUY, 98.5, metadata=REPLACE_ENTRIES), Quote(BUY, 98.0, metadata=REPLACE_ENTRIES)],
    })

    assert strategy.resting[2] == [("BUY", 98.0, 10.0), ("BUY", 98.5, 10.0)]


def test_an_order_without_the_flag_replaces_nothing():
    strategy = _both_ways({0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 98.0)]})

    assert strategy.resting[2] == [("BUY", 98.0, 10.0), ("BUY", 99.0, 10.0)]


def test_a_replacement_by_slot_leaves_the_other_slots_resting():
    strategy = _both_ways({
        0: [Quote(BUY, 99.0, metadata=_slot("near")), Quote(BUY, 90.0, metadata=_slot("far"))],
        1: [Quote(BUY, 99.5, metadata=_slot("near", replaces="near"))],
    })

    assert strategy.resting[2] == [("BUY", 90.0, 10.0), ("BUY", 99.5, 10.0)]


def test_a_single_slot_can_be_a_string():
    strategy = _both_ways({
        0: [Quote(BUY, 99.0, metadata=_slot("near")), Quote(BUY, 90.0, metadata=_slot("far"))],
        1: [Quote(BUY, 99.5, metadata=REPLACE_ENTRIES | {metadata_keys.REPLACE_ORDER_SLOTS: "near"})],
    })

    assert strategy.resting[2] == [("BUY", 90.0, 10.0), ("BUY", 99.5, 10.0)]


def test_two_slots_are_replaced_in_one_event():
    strategy = _both_ways({
        0: [Quote(BUY, 99.0, metadata=_slot("near")), Quote(BUY, 90.0, metadata=_slot("far"))],
        1: [
            Quote(BUY, 99.5, metadata=_slot("near", replaces="near")),
            Quote(BUY, 91.0, metadata=_slot("far", replaces="far")),
        ],
    })

    assert strategy.resting[2] == [("BUY", 91.0, 10.0), ("BUY", 99.5, 10.0)]


# ----- Risk checks a replacement without what it replaces ----- #

def _cap(notional: float) -> MaxSymbolExposure:
    return MaxSymbolExposure(capital=100_000.0, max_notional_fraction=notional / 100_000.0)


def test_a_quote_that_fills_its_limit_is_replaced_at_full_size():
    strategy = _both_ways({0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 98.0, metadata=REPLACE_ENTRIES)]}, rules=[_cap(990.0)])

    assert strategy.resting[2] == [("BUY", 98.0, 10.0)]


def test_a_replacement_by_slot_shares_the_limit_with_the_other_slots():
    strategy = _both_ways({
        0: [Quote(BUY, 99.0, metadata=_slot("near")), Quote(BUY, 90.0, metadata=_slot("far"))],
        1: [Quote(BUY, 99.5, 20.0, metadata=_slot("near", replaces="near"))],
    }, rules=[_cap(1_895.0)])

    assert strategy.resting[2] == [("BUY", 90.0, 10.0), ("BUY", 99.5, pytest.approx(10.0))]


def test_the_rungs_of_a_replacing_ladder_share_the_limit():
    strategy = _both_ways({
        0: [Quote(BUY, 99.0)],
        1: [Quote(BUY, 98.0, metadata=REPLACE_ENTRIES), Quote(BUY, 97.0, metadata=REPLACE_ENTRIES)],
    }, rules=[_cap(980.0)])

    assert strategy.resting[2] == [("BUY", 98.0, 10.0)]


def _weight(weight: float) -> dict:
    return REPLACE_ENTRIES | {metadata_keys.TARGET_WEIGHT: weight}


def test_a_target_weight_is_sized_without_the_orders_it_replaces():
    strategy = _both_ways({0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 98.0, metadata=_weight(0.049))]})

    assert strategy.resting[2] == [("BUY", 98.0, pytest.approx(50.0))]


def test_a_target_weight_already_met_still_cancels_what_it_replaces():
    strategy = _both_ways({0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 98.0, metadata=_weight(0.0))]})

    assert strategy.resting[2] == []


def test_a_target_weight_sent_twice_in_one_event_keeps_its_order():
    strategy = _both_ways({0: [], 1: [Quote(BUY, 98.0, metadata=_weight(0.049))] * 2})

    assert strategy.resting[2] == [("BUY", 98.0, pytest.approx(50.0))]


def test_a_target_weight_sized_as_a_sell_cancels_the_buys_it_replaces():
    plan = {0: [Quote(BUY, 101.0, 100.0)], 1: [Quote(BUY, 99.0)], 2: [Quote(BUY, 101.0, metadata=_weight(0.05))]}
    simulated = ScriptedStrategy(plan)
    run(simulated, _simulated(), [book(second) for second in range(4)])
    _, live = _at_ib(plan, range(4), script={
        1: lambda ib: ib.execute(101, 100.0, 100.02),
        3: lambda ib: ib.confirm_cancel(102),
    })

    for strategy in (simulated, live):
        (side, limit, quantity), = strategy.resting[3]
        assert (side, limit) == ("SELL", 101.0)
        assert quantity == pytest.approx(100.0 - 0.05 * 100_000.0 / 101.0, rel=1e-3)


# ----- Nothing is cancelled for an order that will not go out ----- #

class _BlockAfterFirst:
    def __init__(self) -> None:
        self.seen = 0

    def apply(self, draft, context) -> bool:
        self.seen += 1
        return self.seen == 1


@pytest.mark.parametrize("make_broker", [_simulated, lambda: Venue(IBKRBroker(), confirms_cancels=True).broker],
                         ids=["simulated", "ibkr"])
def test_an_order_the_risk_rules_block_cancels_nothing(make_broker):
    strategy = ScriptedStrategy({0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 99.5, metadata=REPLACE_ENTRIES)]})

    run(strategy, make_broker(), [book(0), book(1), book(2)], risk_manager=RiskManager(rules=[_BlockAfterFirst()]))

    assert strategy.resting[2] == [("BUY", 99.0, 10.0)]


def test_a_broker_that_cannot_report_orders_just_submits():
    class Blind(Broker):
        def __init__(self) -> None:
            self.submitted = []

        def submit(self, order):
            self.submitted.append(order)
            return "1"

        def get_fills(self):
            return []

    broker = Blind()
    strategy = ScriptedStrategy({0: [Quote(BUY, 99.0, metadata=REPLACE_ENTRIES)]})

    run(strategy, broker, [book(0)])

    assert len(broker.submitted) == 1


# ----- At IB a cancel takes time, and both orders must not work at once ----- #

def _at_ib(plan, seconds, *, script=None, rules=()):
    """IB leaves each cancel pending; ``script`` maps a second to what IB does just before that event."""
    venue = Venue(IBKRBroker())
    strategy = ScriptedStrategy(plan)

    def before(event) -> None:
        action = (script or {}).get(at_second(event))
        if action is not None:
            action(venue)

    run(
        strategy, venue.broker, [book(second) for second in seconds], before=before,
        risk_manager=RiskManager(rules=list(rules)),
    )
    return venue, strategy


def _prices(venue) -> list[float]:
    return [order.lmtPrice for order in venue.placed]


def test_a_replacement_waits_until_ib_confirms_the_cancel():
    venue, strategy = _at_ib(
        {0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 99.5, metadata=REPLACE_ENTRIES)]},
        range(5),
        script={3: lambda ib: ib.confirm_cancel(101)},
    )

    assert venue.cancels == [101]
    assert _prices(venue) == [99.0, 99.5]
    assert strategy.resting[2] == [("BUY", 99.0, 10.0)]
    assert strategy.resting[3] == [("BUY", 99.5, 10.0)]
    assert strategy.accepted == [("BUY", 99.0), ("BUY", 99.5)]


def test_a_held_ladder_goes_out_whole():
    venue, _ = _at_ib(
        {0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 98.5, metadata=REPLACE_ENTRIES), Quote(BUY, 98.0, metadata=REPLACE_ENTRIES)]},
        range(4),
        script={2: lambda ib: ib.confirm_cancel(101)},
    )

    assert _prices(venue) == [99.0, 98.5, 98.0]


def test_a_replaced_order_that_fills_drops_the_replacement():
    def fill_then_confirm(ib: Venue) -> None:
        ib.execute(101, 4.0, 99.0)
        ib.confirm_cancel(101)

    venue, _ = _at_ib(
        {0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 99.5, metadata=REPLACE_ENTRIES)]},
        range(5),
        script={2: fill_then_confirm},
    )

    assert _prices(venue) == [99.0]


def test_a_newer_replacement_supersedes_a_held_one():
    venue, _ = _at_ib(
        {
            0: [Quote(BUY, 99.0)],
            1: [Quote(BUY, 99.5, metadata=REPLACE_ENTRIES)],
            2: [Quote(BUY, 99.7, metadata=REPLACE_ENTRIES)],
        },
        range(5),
        script={3: lambda ib: ib.confirm_cancel(101)},
    )

    assert venue.cancels == [101]
    assert _prices(venue) == [99.0, 99.7]


def test_a_replacement_left_waiting_too_long_is_dropped():
    venue, _ = _at_ib(
        {0: [Quote(BUY, 99.0)], 1: [Quote(BUY, 99.5, metadata=REPLACE_ENTRIES)]},
        [0, 1, 2, 31, 32],
        script={32: lambda ib: ib.confirm_cancel(101)},
    )

    assert venue.cancels == [101]
    assert _prices(venue) == [99.0]


def test_a_held_replacement_takes_up_the_limit():
    venue, _ = _at_ib(
        {
            0: [Quote(BUY, 99.0)],
            1: [Quote(BUY, 98.0, metadata=REPLACE_ENTRIES), Quote(BUY, 97.0, metadata=REPLACE_ENTRIES)],
            2: [Quote(BUY, 96.0)],
        },
        range(5),
        script={3: lambda ib: ib.confirm_cancel(101)},
        rules=[_cap(990.0)],
    )

    assert [(order.lmtPrice, order.totalQuantity) for order in venue.placed[:2]] == [(99.0, 10.0), (98.0, 10.0)]
    assert sum(order.lmtPrice * order.totalQuantity for order in venue.placed[1:]) == pytest.approx(990.0)


def test_slots_held_at_once_go_out_as_each_cancel_confirms():
    venue, _ = _at_ib(
        {
            0: [Quote(BUY, 99.0, metadata=_slot("near")), Quote(BUY, 90.0, metadata=_slot("far"))],
            1: [
                Quote(BUY, 99.5, metadata=_slot("near", replaces="near")),
                Quote(BUY, 91.0, metadata=_slot("far", replaces="far")),
            ],
        },
        range(6),
        script={2: lambda ib: ib.confirm_cancel(102), 4: lambda ib: ib.confirm_cancel(101)},
    )

    assert venue.cancels == [101, 102]
    assert _prices(venue) == [99.0, 90.0, 91.0, 99.5]


def test_a_newer_replacement_of_a_slot_supersedes_only_that_slot():
    venue, _ = _at_ib(
        {
            0: [Quote(BUY, 99.0, metadata=_slot("near")), Quote(BUY, 90.0, metadata=_slot("far"))],
            1: [
                Quote(BUY, 99.5, metadata=_slot("near", replaces="near")),
                Quote(BUY, 91.0, metadata=_slot("far", replaces="far")),
            ],
            2: [Quote(BUY, 99.7, metadata=_slot("near", replaces="near"))],
        },
        range(6),
        script={4: lambda ib: (ib.confirm_cancel(101), ib.confirm_cancel(102))},
    )

    assert sorted(_prices(venue)) == [90.0, 91.0, 99.0, 99.7]


def test_a_newer_replacement_of_the_whole_side_supersedes_every_held_slot():
    venue, _ = _at_ib(
        {
            0: [Quote(BUY, 99.0, metadata=_slot("near")), Quote(BUY, 90.0, metadata=_slot("far"))],
            1: [Quote(BUY, 99.5, metadata=_slot("near", replaces="near"))],
            2: [Quote(BUY, 95.0, metadata=REPLACE_ENTRIES)],
        },
        range(6),
        script={4: lambda ib: (ib.confirm_cancel(101), ib.confirm_cancel(102))},
    )

    assert _prices(venue) == [99.0, 90.0, 95.0]


def test_a_fill_that_arrives_while_another_replacement_goes_out_drops_the_one_it_replaces():
    venue = Venue(IBKRBroker())
    place = venue.ib.placeOrder

    def fill_near_as_far_goes_out(contract, order):
        trade = place(contract, order)
        if order.lmtPrice == 91.0:
            venue.execute(102, 10.0, 99.0)
        return trade

    venue.ib.placeOrder = fill_near_as_far_goes_out
    strategy = ScriptedStrategy({
        0: [Quote(BUY, 90.0, metadata=_slot("far")), Quote(BUY, 99.0, metadata=_slot("near"))],
        1: [
            Quote(BUY, 91.0, metadata=_slot("far", replaces="far")),
            Quote(BUY, 99.5, metadata=_slot("near", replaces="near")),
        ],
    })

    run(
        strategy, venue.broker, [book(second) for second in range(5)],
        before=lambda event: venue.confirm_cancel(101) if at_second(event) == 3 else None,
    )

    assert _prices(venue) == [90.0, 99.0, 91.0]
