import logging

from ...core.types import SignalType
from ..types import OrderDraft, RiskContext, RiskRule

logger = logging.getLogger(__name__)


class PriceCollar(RiskRule):
    """Drop a buy limited more than ``max_deviation`` above the last price, or a sell that far below it."""

    def __init__(self, *, max_deviation: float) -> None:
        if max_deviation <= 0.0:
            raise ValueError("max_deviation must be > 0")
        self.max_deviation = float(max_deviation)

    def apply(self, draft: OrderDraft, context: RiskContext) -> bool:
        last = context.last_prices.get(draft.symbol)
        if draft.limit_price is None or last is None or last <= 0.0:
            return True
        through = draft.limit_price / last - 1.0
        if draft.side is SignalType.SELL:
            through = -through
        if through <= self.max_deviation:
            return True
        logger.warning(
            "PriceCollar blocked %s %s at %.6g: %.1f%% through the last price %.6g",
            draft.side.value, draft.symbol, draft.limit_price, through * 100.0, last,
        )
        return False
