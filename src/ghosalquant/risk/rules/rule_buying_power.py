import logging

from ...core import metadata_keys
from ...core.types import SignalType
from ..buying_power import affordable_quantity
from ..sizing import current_equity
from ..types import OrderDraft, RiskContext, RiskRule

logger = logging.getLogger(__name__)

_QTY_EPS = 1e-8


class BuyingPower(RiskRule):
    """
    Trim an order to what the account can carry, keeping ``buffer`` of equity back for fees. A
    strategy that knows its all-in unit cost sets ``RISK_UNIT_COST``.
    """

    def __init__(self, *, buffer: float = 0.0) -> None:
        if not 0.0 <= buffer < 1.0:
            raise ValueError("buffer must be in [0, 1)")
        self.buffer = float(buffer)

    def apply(self, draft: OrderDraft, context: RiskContext) -> bool:
        price = draft.price if draft.limit_price is None else draft.limit_price
        if draft.quantity is None or price <= 0.0 or context.cash is None:
            return True
        if draft.side is SignalType.BUY:
            price = max(price, float(draft.metadata.get(metadata_keys.RISK_UNIT_COST) or 0.0))

        reserve = self.buffer * max(0.0, current_equity(context) or 0.0)
        affordable = affordable_quantity(draft.symbol, draft.side, price, context, reserve=reserve)
        if affordable <= _QTY_EPS:
            logger.info("BuyingPower blocked %s %s: none of it is affordable", draft.side.value, draft.symbol)
            return False
        if draft.quantity > affordable:
            logger.info(
                "BuyingPower capped %s %s: %.4f -> %.4f", draft.side.value, draft.symbol, draft.quantity, affordable
            )
            draft.quantity = affordable
        return True
