"""Стресс-тест чувствительности (спека ncl-cost-of-risk, требование «Стресс-тест чувствительности»)."""
from __future__ import annotations

from pathlib import Path
from random import Random

import pandas as pd
import pytest
from sqlalchemy import text

from credit_simulation.src import module2_simulator as m2
from credit_simulation.src import ncl
from credit_simulation.src import stress_test as st
from credit_simulation.src.database.connection import get_engine, run_ddl_sqlite
from credit_simulation.src.generators.loan_generator import (
    LoanParamsCfg, generate_loans_for_month, save_loans_to_db)
from credit_simulation.src.generators.macro_calculator import MacroParams, SeasonalParams
from credit_simulation.src.utils.config_loader import get_project_root

ROOT = get_project_root(Path(__file__).resolve())


@pytest.fixture(scope="module")
def ctx():
    return m2.build_context(ROOT, "test")


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    """Небольшая база: 150 кредитов 2012 года и их факт, посчитанный модулем 2."""
    path = tmp_path_factory.mktemp("stress") / "t.db"
    engine = get_engine(f"sqlite:///{path}")
    run_ddl_sqlite(engine, ROOT)
    cfg = LoanParamsCfg(500000, 50000, 2000000, 36, 12, 60)
    rng = Random(5)
    for m in range(1, 6):
        save_loans_to_db(engine, generate_loans_for_month(
            30, 2012, m, MacroParams(8.0, 94.0, 6.0, 1.0), SeasonalParams(1.0, 1.0, None), cfg, rng, "b1"))
    m2.simulate(engine, ROOT, workers=1)
    return path, engine


def test_apply_scenario_changes_one_parameter(ctx):
    k = st.apply_scenario(ctx, st.Scenario("k_crisis", 1.3))
    assert k.crisis_multiplier == 1.3 and k.recovery == ctx.recovery

    r = st.apply_scenario(ctx, st.Scenario("recovery_scale", 0.5))
    assert r.recovery.monthly_recovery_curve == pytest.approx([x / 2 for x in ctx.recovery.monthly_recovery_curve])
    assert r.crisis_multiplier == ctx.crisis_multiplier

    s = st.apply_scenario(ctx, st.Scenario("rate_cbr_shift", 3.0))
    key = next(iter(ctx.drivers))
    assert s.drivers[key].rate_cbr == pytest.approx(ctx.drivers[key].rate_cbr + 3.0)
    assert s.drivers[key].macro_index == ctx.drivers[key].macro_index

    # исходный контекст не изменился
    assert st.apply_scenario(ctx, st.Scenario("base", 0.0)) is ctx
    assert ctx.crisis_multiplier == st.base_values(ctx)["k_crisis"]


def test_write_off_months_truncates_or_pads_curve(ctx):
    short = st.apply_scenario(ctx, st.Scenario("write_off_months", 12))
    assert short.recovery.write_off_after_months == 12
    assert short.recovery.monthly_recovery_curve == ctx.recovery.monthly_recovery_curve[:12]
    long = st.apply_scenario(ctx, st.Scenario("write_off_months", 36))
    assert len(long.recovery.monthly_recovery_curve) == 36
    assert sum(long.recovery.monthly_recovery_curve) == pytest.approx(sum(ctx.recovery.monthly_recovery_curve))


def test_scenarios_skip_base_value(ctx):
    sc = st.scenarios(ctx, ["k_crisis", "write_off_months"])
    assert sc[0].parameter == "base"
    base = st.base_values(ctx)
    assert all(s.value != base[s.parameter] for s in sc[1:])
    assert len([s for s in sc if s.parameter == "k_crisis"]) == len(st.GRID["k_crisis"]) - 1


def test_write_off_after_12_months(db, ctx):
    _, engine = db
    loans = m2.load_loans(engine)
    facts = ncl.prepare(st.simulate_facts(loans, st.apply_scenario(ctx, st.Scenario("write_off_months", 12)),
                                          seed=42, workers=1))
    fd = ncl.first_defaults(facts)
    wo = facts[facts["status"] == "written_off"]
    assert not wo.empty
    assert (wo["MOB"].values - wo["loan_id"].map(fd["default_mob"]).values == 12).all()


def test_cli_base_matches_ncl_and_db_untouched(db, tmp_path):
    path, engine = db
    with engine.begin() as conn:
        before = conn.execute(text("SELECT COUNT(*) FROM credit_fact_history")).scalar()

    st.main(["--conn", f"sqlite:///{path}", "--outdir", str(tmp_path), "--param", "recovery_scale",
             "--sample-every", "1", "--workers", "1", "--start", "2012-01", "--end", "2015-12"])

    with engine.begin() as conn:
        after = conn.execute(text("SELECT COUNT(*) FROM credit_fact_history")).scalar()
        tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
    assert after == before
    assert not tables & set(ncl.NCL_TABLES)
    assert (tmp_path / "stress_test.md").exists()

    res = pd.read_csv(tmp_path / "stress_test.csv")
    assert list(res["value"]) == [0.5, 1.0, 1.5]
    base = res[res["is_base"]].iloc[0]

    # База = обычный NCL по факту модуля 2 из базы
    ref = ncl.run_ncl(ncl.load_facts(engine), "2012-01", "2015-12")
    a = ref["annual"].set_index("year")
    cor = a.loc[[2014, 2015], "provision_charge"].sum() / a.loc[[2014, 2015], "avg_gross"].sum()
    assert base["cor_2014_2015"] == pytest.approx(cor)
    assert base["lgd"] == pytest.approx(ref["parameters"].lgd)

    # Взыскание не меняет PD, но меняет LGD
    half = res[res["value"] == 0.5].iloc[0]
    assert ref["parameters"].defaults_for_lgd > 0
    assert half["pd12_current"] == pytest.approx(base["pd12_current"])
    assert half["lgd"] > base["lgd"]
