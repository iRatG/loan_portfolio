"""Валидация конфигурации, определения метрик, модуль 1 и сквозной прогон на временной базе."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from random import Random

import pandas as pd
import pydantic
import pytest
import toml
from sqlalchemy import text

from credit_simulation.src import analysis_risk_module2 as an
from credit_simulation.src import module2_simulator as m2
from credit_simulation.src.database.connection import get_engine, run_ddl_sqlite
from credit_simulation.src.database.models import delete_batch
from credit_simulation.src.generators.loan_generator import (
    LoanParamsCfg, calculate_interest_rate, calculate_monthly_issuance, generate_loans_for_month, save_loans_to_db)
from credit_simulation.src.generators.macro_calculator import MacroParams, SeasonalParams
from credit_simulation.src.utils.config_loader import get_project_root
from credit_simulation.src.utils.settings import AppSettings, RecoverySettings, load_migration_matrix
from credit_simulation.src.validation import check_fact_integrity

ROOT = get_project_root(Path(__file__).resolve())
CFG = ROOT / "credit_simulation" / "config"


# ----------------------------------------------------------------------------
# Валидация конфигурации и справочников
# ----------------------------------------------------------------------------

def base_cfg() -> dict:
    return toml.load(CFG / "config.toml")


def test_real_config_is_valid():
    AppSettings(**base_cfg())
    load_migration_matrix(CFG / "migration_matrix.json")


def test_typo_in_bucket_priority_rejected():
    cfg = base_cfg()
    cfg["collections"]["bucket_priority"] = "maks"
    with pytest.raises(pydantic.ValidationError, match="bucket_priority"):
        AppSettings(**cfg)


def test_policy_share_above_one_rejected():
    cfg = base_cfg()
    cfg["collections"]["payment_policy_by_bucket"]["1-30"] = [1.0, 1.5, 0.0, 0.0]
    with pytest.raises(pydantic.ValidationError, match="1-30"):
        AppSettings(**cfg)


def test_cure_90plus_key_rejected():
    """Аудит У4: cure в 90+ не предотвращает дефолт, ключ отклоняется."""
    cfg = base_cfg()
    cfg["collections"]["p_cure_by_bucket"]["90+"] = 0.04
    with pytest.raises(pydantic.ValidationError, match="p_cure_by_bucket"):
        AppSettings(**cfg)


def test_recovery_curve_length_checked():
    with pytest.raises(pydantic.ValidationError, match="длина"):
        RecoverySettings(write_off_after_months=24, monthly_recovery_curve=[0.03] * 12)


def test_matrix_rows_must_sum_to_one(tmp_path):
    p = tmp_path / "m.json"
    p.write_text(json.dumps({"yearly": {"2011": {"0": {"0": 0.9, "1-30": 0.05}}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="в сумме 1"):
        load_migration_matrix(p)


# ----------------------------------------------------------------------------
# Метрики
# ----------------------------------------------------------------------------

def facts_frame(rows):
    df = pd.DataFrame(rows, columns=["loan_id", "period_month", "DPD_bucket", "status"])
    df["period_month"] = pd.to_datetime(df["period_month"])
    return df


def test_cure_rate_denominator_is_previous_delinquency():
    rows = []
    for i in range(4):  # 4 кредита в просрочке в январе, 2 вылечились в феврале
        rows.append((i, "2013-01-01", "1-30", "active"))
        rows.append((i, "2013-02-01", "0" if i < 2 else "31-60", "active"))
    for i in range(4, 20):  # 16 кредитов без просрочки — не влияют на cure rate
        rows += [(i, "2013-01-01", "0", "active"), (i, "2013-02-01", "0", "active")]
    cure = an.compute_cure_rates(facts_frame(rows))
    feb = cure[cure["period_month"] == "2013-02-01"].iloc[0]
    assert feb["delinquent_prev"] == 4 and feb["cure_rate"] == 0.5


def test_default_rate_counts_only_first_default():
    rows = []
    for i in range(10):
        rows.append((i, "2013-03-01", "0", "active"))
        rows.append((i, "2013-04-01", "90+" if i == 0 else "0", "default" if i == 0 else "active"))
    rows.append((0, "2013-05-01", "90+", "default"))  # взыскание: не новый дефолт
    for i in range(1, 10):
        rows.append((i, "2013-05-01", "0", "active"))
    dr = an.compute_default_rate(facts_frame(rows)).set_index("period_month")["default_rate"]
    assert dr[pd.Timestamp("2013-04-01")] == pytest.approx(0.1)
    assert dr[pd.Timestamp("2013-05-01")] == 0.0


def test_vintage_pd_uses_issue_cohort_and_first_12_months():
    issues = pd.DataFrame({"loan_id": [1, 2, 3, 4],
                           "cohort_month": pd.to_datetime(["2013-03-01"] * 4)})
    facts = pd.DataFrame({"loan_id": [1, 2, 3], "MOB": [5, 11, 12], "status": ["default"] * 3})
    v = an.compute_vintage_pd(facts, issues)
    assert v.iloc[0]["vintage_pd_12m"] == 0.5  # MOB 5 и 11 — да, MOB 12 — уже 13-й месяц


def test_payment_discipline_ignores_early_repay():
    df = pd.DataFrame({
        "period_month": pd.to_datetime(["2013-05-01"] * 3),
        "scheduled_payment": [10000.0, 10000.0, 0.0],
        "actual_payment": [10000.0, 300000.0, 5000.0],  # обычный, досрочный, взыскание
        "interest_scheduled": [0.0] * 3, "overdue_interest": [0.0] * 3, "overdue_principal": [0.0] * 3,
    })
    pay = an.compute_payment_ratios(df).iloc[0]
    assert pay["actual_vs_scheduled"] == 1.0
    assert pay["actual_sum"] == 315000.0


def test_par_and_stage():
    df = pd.DataFrame({
        "period_month": pd.to_datetime(["2014-12-01"] * 3),
        "overdue_days": [0, 45, 120],
        "balance_principal": [900.0, 70.0, 30.0],
    })
    par, stage = an.compute_par_and_stage(df)
    assert par.iloc[0]["par30"] == pytest.approx(0.10)
    assert par.iloc[0]["par90"] == pytest.approx(0.03)
    assert stage.iloc[0][["stage1", "stage2", "stage3"]].tolist() == pytest.approx([0.90, 0.07, 0.03])


# ----------------------------------------------------------------------------
# Модуль 1
# ----------------------------------------------------------------------------

def test_issuance_uses_alpha_from_config():
    macro = MacroParams(rate_cbr=17.0, employment_rate=94.0, unemployment_rate=6.0, macro_index=1.0)
    season = SeasonalParams(1.0, 1.0, None)
    low = calculate_monthly_issuance(1000, macro, season, Random(1), alpha_rate=0.08, beta_employment=0.12)
    high = calculate_monthly_issuance(1000, macro, season, Random(1), alpha_rate=0.16, beta_employment=0.12)
    assert high < low


class ZeroNoise(Random):
    def normalvariate(self, mu=0.0, sigma=1.0):
        return mu


def test_interest_rate_uses_margin_from_config():
    macro = MacroParams(5.5, 94.0, 6.0, 1.0)
    assert calculate_interest_rate(macro, ZeroNoise(1), margin=0.08) == pytest.approx(0.135)
    cfg = toml.load(ROOT / "credit_simulation" / "config" / "config.toml")
    assert AppSettings(**cfg).loan_parameters.rate_margin == pytest.approx(cfg["loan_parameters"]["rate_margin"])


def test_generated_rate_follows_cfg_margin():
    macro = MacroParams(5.5, 94.0, 6.0, 1.0)
    cfg = LoanParamsCfg(500000, 50000, 2000000, 36, 12, 60, rate_margin=0.08)
    loans = generate_loans_for_month(20, 2012, 3, macro, SeasonalParams(1.0, 1.0, None), cfg, ZeroNoise(2), "b1")
    assert {l["interest_rate"] for l in loans} == {13.5}


def make_db(tmp_path, n_months=3):
    engine = get_engine(f"sqlite:///{tmp_path / 't.db'}")
    run_ddl_sqlite(engine, ROOT)
    cfg = LoanParamsCfg(500000, 50000, 2000000, 36, 12, 60)
    macro = MacroParams(8.0, 94.0, 6.0, 1.0)
    rng = Random(3)
    for m in range(1, n_months + 1):
        loans = generate_loans_for_month(40, 2013, m, macro, SeasonalParams(1.0, 1.0, None), cfg, rng, "b1")
        save_loans_to_db(engine, loans)
    return engine


def test_delete_batch_resets_ids(tmp_path):
    engine = make_db(tmp_path, n_months=1)
    assert delete_batch(engine, "b1") == 40
    save_loans_to_db(engine, generate_loans_for_month(
        5, 2013, 1, MacroParams(8.0, 94.0, 6.0, 1.0), SeasonalParams(1.0, 1.0, None),
        LoanParamsCfg(500000, 50000, 2000000, 36, 12, 60), Random(1), "b1"))
    with engine.begin() as conn:
        assert conn.execute(text("SELECT MIN(loan_id), MAX(loan_id) FROM loan_issue")).one() == (1, 5)


# ----------------------------------------------------------------------------
# Сквозной прогон модуля 2
# ----------------------------------------------------------------------------

def test_simulate_end_to_end_integrity(tmp_path):
    engine = make_db(tmp_path)
    total = m2.simulate(engine, ROOT, workers=1)
    assert total > 0
    with engine.begin() as conn:
        issues = pd.read_sql(text("SELECT loan_id, loan_amount FROM loan_issue"), conn)
        facts = pd.read_sql(text("SELECT * FROM credit_fact_history ORDER BY loan_id, MOB"), conn)
    for check in check_fact_integrity(facts, issues):
        assert check.passed, (check.name, check.value, check.details)


def test_simulate_independent_of_workers(tmp_path):
    e1 = make_db(tmp_path)
    m2.simulate(e1, ROOT, workers=1, chunk_size=7)
    with e1.begin() as conn:
        one = conn.execute(text("SELECT * FROM credit_fact_history ORDER BY loan_id, MOB")).all()
    m2.simulate(e1, ROOT, workers=2, chunk_size=13)
    with e1.begin() as conn:
        two = conn.execute(text("SELECT * FROM credit_fact_history ORDER BY loan_id, MOB")).all()
    strip = lambda rows: [tuple(v for k, v in r._mapping.items() if k != "created_at") for r in rows]  # noqa: E731
    assert strip(one) == strip(two)


def test_integrity_check_fails_on_corrupted_facts(tmp_path):
    engine = make_db(tmp_path, n_months=1)
    m2.simulate(engine, ROOT, workers=1)
    with engine.begin() as conn:
        issues = pd.read_sql(text("SELECT loan_id, loan_amount FROM loan_issue"), conn)
        facts = pd.read_sql(text("SELECT * FROM credit_fact_history ORDER BY loan_id, MOB"), conn)
    bad = facts.copy()
    bad.loc[5, "balance_principal"] += 100.0       # деньги «потерялись»
    bad = bad.drop(index=bad.index[bad["loan_id"] == bad["loan_id"].iloc[-1]][1:2])  # разрыв MOB
    failed = {c.name for c in check_fact_integrity(bad, issues) if not c.passed}
    assert {"Сохранение денег", "MOB идут подряд с 0"} <= failed


def test_validation_on_empty_db_returns_1(tmp_path):
    from credit_simulation.src import validation
    engine = make_db(tmp_path, n_months=0)
    out = tmp_path / "report.json"
    assert validation.main(["--conn", str(engine.url), "--out", str(out)]) == 1
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["passed"] is False
    assert [c["group"] for c in report["checks"]] == ["load"]


def test_dashboard_uses_analysis_definitions(tmp_path):
    from credit_simulation.src import dashboard_app
    engine = make_db(tmp_path, n_months=2)
    m2.simulate(engine, ROOT, workers=1)
    conn = str(engine.url)
    _, _, cure, _, _, _, par, _, _, _, _ = dashboard_app.load_portfolio(conn)
    m = an.compute_all(an.load_facts(conn), an.load_issues(conn))
    pd.testing.assert_frame_equal(par.rename(columns={"pm": "period_month"}), m["par"])
    pd.testing.assert_frame_equal(cure.rename(columns={"pm": "period_month"}), m["cure_rates"])


# ----------------------------------------------------------------------------
# Согласованность бакета с деньгами (аудит К1): проверки validation
# ----------------------------------------------------------------------------

def _money_frames(**bad):
    import pandas as pd
    issues = pd.DataFrame({"loan_id": [1], "issue_date": pd.to_datetime(["2011-03-10"]),
                           "loan_amount": [100.0], "cohort_month": pd.to_datetime(["2011-03-01"])})
    facts = pd.DataFrame({
        "loan_id": [1, 1, 1, 1, 1],
        "MOB": [0, 1, 2, 3, 4],
        "period_month": pd.to_datetime(["2011-03-31", "2011-04-30", "2011-05-31", "2011-06-30", "2011-07-31"]),
        "DPD_bucket": ["0", "1-30", "31-60", "61-90", "90+"],
        "overdue_days": [0, 20, 51, 81, 112],
        "status": ["active", "active", "active", "active", "default"],
        "overdue_principal": [0.0, 5.0, 10.0, 15.0, 20.0],
        "overdue_interest": [0.0, 1.0, 2.0, 3.0, 4.0],
    })
    for col, (i, v) in bad.items():
        facts.loc[i, col] = v
    return facts, issues


def _money_check(facts, issues, name):
    from credit_simulation.src import validation
    return next(r for r in validation.check_money_consistency(facts, issues) if r.name.startswith(name))


def test_money_consistency_passes_on_consistent_history():
    from credit_simulation.src import validation
    facts, issues = _money_frames()
    assert all(r.passed for r in validation.check_money_consistency(facts, issues))


def test_money_consistency_flags_dpd_above_loan_age():
    facts, issues = _money_frames(overdue_days=(1, 25))   # 30.04 − 10.03 = 51 день — норма; 25 ≤ 51
    assert _money_check(facts, issues, "DPD не больше возраста").passed
    facts, issues = _money_frames(overdue_days=(1, 60))
    assert not _money_check(facts, issues, "DPD не больше возраста").passed


def test_money_consistency_flags_bucket_without_debt_and_early_default():
    facts, issues = _money_frames(overdue_principal=(2, 0.0), overdue_interest=(2, 0.0))
    assert not _money_check(facts, issues, "Просроченный бакет").passed
    facts, issues = _money_frames(overdue_days=(4, 90))
    assert not _money_check(facts, issues, "Дефолт только").passed


def test_validation_money_and_reserve_identity_on_simulated_db(sim_db):
    """Сгенерированная база: проверки денег проходят, Σ provision charge = Σ списаний за всю жизнь портфеля."""
    from sqlalchemy import create_engine
    from credit_simulation.src import ncl, validation
    engine = create_engine(f"sqlite:///{sim_db}")
    money = validation.check_money_consistency(validation.load_facts(engine), validation.load_issues(engine))
    assert all(r.passed for r in money), [(r.name, r.value) for r in money if not r.passed]
    res = validation.check_ncl(ncl.load_facts(engine))
    ident = next(r for r in res if r.name.startswith("Σ provision charge"))
    assert ident.passed, ident.value


def test_recovery_macro_elasticity_validated():
    from pydantic import ValidationError
    ok = RecoverySettings(write_off_after_months=2, monthly_recovery_curve=[0.1, 0.1])
    assert ok.macro_elasticity == 0.0
    with pytest.raises(ValidationError):
        RecoverySettings(write_off_after_months=2, monthly_recovery_curve=[0.1, 0.1], macro_elasticity=-1.0)


def test_recovery_reference_has_macro_elasticity():
    from credit_simulation.src.utils.settings import load_recovery
    rec = load_recovery(ROOT / "credit_simulation" / "config" / "recovery_reference.json")
    assert rec.macro_elasticity > 0


def _recovery_facts(rates_by_year):
    """Кредит на каждый (год, доля): дефолт в марте с EAD 1000, взыскание долей, списание остатка."""
    rows = []
    for loan_id, (year, rr) in enumerate(rates_by_year, start=1):
        rows.append(dict(loan_id=loan_id, period_month=pd.Timestamp(f"{year}-02-28"), MOB=1, DPD_bucket="61-90",
                         status="active", balance_principal=1000.0, overdue_interest=0.0, recovery_amount=0.0))
        rows.append(dict(loan_id=loan_id, period_month=pd.Timestamp(f"{year}-03-31"), MOB=2, DPD_bucket="90+",
                         status="default", balance_principal=1000.0, overdue_interest=0.0, recovery_amount=0.0))
        rows.append(dict(loan_id=loan_id, period_month=pd.Timestamp(f"{year}-04-30"), MOB=3, DPD_bucket="90+",
                         status="written_off", balance_principal=0.0, overdue_interest=0.0,
                         recovery_amount=1000.0 * rr))
    return pd.DataFrame(rows)


def test_recovery_rate_by_default_year():
    from credit_simulation.src import validation
    facts = _recovery_facts([(2012, 0.4), (2013, 0.5), (2014, 0.3), (2015, 0.2)])
    rr = validation.recovery_rate_by_default_year(facts)
    assert rr.to_dict() == pytest.approx({2012: 0.4, 2013: 0.5, 2014: 0.3, 2015: 0.2})
    check = next(r for r in validation.check_drivers_recovery(facts) if "кризис" in r.name)
    assert check.passed
    worse = _recovery_facts([(2012, 0.3), (2015, 0.4)])
    assert not next(r for r in validation.check_drivers_recovery(worse) if "кризис" in r.name).passed
