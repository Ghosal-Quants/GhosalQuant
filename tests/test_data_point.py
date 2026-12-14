import copy
import pickle
from datetime import datetime, timezone

import pytest

from ghosalquant.core.types import DataPoint

T0 = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def _point(**changes) -> DataPoint:
    fields = dict(time_stamp=T0, symbol="ACME", dataset="firm_balances", values={"balance": 1250.5, "firm_id": 7})
    fields.update(changes)
    return DataPoint(**fields)


def test_a_data_point_keeps_its_values_read_only_and_compares_by_content():
    source = {"balance": 1250.5, "firm_id": 7}
    point = _point(values=source)
    source["balance"] = 0.0

    assert point.values["balance"] == 1250.5
    with pytest.raises(TypeError):
        point.values["balance"] = 1.0
    assert point == _point()
    assert point != _point(values={"balance": 1.0, "firm_id": 7})


def test_a_data_point_takes_every_scalar_and_none():
    values = {"name": "Acme", "count": 3, "ratio": 0.5, "open": True, "missing": None}

    assert dict(_point(values=values).values) == values


@pytest.mark.parametrize(
    "changes, error",
    [
        (dict(time_stamp="2026-12-14"), TypeError),
        (dict(symbol=""), ValueError),
        (dict(symbol=3), TypeError),
        (dict(dataset=""), ValueError),
        (dict(dataset="firm balances"), ValueError),
        (dict(dataset="../firms"), ValueError),
        (dict(values=[("balance", 1.0)]), TypeError),
        (dict(values={"": 1.0}), ValueError),
        (dict(values={1: 1.0}), TypeError),
        (dict(values={"balance": [1.0]}), TypeError),
        (dict(values={"balance": {"amount": 1.0}}), TypeError),
        (dict(values={"balance": float("nan")}), ValueError),
        (dict(values={"balance": float("-inf")}), ValueError),
    ],
)
def test_a_data_point_rejects_bad_input(changes, error):
    with pytest.raises(error):
        _point(**changes)


def test_a_data_point_survives_pickle_and_deepcopy():
    point = _point()

    assert pickle.loads(pickle.dumps(point)) == point
    assert copy.deepcopy(point) == point
