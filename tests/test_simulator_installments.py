"""Модель неоплаченных взносов (change money-driven-delinquency, аудит К1, С4, Н5).

Бакет, DPD и дефолт следуют из денег: DPD — возраст самого старого неоплаченного взноса
на конец месяца, взнос наступает в день платежа (день выдачи, не позже 28-го) начиная с MOB 1.
Матрица задаёт целевой бакет, заёмщик платит самые старые взносы, пока возраст не попадёт в него.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from random import Random

import pytest

from credit_simulation.src import module2_simulator as m2
from credit_simulation.src.utils.settings import CollectionsSettings, NoiseSettings
from test_simulator import assert_money_conserved, col, make_ctx

ROOT = Path(__file__).resolve().parents[1]


def chain(**to):
    """Матрица «из бакета → в бакет» с вероятностью 1; по умолчанию возврат в "0"."""
    rows = {b: {"0": 1.0} for b in m2.BUCKETS}
    rows["90+"] = {"90+": 1.0}
    for frm, dst in to.items():
        rows[frm.replace("_", "-").replace("b", "")] = {dst: 1.0}
    return rows


def ictx(matrix=None, **over):
    return make_ctx(matrix, payment_model="installments", bucket_priority="fact", max_worsen_steps=1, **over)


def iloan(day=10, amount="120000", rate="12", term=12, y=2011, m=3, loan_id=1):
    return m2.LoanInput(loan_id, Decimal(amount), Decimal(rate), term, y, m, day)


def run(ctx, ln, seed=1):
    return m2.simulate_loan(ln, ctx, Random(seed))


def debt(r):
    return col(r, "overdue_principal") + col(r, "overdue_interest")


def test_due_day():
    assert (m2.due_day(5), m2.due_day(28), m2.due_day(31)) == (5, 28, 28)


def test_year_fraction_actual_days():
    o = date.toordinal
    assert m2.year_fraction(o(date(2011, 1, 1)), o(date(2012, 1, 1))) == Decimal(1)
    assert m2.year_fraction(o(date(2012, 1, 1)), o(date(2013, 1, 1))) == Decimal(1)
    expected = Decimal(15) / Decimal(365) + Decimal(14) / Decimal(366)
    assert m2.year_fraction(o(date(2011, 12, 17)), o(date(2012, 1, 15))) == expected


def test_clean_loan_first_payment_in_mob1_interest_by_days():
    rows = run(ictx(), iloan(day=15))
    assert [col(r, "MOB") for r in rows] == list(range(13))
    first = rows[0]
    assert (col(first, "interest_scheduled"), col(first, "scheduled_payment"), col(first, "actual_payment")) == (0, 0, 0)
    # 15 марта → 15 апреля: 31 день по ставке 12% годовых, база 365
    assert col(rows[1], "interest_scheduled") == pytest.approx(round(120000 * 0.12 * 31 / 365, 2), abs=0.006)
    assert col(rows[-1], "status") == "repaid" and col(rows[-1], "MOB") == 12
    assert all(col(r, "DPD_bucket") == "0" and col(r, "overdue_days") == 0 for r in rows)
    assert sum(col(r, "paid_principal") for r in rows) == pytest.approx(120000, abs=0.01)
    assert_money_conserved(rows, 120000)


def test_missed_installments_age_month_by_month_to_default():
    ctx = ictx(chain(b0="1-30", b1_30="31-60", b31_60="61-90", b61_90="90+"))
    rows = run(ctx, iloan(day=10))   # взносы 10-го числа с апреля
    assert [col(r, "DPD_bucket") for r in rows[:5]] == ["0", "1-30", "31-60", "61-90", "90+"]
    assert [col(r, "overdue_days") for r in rows[1:5]] == [20, 51, 81, 112]   # 30.04, 31.05, 30.06, 31.07 − 10.04
    assert all(debt(r) > 0 for r in rows[1:5])
    assert col(rows[4], "status") == "default"
    assert_money_conserved(rows, 120000)


def test_stay_in_1_30_keeps_one_installment_unpaid():
    rows = run(ictx(chain(b0="1-30", b1_30="1-30")), iloan(day=10))
    a = m2.annuity_payment_decimal(Decimal(120000), Decimal("0.01"), 12)
    for r in rows[1:6]:
        assert col(r, "DPD_bucket") == "1-30"
        assert debt(r) == pytest.approx(float(a), rel=0.05)   # не оплачен только текущий взнос
    assert_money_conserved(rows, 120000)


def test_cure_pays_all_arrears():
    rows = run(ictx(chain(b0="1-30", b1_30="31-60", b31_60="0")), iloan(day=10))
    assert [col(r, "DPD_bucket") for r in rows[1:4]] == ["1-30", "31-60", "0"]
    assert debt(rows[3]) == 0 and col(rows[3], "overdue_days") == 0
    assert col(rows[3], "actual_payment") > 2.5 * col(rows[3], "scheduled_payment")
    assert_money_conserved(rows, 120000)


def test_jump_stops_payments_until_61_90():
    noise = NoiseSettings(tech_delay_prob=0, tech_delay_days=(3, 7), jump_to_delinquency_prob=1.0,
                          full_early_repay_prob=0, partial_repay_prob=0, shock_multiplier=1.0)
    rows = run(ictx(chain(), noise=noise), iloan(day=10))
    assert [col(r, "DPD_bucket") for r in rows[1:5]] == ["1-30", "31-60", "61-90", "0"]
    assert all(col(r, "actual_payment") == 0 for r in rows[1:4])
    assert col(rows[1], "migration_scenario") == "jump"


@pytest.mark.parametrize("day,visible", [(27, True), (5, False)])
def test_tech_delay_visible_only_across_month_end(day, visible):
    noise = NoiseSettings(tech_delay_prob=1.0, tech_delay_days=(7, 7), jump_to_delinquency_prob=0,
                          full_early_repay_prob=0, partial_repay_prob=0)
    rows = run(ictx(noise=noise), iloan(day=day))
    r = rows[1]   # апрель: 30 − 27 = 3 < 7 — оплата после конца месяца; 30 − 5 = 25 ≥ 7 — внутри месяца
    assert col(r, "migration_scenario") == "tech_delay"
    if visible:
        assert (col(r, "DPD_bucket"), col(r, "overdue_days")) == ("1-30", 3) and debt(r) > 0
        assert col(rows[2], "DPD_bucket") in ("0", "1-30")
    else:
        assert col(r, "DPD_bucket") == "0" and debt(r) == 0
    assert_money_conserved(rows, 120000)


def test_installments_requires_fact_bucket():
    base = dict(p_cure_by_bucket={"1-30": 0.25, "31-60": 0.15, "61-90": 0.08},
                typical_cure_multiple=1.5, payment_policy_by_bucket={})
    CollectionsSettings(payment_model="installments", bucket_priority="fact", **base)
    with pytest.raises(Exception):
        CollectionsSettings(payment_model="installments", bucket_priority="max", **base)


def test_invariants_on_project_config():
    """Конфиг проекта: бакет = бакет по DPD, бакет ≠ 0 ⇒ долг, дефолт ⇒ DPD > 90, DPD ≤ возраст кредита."""
    ctx = m2.build_context(ROOT, "t")
    assert ctx.payment_model == "installments"
    rng = Random(7)
    first_defaults = 0
    for i in range(400):
        y, mo = 2010 + rng.randrange(6), 1 + rng.randrange(12)
        ln = m2.LoanInput(i, Decimal(rng.randrange(50, 1500) * 1000), Decimal("18.5"), rng.choice([12, 24, 36]),
                          y, mo, 1 + rng.randrange(28 if mo == 2 else 30))
        rows = m2.simulate_loan(ln, ctx, m2.loan_rng(42, i))
        assert_money_conserved(rows, ln.amount)
        issue = date(y, mo, ln.issue_day).toordinal()
        defaulted = False
        for r in rows:
            b, dpd = col(r, "DPD_bucket"), col(r, "overdue_days")
            assert dpd <= date.fromisoformat(col(r, "period_month")).toordinal() - issue
            if defaulted:
                continue
            assert b == m2.bucket_for_days(dpd) or col(r, "status") == "repaid"
            if b != "0":
                assert debt(r) > 0
            if col(r, "status") == "default":
                assert dpd > 90
                defaulted = True
                first_defaults += 1
    assert first_defaults > 0


# ----------------------------------------------------------------------------
# График и очерёдность (аудит У1, У2, У3)
# ----------------------------------------------------------------------------

def not_due(r):
    return col(r, "balance_principal") - col(r, "overdue_principal")


def test_plan_principal_does_not_depend_on_arrears():
    """У1: непросроченное тело идёт по тому же графику, что у кредита без просрочки."""
    clean = run(ictx(), iloan(day=10))
    late = run(ictx(chain(b0="1-30", b1_30="31-60", b31_60="1-30", b61_90="0")), iloan(day=10))
    for c, r in zip(clean[:12], late[:12]):
        assert not_due(r) == pytest.approx(not_due(c), abs=0.02)
    assert_money_conserved(late, 120000)


def test_interest_on_overdue_principal_is_separate():
    """У1: проценты периода = проценты на непросроченное тело + проценты на просроченное тело."""
    clean = run(ictx(), iloan(day=10))
    rows = run(ictx(chain(b0="1-30", b1_30="1-30")), iloan(day=10))
    for k in range(2, 6):
        days = (date(2011, 3 + k, 10) - date(2011, 2 + k, 10)).days
        extra = col(rows[k - 1], "overdue_principal") * 0.12 * days / 365
        assert col(rows[k], "interest_scheduled") == pytest.approx(col(clean[k], "interest_scheduled") + extra, abs=0.02)


def test_last_installment_is_not_a_balloon():
    """У1: заёмщик, всё время державший один взнос неоплаченным, платит последний взнос около A."""
    rows = run(ictx(chain(b0="1-30", b1_30="1-30")), iloan(day=10))
    a = float(m2.annuity_payment_decimal(Decimal(120000), Decimal("0.01"), 12))
    last = rows[12]
    assert col(last, "MOB") == 12
    # в MOB 12 наступает последний взнос; неоплаченным остаётся только он (≈ A, без накопленного балуна)
    assert debt(last) == pytest.approx(a, rel=0.03)


def test_payment_order_353_fz():
    """У2: погашаются старейшие взносы, внутри — сначала проценты, потом тело; текущий взнос остаётся целиком."""
    rows = run(ictx(chain(b0="1-30", b1_30="31-60", b31_60="1-30")), iloan(day=10))
    r = rows[3]   # погашены взносы MOB 1 и 2, взнос MOB 3 не оплачен
    assert col(r, "DPD_bucket") == "1-30"
    assert col(r, "overdue_interest") == pytest.approx(col(r, "interest_scheduled"), abs=0.01)
    # тело взноса MOB 3 = снижение непросроченного тела за месяц
    assert col(r, "overdue_principal") == pytest.approx(not_due(rows[2]) - not_due(r), abs=0.02)
    assert col(r, "overdue_principal") > 0
    assert_money_conserved(rows, 120000)


def test_full_early_repay_only_without_arrears():
    """У3: полное досрочное погашение — только у кредита без просроченного долга на начало месяца."""
    noise = NoiseSettings(tech_delay_prob=0, tech_delay_days=(3, 7), jump_to_delinquency_prob=0,
                          full_early_repay_prob=0.3, partial_repay_prob=0)
    ctx = ictx(chain(b0="1-30", b1_30="31-60", b31_60="61-90", b61_90="0"), noise=noise)
    early = 0
    for seed in range(200):
        rows = run(ctx, iloan(day=10, loan_id=seed), seed=seed)
        for prev, r in zip(rows, rows[1:]):
            if col(r, "migration_scenario") == "early_repay":
                early += 1
                assert debt(prev) == 0 and col(prev, "DPD_bucket") == "0"
    assert early > 50
