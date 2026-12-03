from collections import defaultdict

from ..core.types import OpenOrderView, SignalType
from .types import RiskContext

_OpenOrders = dict[tuple[str, SignalType], list[OpenOrderView]]


def affordable_quantity(
    symbol: str, side: SignalType, price: float, context: RiskContext, *, reserve: float = 0.0
) -> float:
    """
    The largest ``side`` order the account can carry beside its positions and resting orders.
    What an order closes is always affordable.
    """
    contract = context.contracts.get(symbol)
    unit_value = price * contract.multiplier
    marked_value = _unit_value(symbol, context)
    direction = 1.0 if side is SignalType.BUY else -1.0
    position = _position(symbol, context)
    held = direction * position
    orders: _OpenOrders = defaultdict(list)
    for view in context.open_orders:
        orders[view.symbol, view.side].append(view)
    resting, resting_value = _resting(symbol, side, orders, context)
    closing = max(0.0, -held - resting)

    spare = float(context.cash or 0.0) - reserve + position * marked_value
    spare -= closing * direction * (unit_value - marked_value)
    others = set(context.open_qty_by_symbol) | {view.symbol for view in context.open_orders}
    for other in others - {symbol}:
        spare += _value_beyond_margin(other, orders, context)

    carried = 0.0 if closing > 0.0 else _carried_value(held, marked_value, resting, resting_value)
    return closing + max(0.0, spare / contract.initial_margin - carried) / unit_value


def _value_beyond_margin(symbol: str, orders: _OpenOrders, context: RiskContext) -> float:
    """A position's value less its margin once its resting buys or its resting sells fill, whichever needs more."""
    position = _position(symbol, context)
    unit_value = _unit_value(symbol, context)
    carried = max(
        _carried_value(held, unit_value, *_resting(symbol, side, orders, context))
        for side, held in ((SignalType.BUY, position), (SignalType.SELL, -position))
    )
    return position * unit_value - context.contracts.get(symbol).initial_margin * carried


def _carried_value(held: float, unit_value: float, resting: float, resting_value: float) -> float:
    """The value of a position of ``held`` once the orders resting on its side have filled."""
    if held >= 0.0:
        return held * unit_value + resting_value
    if resting <= -held:
        return -(held + resting) * unit_value
    return resting_value * (held + resting) / resting


def _position(symbol: str, context: RiskContext) -> float:
    return float(context.open_qty_by_symbol.get(symbol, 0.0))


def _unit_value(symbol: str, context: RiskContext) -> float:
    price = context.last_prices.get(symbol)
    if price is not None:
        return price * context.contracts.get(symbol).multiplier
    position = _position(symbol, context)
    return context.position_cost_by_symbol.get(symbol, 0.0) / position if position else 0.0


def _resting(symbol: str, side: SignalType, orders: _OpenOrders, context: RiskContext) -> tuple[float, float]:
    views = orders.get((symbol, side))
    if views is None:
        return 0.0, 0.0
    multiplier = context.contracts.get(symbol).multiplier
    return sum(view.remaining_quantity for view in views), sum(view.notional for view in views) * multiplier
