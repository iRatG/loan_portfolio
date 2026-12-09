"""Ставка ЦБ в macro_reference.json: точки изменения с cbr.ru и помесячное среднее по дням."""
from __future__ import annotations

import json
from datetime import date

import pytest

from credit_simulation.src.generators.macro_calculator import (
    MacroParams,
    load_monthly_macro,
    monthly_average_rate,
    rate_changes,
)
from credit_simulation.src.utils.config_loader import get_project_root

REF = get_project_root() / "credit_simulation" / "config" / "macro_reference.json"


def test_month_average_weights_days():
    changes = [(date(2014, 11, 5), 9.5), (date(2014, 12, 12), 10.5), (date(2014, 12, 16), 17.0)]
    got = monthly_average_rate(changes, 2014, 2014, start_month=12)
    # 11 дней по 9.5, 4 дня по 10.5, 16 дней по 17.0
    assert got["2014-12-01"] == pytest.approx((11 * 9.5 + 4 * 10.5 + 16 * 17.0) / 31)


def test_month_without_changes_keeps_previous_value():
    got = monthly_average_rate([(date(2013, 9, 16), 5.5)], 2013, 2014, start_month=10)
    assert got["2014-01-01"] == pytest.approx(5.5)


def test_month_before_first_change_is_an_error():
    with pytest.raises(ValueError):
        monthly_average_rate([(date(2010, 2, 24), 5.75)], 2010, 2010)


def test_reference_matches_cbr_history():
    m = load_monthly_macro(REF, 2010, 2021)
    rate = {k: v.rate_cbr for k, v in m.items()}
    assert rate["2010-01-01"] == pytest.approx(6.0)  # репо 1 нед. с 28.12.2009
    assert rate["2013-10-01"] == pytest.approx(5.5)  # ключевая ставка с 16.09.2013
    assert rate["2014-01-01"] == pytest.approx(5.5)
    assert rate["2014-12-01"] == pytest.approx((11 * 9.5 + 4 * 10.5 + 16 * 17.0) / 31)
    assert rate["2015-01-01"] == pytest.approx(17.0)
    assert rate["2016-07-01"] == pytest.approx(10.5)
    assert rate["2020-07-01"] == pytest.approx((26 * 4.5 + 5 * 4.25) / 31)


def test_rate_after_2015_is_not_frozen():
    m = load_monthly_macro(REF, 2010, 2021)
    after = {round(v.rate_cbr, 4) for k, v in m.items() if k >= "2016-01-01"}
    assert len(after) > 10


def test_months_after_observations_follow_explicit_scenario():
    raw = json.loads(REF.read_text(encoding="utf-8"))
    scenario = [c for c in raw["rate_cbr"]["changes"] if c["kind"] == "scenario"]
    assert scenario, "сценарий после последнего наблюдения задан явно"
    m = load_monthly_macro(REF, 2010, 2035)
    assert m["2030-06-01"].rate_cbr == pytest.approx(scenario[-1]["value"])


def test_reference_changes_are_sourced_and_sorted():
    raw = json.loads(REF.read_text(encoding="utf-8"))
    block = raw["rate_cbr"]
    assert all(s["url"].startswith("https://www.cbr.ru/") for s in block["sources"])
    kinds = {c["kind"] for c in block["changes"]}
    assert kinds <= {"repo_1w_min", "key_rate", "scenario"}
    dates = [d for d, _ in rate_changes(raw)]
    assert dates == sorted(dates)


def test_other_fields_keep_annual_anchors():
    m = load_monthly_macro(REF, 2010, 2015)
    assert isinstance(m["2012-01-01"], MacroParams)
    assert m["2012-01-01"].employment_rate == pytest.approx(94.5)
    assert m["2011-07-01"].employment_rate == pytest.approx(94.0)  # линейно между январями
    assert m["2015-01-01"].macro_index == pytest.approx(0.90)
    assert len(m) == 72
