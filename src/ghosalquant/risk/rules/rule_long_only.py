import logging

from ...core.types import SignalType
from ..types import OrderDraft, RiskContext, RiskRule

logger = logging.getLogger(__name__)

_QTY_EPS = 1e-8


class LongOnly(RiskRule):
    """Trim a sell to the part of the position no resting sell offers, so sells cannot open a short."""

    def apply(self, draft: OrderDraft, context: RiskContext) -> bool:
        if draft.side is not SignalType.SELL or draft.quantity is None:
            return True
        offered = sum(
            view.remaining_quantity
            for view in context.open_orders
            if view.symbol == draft.symbol and view.side is SignalType.SELL
        )
        available = float(context.open_qty_by_symbol.get(draft.symbol, 0.0)) - offered
        if available <= _QTY_EPS:
            logger.info("LongOnly blocked SELL %s: the whole position is already offered", draft.symbol)
            return False
        draft.quantity = min(float(draft.quantity), available)
        return True
