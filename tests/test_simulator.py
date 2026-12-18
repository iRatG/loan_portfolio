"""Поведение модуля 2 (спека loan-lifecycle-simulation) на детерминированных кредитах."""
from __future__ import annotations

from decimal import Decimal
from random import Random

import pytest

from credit_simulation.src import module2_simulator as m2
from credit_simulation.src.utils.settings import NoiseSettings, RecoverySettings

COLS = {c: i for i, c in enumerate(m2.FACT_COLUMNS)}
PAY_ALL = (Decimal(1),) * 4
PAY_NONE = (Decimal(0),) * 4


def col(row, name):
    return row[COLS[name]]


def make_ctx(matrix=None, policy=None, **over) -> m2.SimContext:
    """Контекст без случайности: вероятности 0/1, постоянные драйверы."""
    rows = matrix or {b: {b if b == "90+" else "0": 1.0} for b in m2.BUCKETS}
    pol = {b: PAY_ALL for b in m2.BUCKETS}
    pol["90+"] = PAY_NONE
    pol.update(policy or {})
    drivers = {(y, m): m2.MonthDrivers(8.0, 94.0, 1.0, 1.0) for y in range(2009, 2030) for m in range(1, 13)}
    params = dict(
        bucket_priority="max",
        dpd_mode="age_oldest",
        escalation_after=0,
        p_cure={},
        cure_multiple=Decimal("1.5"),
        crisis_multiplier=1.0,
        policy=pol,
        gamma_macro=0.0,
        migration={2011: rows},
        drivers=drivers,
        noise=NoiseSettings(tech_delay_prob=0, tech_delay_days=(3, 7), jump_to_delinquency_prob=0,
                            full_early_repay_prob=0, partial_repay_prob=0),
        recovery=RecoverySettings(write_off_after_months=3, monthly_recovery_curve=[0.1, 0.05, 0.05],
                                  noise_range=(1.0, 1.0)),
        batch_id="test",
        max_worsen_steps=0,
    )
    params.update(over)
    return m2.SimContext(**params)


def loan(amount="120000", rate="12", term=12, y=2011, m=3, loan_id=1) -> m2.LoanInput:
    return m2.LoanInput(loan_id, Decimal(amount), Decimal(rate), term, y, m)


def run(ctx, ln=None, seed=1):
    return m2.simulate_loan(ln or loan(), ctx, Random(seed))


def assert_money_conserved(rows, amount):
    prev = float(amount)
    for r in rows:
        bal = col(r, "balance_principal")
        assert prev - bal == pytest.approx(col(r, "paid_principal") + col(r, "write_off_principal"), abs=0.011)
        assert col(r, "actual_payment") == pytest.approx(col(r, "paid_principal") + col(r, "paid_interest"), abs=0.011)
        prev = bal


# ----------------------------------------------------------------------------
# Аннуитет и плановая фаза
# ----------------------------------------------------------------------------

def test_annuity_decimal_classic():
    a = m2.annuity_payment_decimal(Decimal("100000"), Decimal("0.01"), 12)
    assert a == Decimal("8884.88")


def test_loan_without_delinquency_ends_repaid():
    rows = run(make_ctx())
    assert [col(r, "MOB") for r in rows] == list(range(12))
    assert col(rows[-1], "status") == "repaid"
    assert col(rows[-1], "balance_principal") == 0
    assert all(col(r, "status") == "active" for r in rows[:-1])
    assert all(col(r, "DPD_bucket") == "0" for r in rows)
    assert sum(col(r, "paid_principal") for r in rows) == pytest.approx(120000, abs=0.01)
    assert_money_conserved(rows, 120000)


def test_period_month_is_end_of_month():
    rows = run(make_ctx(), loan(y=2012, m=2))
    assert col(rows[0], "period_month") == "2012-02-29"


# ----------------------------------------------------------------------------
# Возраст просрочки, бакеты, дефолт
# ----------------------------------------------------------------------------

def test_no_payment_leads_to_default():
    matrix = {b: {"1-30": 1.0} for b in m2.BUCKETS}
    matrix["90+"] = {"90+": 1.0}
    ctx = make_ctx(matrix, {"1-30": PAY_NONE}, bucket_priority="fact")
    rows = run(ctx)
    statuses = [col(r, "status") for r in rows]
    first_default = statuses.index("default")
    assert col(rows[first_default], "DPD_bucket") == "90+"
    assert col(rows[first_default], "overdue_days") > 90
    assert first_default <= 3


def test_fifo_age_resets_when_old_debt_paid():
    # Март: не платит ничего. Апрель: гасит всю просрочку, но не текущее тело.
    matrix = {"0": {"1-30": 1.0}, "1-30": {"61-90": 1.0}, "31-60": {"61-90": 1.0},
              "61-90": {"61-90": 1.0}, "90+": {"90+": 1.0}}
    policy = {"1-30": PAY_NONE, "61-90": (Decimal(1), Decimal(1), Decimal(1), Decimal(0))}
    ctx = make_ctx(matrix, policy, bucket_priority="fact")
    rows = run(ctx, loan(y=2011, m=3))
    assert col(rows[0], "overdue_days") == 31          # март
    assert col(rows[1], "overdue_days") == 30          # апрель: старый долг погашен, возраст — дни апреля
    assert col(rows[1], "DPD_bucket") == "1-30"


def test_priority_max_raises_days_to_bucket_floor():
    matrix = {b: {"31-60": 1.0} for b in m2.BUCKETS}
    matrix["90+"] = {"90+": 1.0}
    ctx = make_ctx(matrix, {"31-60": PAY_ALL})  # платит всё, но intent 31-60
    rows = run(ctx)
    assert col(rows[0], "DPD_bucket") == "31-60"
    assert col(rows[0], "overdue_days") == 31


def test_cap_to_bucket_limits_days():
    matrix = {b: {"1-30": 1.0} for b in m2.BUCKETS}
    matrix["90+"] = {"90+": 1.0}
    ctx = make_ctx(matrix, {"1-30": PAY_NONE}, bucket_priority="intent", dpd_mode="cap_to_bucket")
    rows = run(ctx)
    assert all(col(r, "DPD_bucket") == "1-30" for r in rows[:5])
    assert all(col(r, "overdue_days") <= 30 for r in rows[:5])


def test_escalation_after_n_months():
    matrix = {b: {"1-30": 1.0} for b in m2.BUCKETS}
    matrix["90+"] = {"90+": 1.0}
    policy = {"1-30": (Decimal(1), Decimal(1), Decimal(0), Decimal(0))}  # проценты платит, тело нет
    ctx = make_ctx(matrix, policy, bucket_priority="intent", dpd_mode="cap_to_bucket", escalation_after=3)
    rows = run(ctx)
    assert [col(r, "DPD_bucket") for r in rows[:3]] == ["1-30", "1-30", "61-90"]


# ----------------------------------------------------------------------------
# Cure, досрочные погашения, шум
# ----------------------------------------------------------------------------

def test_cure_reduces_balance_and_is_capped():
    matrix = {b: {"1-30": 1.0} for b in m2.BUCKETS}
    matrix["90+"] = {"90+": 1.0}
    ctx = make_ctx(matrix, {"1-30": PAY_NONE}, p_cure={"1-30": 1.0})
    rows = run(ctx)
    r0 = rows[0]
    # просрочка месяца закрыта сверхплатежом, сверхплатёж = просрочка (меньше 1.5 аннуитета)
    assert col(r0, "overdue_principal") == 0 and col(r0, "overdue_interest") == 0
    assert col(r0, "actual_payment") == pytest.approx(col(r0, "scheduled_payment"), abs=0.01)
    assert_money_conserved(rows, 120000)


def test_no_cure_in_90plus():
    """Аудит У4: cure применяется только к intent-бакетам 1-30…61-90; в 90+ сверхплатёж не начисляется."""
    matrix = {b: {"90+": 1.0} for b in m2.BUCKETS}
    ctx = make_ctx(matrix, {b: PAY_NONE for b in m2.BUCKETS},
                   p_cure={"1-30": 1.0, "31-60": 1.0, "61-90": 1.0})
    rows = run(ctx)
    r0 = rows[0]
    assert col(r0, "status") == "default"
    assert col(r0, "actual_payment") == 0
    assert_money_conserved(rows, 120000)


def test_full_early_repay():
    noise = NoiseSettings(tech_delay_prob=0, tech_delay_days=(3, 7), jump_to_delinquency_prob=0,
                          full_early_repay_prob=1.0, partial_repay_prob=0)
    rows = run(make_ctx(noise=noise))
    assert len(rows) == 1
    r = rows[0]
    assert col(r, "status") == "repaid" and col(r, "migration_scenario") == "early_repay"
    assert col(r, "actual_payment") == pytest.approx(120000 + 1200, abs=0.01)
    assert_money_conserved(rows, 120000)


def test_tech_delay_keeps_borrower_in_zero():
    noise = NoiseSettings(tech_delay_prob=1.0, tech_delay_days=(5, 5), jump_to_delinquency_prob=0,
                          full_early_repay_prob=0, partial_repay_prob=0)
    rows = run(make_ctx(noise=noise))
    r0, r1 = rows[0], rows[1]
    assert col(r0, "migration_scenario") == "tech_delay"
    assert col(r0, "actual_payment") == 0
    assert col(r0, "overdue_days") == 5 and col(r0, "DPD_bucket") == "1-30"
    assert col(r1, "DPD_bucket") == "0" and col(r1, "migration_scenario") == "base"


def test_jump_to_heavy_delinquency():
    noise = NoiseSettings(tech_delay_prob=0, tech_delay_days=(3, 7), jump_to_delinquency_prob=1.0,
                          full_early_repay_prob=0, partial_repay_prob=0)
    rows = run(make_ctx(noise=noise))
    assert col(rows[0], "migration_scenario") == "jump"
    assert col(rows[0], "DPD_bucket") == "61-90"


def test_partial_repay_shortens_term():
    noise = NoiseSettings(tech_delay_prob=0, tech_delay_days=(3, 7), jump_to_delinquency_prob=0,
                          full_early_repay_prob=0, partial_repay_prob=1.0, partial_repay_share=(0.2, 0.2))
    rows = run(make_ctx(noise=noise))
    assert len(rows) < 12
    assert col(rows[0], "migration_scenario") == "partial_repay"
    assert col(rows[1], "scheduled_payment") == col(rows[0], "scheduled_payment")
    assert col(rows[-1], "status") == "repaid"
    assert_money_conserved(rows, 120000)


# ----------------------------------------------------------------------------
# После срока, взыскание, списание
# ----------------------------------------------------------------------------

def test_post_maturity_then_repaid():
    matrix = {"0": {"1-30": 1.0}, "1-30": {"0": 1.0}, "31-60": {"0": 1.0}, "61-90": {"0": 1.0}, "90+": {"90+": 1.0}}
    ctx = make_ctx(matrix, {"1-30": (Decimal(1), Decimal(1), Decimal(1), Decimal(0))})
    rows = run(ctx, loan(term=1))
    assert len(rows) == 2
    assert col(rows[1], "migration_scenario") == "post_maturity"
    assert col(rows[1], "scheduled_payment") == 0
    assert col(rows[1], "status") == "repaid"
    assert_money_conserved(rows, 120000)


def test_recovery_and_write_off():
    matrix = {b: {"90+": 1.0} for b in m2.BUCKETS}
    rows = run(make_ctx(matrix, {"90+": PAY_NONE}))
    statuses = [col(r, "status") for r in rows]
    assert statuses == ["default", "default", "default", "written_off"]
    ead = col(rows[0], "balance_principal") + col(rows[0], "overdue_interest")
    assert ead == pytest.approx(120000 + 1200, abs=0.01)
    assert col(rows[1], "recovery_amount") == pytest.approx(ead * 0.10, abs=0.01)
    assert col(rows[1], "interest_scheduled") == 0
    last = rows[-1]
    assert col(last, "migration_scenario") == "write_off"
    assert col(last, "balance_principal") == 0
    assert col(last, "write_off_principal") + col(last, "write_off_interest") == pytest.approx(ead * 0.80, abs=0.05)
    assert all(col(r, "DPD_bucket") == "90+" for r in rows)
    assert_money_conserved(rows, 120000)


# ----------------------------------------------------------------------------
# Миграции
# ----------------------------------------------------------------------------

def test_worsen_multiplier_only_on_worse_buckets():
    row = {"0": 0.3, "1-30": 0.4, "31-60": 0.2, "61-90": 0.1}
    ctx = make_ctx({**{b: {"0": 1.0} for b in m2.BUCKETS}, "31-60": row}, crisis_multiplier=1.3)
    probs = ctx.migration_probs(2014, "31-60", m2.MonthDrivers(8.0, 94.0, 1.0, 1.0))
    assert probs["0"] == 0.3 and probs["1-30"] == 0.4 and probs["31-60"] == 0.2
    assert probs["61-90"] == pytest.approx(0.13)


def test_max_worsen_steps_moves_weight():
    ctx = make_ctx({**{b: {"0": 1.0} for b in m2.BUCKETS}, "0": {"0": 0.97, "1-30": 0.02, "31-60": 0.01}},
                   max_worsen_steps=1)
    probs = ctx.migration_probs(2011, "0", m2.MonthDrivers(8.0, 94.0, 1.0, 1.0))
    assert "31-60" not in probs
    assert probs["1-30"] == pytest.approx(0.03)


def test_macro_and_season_raise_worsening():
    ctx = make_ctx(gamma_macro=0.05)
    calm = ctx.worsen_multiplier(2012, m2.MonthDrivers(8.0, 94.0, 1.0, 1.0))
    shock = ctx.worsen_multiplier(2012, m2.MonthDrivers(17.0, 94.0, 0.85, 1.15))
    assert calm == pytest.approx(1.0)
    assert shock == pytest.approx((1 + 7 / 50) * (1 + 0.075) * 1.15)


def test_nearest_matrix_year():
    ctx = make_ctx(migration={2010: {"0": {"0": 1.0}}, 2015: {"0": {"1-30": 1.0}}})
    assert ctx.matrix_year(2017) is ctx.migration[2015]
    assert ctx.matrix_year(2012) is ctx.migration[2010]
    assert ctx.matrix_year(2013) is ctx.migration[2015]


def test_loan_rng_independent_of_order():
    ctx = m2.build_context(m2.get_project_root(), "t")
    ln = loan(loan_id=7)
    assert m2.simulate_loan(ln, ctx, m2.loan_rng(42, 7)) == m2.simulate_loan(ln, ctx, m2.loan_rng(42, 7))


# ----------------------------------------------------------------------------
# Взыскание зависит от макро (аудит У5)
# ----------------------------------------------------------------------------

def stressed_drivers(rate=8.0, macro_index=1.0):
    return {(y, m): m2.MonthDrivers(rate, 94.0, macro_index, 1.0) for y in range(2009, 2030) for m in range(1, 13)}


def test_macro_stress_index():
    ctx = make_ctx(gamma_macro=0.05)
    assert ctx.macro_stress(m2.MonthDrivers(8.0, 94.0, 1.0, 1.0)) == pytest.approx(1.0)
    # ставка 15% → +10%; индекс 0.9 → +5% при γ = 0.05
    assert ctx.macro_stress(m2.MonthDrivers(15.0, 94.0, 0.9, 1.0)) == pytest.approx(1.1 * 1.05)
    # множитель ухудшения = стресс × сезонность × кризис
    drv = m2.MonthDrivers(15.0, 94.0, 0.9, 1.3)
    assert ctx.worsen_multiplier(2012, drv) == pytest.approx(1.1 * 1.05 * 1.3)


def test_recovery_multiplier_from_macro_stress():
    rec = RecoverySettings(write_off_after_months=3, monthly_recovery_curve=[0.1, 0.05, 0.05],
                           noise_range=(1.0, 1.0), macro_elasticity=2.0)
    ctx = make_ctx(gamma_macro=0.05, recovery=rec)
    assert ctx.recovery_multiplier(m2.MonthDrivers(8.0, 94.0, 1.0, 1.0)) == pytest.approx(1.0)
    assert ctx.recovery_multiplier(m2.MonthDrivers(15.0, 94.0, 1.0, 1.0)) == pytest.approx(1.1 ** -2)
    # эластичность 0 — взыскание от макро не зависит (прежнее поведение)
    assert make_ctx(gamma_macro=0.05).recovery_multiplier(m2.MonthDrivers(15.0, 94.0, 0.9, 1.0)) == 1.0


@pytest.mark.parametrize("payment_model", ["policy", "installments"])
def test_recovery_lower_under_macro_stress(payment_model):
    matrix = {b: {"90+": 1.0} for b in m2.BUCKETS}
    rec = RecoverySettings(write_off_after_months=3, monthly_recovery_curve=[0.1, 0.05, 0.05],
                           noise_range=(1.0, 1.0), macro_elasticity=2.0)
    calm = run(make_ctx(matrix, {"90+": PAY_NONE}, recovery=rec, payment_model=payment_model))
    crisis = run(make_ctx(matrix, {"90+": PAY_NONE}, recovery=rec, payment_model=payment_model,
                          drivers=stressed_drivers(rate=15.0)))
    first_default = next(i for i, r in enumerate(calm) if col(r, "status") == "default")
    i = first_default + 1
    ead_calm = col(calm[first_default], "balance_principal") + col(calm[first_default], "overdue_interest")
    ead_crisis = col(crisis[first_default], "balance_principal") + col(crisis[first_default], "overdue_interest")
    assert col(calm[i], "recovery_amount") == pytest.approx(ead_calm * 0.10, abs=0.01)
    assert col(crisis[i], "recovery_amount") == pytest.approx(ead_crisis * 0.10 / 1.21, abs=0.01)
    assert_money_conserved(crisis, 120000)
