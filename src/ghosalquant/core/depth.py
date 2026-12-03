from dataclasses import dataclass
from itertools import takewhile
from typing import Iterable, Sequence

from .types import BookLevel, OpenOrderView, OrderBook, SignalType

_EPS = 1e-12


@dataclass(frozen=True, slots=True)
class Sweep:
    """What an order would take from a book at once."""
    quantity: float
    notional: float
    worst_price: float | None
    levels_used: int

    @property
    def vwap(self) -> float | None:
        return self.notional / self.quantity if self.quantity > 0.0 else None


def without_orders(book: OrderBook, orders: Iterable[OpenOrderView]) -> OrderBook:
    """The book less our own resting ``orders``, which only a live venue displays."""
    own: dict[tuple[SignalType, float], float] = {}
    for view in orders:
        if view.symbol != book.symbol:
            continue
        price = view.limit_price if view.limit_price is not None else view.order.declared_limit_price
        if price is None:
            continue
        key = (view.side, price_key(price))
        own[key] = own.get(key, 0.0) + float(view.remaining_quantity)

    bids = _external(book.bids, SignalType.BUY, own)
    asks = _external(book.asks, SignalType.SELL, own)
    if bids is book.bids and asks is book.asks:
        return book
    return book.replace(bids=bids, asks=asks)


def sweep(book: OrderBook, side: SignalType, quantity: float, *, limit_price: float | None = None) -> Sweep:
    """What a ``side`` order for ``quantity`` would take, up to its limit."""
    buying = side is SignalType.BUY
    levels: Iterable[BookLevel] = book.asks if buying else book.bids
    if limit_price is not None:
        levels = takewhile(
            lambda level: level.price <= limit_price if buying else level.price >= limit_price, levels
        )
    return sweep_levels(levels, quantity)


def sweep_levels(levels: Iterable[BookLevel], quantity: float) -> Sweep:
    """What ``quantity`` would take from one side of a book, best first."""
    remaining = float(quantity)
    taken = notional = 0.0
    worst_price: float | None = None
    used = 0
    for level in levels:
        if remaining <= _EPS:
            break
        take = min(remaining, float(level.quantity))
        if take <= 0.0:
            continue
        remaining -= take
        taken += take
        notional += take * float(level.price)
        worst_price = float(level.price)
        used += 1
    return Sweep(taken, notional, worst_price, used)


def price_at_depth(levels: Sequence[BookLevel], quantity: float) -> float | None:
    """The price where one side of a book, best first, reaches ``quantity``, or ``None`` if it never does."""
    total = 0.0
    for level in levels:
        total += level.quantity
        if total >= quantity - _EPS:
            return level.price
    return None


def price_key(price: float) -> float:
    return round(float(price), 8)


def _external(
    levels: tuple[BookLevel, ...], side: SignalType, own: dict[tuple[SignalType, float], float]
) -> tuple[BookLevel, ...]:
    external = []
    changed = False
    for level in levels:
        key = (side, price_key(level.price))
        ours = min(float(level.quantity), own.get(key, 0.0))
        if ours <= 0.0:
            external.append(level)
            continue
        changed = True
        own[key] -= ours
        if level.quantity - ours > _EPS:
            external.append(BookLevel(level.price, level.quantity - ours))
    return tuple(external) if changed else levels
