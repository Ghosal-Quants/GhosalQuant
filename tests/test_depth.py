from datetime import datetime, timezone

import pytest

from ghosalquant.core.depth import Sweep, price_at_depth, sweep, sweep_levels, without_orders
from ghosalquant.core.types import BookLevel, OpenOrderView, Order, OrderBook, SignalType

T0 = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)
BUY, SELL = SignalType.BUY, SignalType.SELL


def _book(bids=(), asks=(), symbol="X") -> OrderBook:
    return OrderBook(T0, symbol, tuple(BookLevel(*level) for level in bids), tuple(BookLevel(*level) for level in asks))


def _resting(side, quantity, price, *, symbol="X") -> OpenOrderView:
    order = Order(T0, symbol, side, quantity, price, limit_price=price)
    return OpenOrderView("1", order, quantity, T0, limit_price=price)


def _levels(levels):
    return [(level.price, level.quantity) for level in levels]


# ----- The book without our own orders ----- #

def test_our_orders_are_taken_out_of_the_levels_they_rest_at():
    book = _book([(10.0, 5.0), (9.0, 2.0)], [(11.0, 3.0), (12.0, 7.0)])

    external = without_orders(book, [_resting(BUY, 5.0, 10.0), _resting(SELL, 1.0, 11.0), _resting(SELL, 9.0, 12.5)])

    assert _levels(external.bids) == [(9.0, 2.0)]
    assert _levels(external.asks) == [(11.0, 2.0), (12.0, 7.0)]
    assert external.best_bid.price == 9.0


def test_a_venue_that_lists_each_order_has_ours_taken_once():
    book = _book([(10.0, 2.0), (10.0, 3.0), (10.0, 4.0)])

    assert _levels(without_orders(book, [_resting(BUY, 4.0, 10.0)]).bids) == [(10.0, 1.0), (10.0, 4.0)]


def test_an_order_the_venue_has_not_shown_takes_no_more_than_is_there():
    assert _levels(without_orders(_book([(10.0, 2.0), (9.0, 2.0)]), [_resting(BUY, 5.0, 10.0)]).bids) == [(9.0, 2.0)]


def test_float_noise_in_a_displayed_price_still_matches():
    book = _book([(0.1 + 0.2, 2.0)])

    assert without_orders(book, [_resting(BUY, 2.0, 0.3)]).bids == ()


def test_a_market_order_takes_nothing_out_of_the_book():
    book = _book([(10.0, 2.0)])
    order = Order(T0, "X", BUY, 2.0, 10.0)

    assert without_orders(book, [OpenOrderView("1", order, 2.0, T0)]) is book


def test_a_book_without_our_orders_is_returned_as_it_is():
    book = _book([(10.0, 2.0)])

    assert without_orders(book, []) is book
    assert without_orders(book, [_resting(BUY, 2.0, 10.0, symbol="Y"), _resting(SELL, 2.0, 11.0)]) is book


# ----- What an order would take ----- #

def test_a_sweep_takes_the_best_levels_first():
    taken = sweep(_book(asks=[(10.0, 2.0), (11.0, 3.0), (12.0, 9.0)]), BUY, 4.0)

    assert (taken.quantity, taken.notional, taken.worst_price, taken.levels_used) == (4.0, 42.0, 11.0, 2)
    assert taken.vwap == pytest.approx(10.5)


def test_a_limit_stops_a_sweep():
    book = _book([(10.0, 2.0), (9.0, 3.0)], [(11.0, 2.0), (12.0, 3.0)])

    assert sweep(book, BUY, 9.0, limit_price=11.0).quantity == 2.0
    assert sweep(book, SELL, 9.0, limit_price=9.5).quantity == 2.0
    assert sweep(book, SELL, 9.0).quantity == 5.0


def test_one_side_of_a_book_is_swept_the_same_way():
    book = _book(asks=[(10.0, 2.0), (11.0, 3.0)])

    assert sweep_levels(book.asks, 4.0) == sweep(book, BUY, 4.0)


def test_a_sweep_of_nothing():
    taken = sweep(_book(), BUY, 4.0)

    assert taken == Sweep(0.0, 0.0, None, 0)
    assert taken.vwap is None


# ----- Where enough size rests ----- #

def test_price_at_depth_is_where_the_size_is_reached():
    levels = _book([(10.0, 2.0), (9.0, 3.0), (8.0, 9.0)]).bids

    assert [price_at_depth(levels, quantity) for quantity in (1.0, 2.0, 5.0, 6.0, 15.0)] == [10.0, 10.0, 9.0, 8.0, None]
    assert price_at_depth(_book([(10.0, 0.7), (9.0, 0.1)]).bids, 0.8) == 9.0
