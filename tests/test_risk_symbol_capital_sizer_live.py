from collections.abc import Mapping
from datetime import datetime, timezone

from ghosalquant.core.types import SignalType
from ghosalquant.risk import RiskContext
from ghosalquant.risk.rules.rule_symbol_capital_sizer import SymbolCapitalFractionSizer
from ghosalquant.risk.types import OrderDraft


class _Fractions(Mapping):
    def __init__(self, fractions: dict[str, float]) -> None:
        self.fractions = fractions

    def __getitem__(self, symbol: str) -> float:
        return self.fractions[symbol]

    def __iter__(self):
        return iter(self.fractions)

    def __len__(self) -> int:
        return len(self.fractions)


def test_a_live_mapping_of_fractions_is_read_at_each_order() -> None:
    fractions = {"AAA": 0.1}
    sizer = SymbolCapitalFractionSizer(
        capital=1000.0, max_notional_fraction_by_symbol=_Fractions(fractions), scale_by_confidence=False
    )
    fractions["BBB"] = 0.2
    draft = OrderDraft(datetime(2026, 1, 5, tzinfo=timezone.utc), "BBB", SignalType.BUY, None, 10.0)
    assert sizer.apply(draft, RiskContext())
    assert draft.quantity == 20.0
