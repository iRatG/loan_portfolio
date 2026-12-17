"""Тесты модуля NCL на синтетическом факте (спека ncl-cost-of-risk)."""
import numpy as np
import pandas as pd
import pytest

from credit_simulation.src import ncl


def row(loan_id, ym, mob, bucket="0", status="active", bal=1000.0, oi=0.0, days=0,
        rec=0.0, wo_p=0.0, wo_i=0.0):
    return dict(loan_id=loan_id, period_month=f"{ym}-28", MOB=mob, DPD_bucket=bucket,
                overdue_days=days, status=status, balance_principal=bal, overdue_interest=oi,
                recovery_amount=rec, write_off_principal=wo_p, write_off_interest=wo_i)


def months(start_year, start_month, n):
    out = []
    y, m = start_year, start_month
    for _ in range(n):
        out.append(f"{y}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def make_df(rows):
    return ncl.prepare(pd.DataFrame(rows))


def test_pd12_and_lifetime():
    rows = []
    # кредит 1: 3 месяца в бакете "0", дефолт на 4-й месяц
    for i, ym in enumerate(months(2012, 1, 3), start=1):
        rows.append(row(1, ym, i))
    rows.append(row(1, "2012-04", 4, bucket="90+", status="default", days=90))
    # кредит 2: 12 месяцев без просрочки, без дефолта
    for i, ym in enumerate(months(2012, 1, 12), start=1):
        rows.append(row(2, ym, i))
    # кредит 3: 1 строка в "0", дефолт через 14 месяцев (за горизонтом PD12)
    rows.append(row(3, "2012-01", 1))
    rows.append(row(3, "2013-03", 15, bucket="90+", status="default", days=90))
    df = make_df(rows)
    p = ncl.estimate_parameters(df, "2012-01", "2013-12")
    assert p.pd_observations["0"] == 16
    assert p.pd12["0"] == pytest.approx(3 / 16)
    assert p.pd_lifetime["0"] == pytest.approx(4 / 16)
    for b in ncl.PERFORMING_BUCKETS:
        assert p.pd12[b] <= p.pd_lifetime[b]


def test_default_month_row_not_counted_in_its_own_pd():
    rows = [row(1, "2012-01", 1), row(1, "2012-02", 2, bucket="61-90", days=70),
            row(1, "2012-03", 3, bucket="90+", status="default", days=90)]
    p = ncl.estimate_parameters(make_df(rows), "2012-01", "2012-12")
    assert p.pd12["0"] == 1.0 and p.pd12["61-90"] == 1.0
    assert p.pd_observations["31-60"] == 0


def test_recovery_curve_and_lgd():
    rows = []
    # два закрытых дефолта с EAD 1000: взыскание 10% и 30% в 1-м месяце, 10% во 2-м
    for loan, r1 in ((1, 100.0), (2, 300.0)):
        rows.append(row(loan, "2012-01", 1, bucket="90+", status="default", days=90, bal=1000.0))
        rows.append(row(loan, "2012-02", 2, bucket="90+", status="default", days=120, bal=1000.0, rec=r1))
        rows.append(row(loan, "2012-03", 3, bucket="90+", status="written_off", days=150, bal=0.0,
                        rec=100.0, wo_p=1000.0 - r1 - 100.0))
    # открытый дефолт входит в месяцы, которые уже видны (аудит У8: оценка «развитием»)
    rows.append(row(3, "2012-01", 1, bucket="90+", status="default", days=90))
    rows.append(row(3, "2012-02", 2, bucket="90+", status="default", days=120, rec=400.0))
    rows.append(row(3, "2012-03", 3, bucket="90+", status="default", days=150))
    # дефолт последнего месяца данных: ни один месяц взыскания не виден — в оценку не входит
    rows.append(row(4, "2012-03", 1, bucket="90+", status="default", days=90))
    p = ncl.estimate_parameters(make_df(rows), "2012-01", "2012-12")
    assert p.defaults_for_lgd == 3
    assert p.recovery_curve == pytest.approx([0.8 / 3, 0.2 / 3])
    assert p.lgd == pytest.approx(2 / 3)


def test_recovery_curve_month_not_yet_seen_is_not_counted():
    rows = []
    # дефолт 2012-01 виден 2 месяца, дефолт 2012-02 — только 1: в R(2) знаменатель — 1 дефолт
    rows += [row(1, "2012-01", 1, bucket="90+", status="default", days=90, bal=1000.0),
             row(1, "2012-02", 2, bucket="90+", status="default", days=120, rec=100.0),
             row(1, "2012-03", 3, bucket="90+", status="default", days=150, rec=50.0)]
    rows += [row(2, "2012-02", 1, bucket="90+", status="default", days=90, bal=1000.0),
             row(2, "2012-03", 2, bucket="90+", status="default", days=120, rec=300.0)]
    p = ncl.estimate_parameters(make_df(rows), "2012-01", "2012-12")
    assert p.recovery_curve == pytest.approx([0.2, 0.05])


def params(pd12=0.05, pdl=0.2, curve=(0.25, 0.15)):
    b = ncl.PERFORMING_BUCKETS
    return ncl.RiskParameters("2012-01", "2012-12", {k: pd12 for k in b}, {k: pdl for k in b},
                              {k: 1 for k in b}, list(curve), 1 - sum(curve), 1)


def test_stage3_ecl_in_default_month_and_after():
    rows = [row(1, "2012-01", 1, bucket="90+", status="default", days=90, bal=100_000.0),
            row(1, "2012-02", 2, bucket="90+", status="default", days=120, bal=100_000.0, rec=25_000.0),
            row(1, "2012-03", 3, bucket="90+", status="default", days=150, bal=100_000.0, rec=15_000.0),
            row(1, "2012-04", 4, bucket="90+", status="default", days=180, bal=100_000.0)]
    df = make_df(rows)
    e = ncl.compute_ecl(df, params(), ncl.first_defaults(df))
    assert list(e["stage"]) == [3, 3, 3, 3]
    assert e["ecl"].tolist() == pytest.approx([60_000.0, 85_000.0, 100_000.0, 100_000.0])


def test_stage_assignment_and_performing_ecl():
    rows = [row(1, "2012-01", 1, bucket="1-30", days=29, bal=1000.0),
            row(2, "2012-01", 1, bucket="31-60", days=30, bal=1000.0, oi=100.0),
            row(3, "2012-01", 1, bucket="61-90", status="active", days=95, bal=1000.0)]
    df = make_df(rows)
    e = ncl.compute_ecl(df, params(), ncl.first_defaults(df))
    assert list(e["stage"]) == [1, 2, 3]
    lgd = 0.6
    assert e["ecl"].iloc[0] == pytest.approx(0.05 * lgd * 1000)
    assert e["ecl"].iloc[1] == pytest.approx(0.2 * lgd * 1100)
    # Stage 3 без дефолта считается как месяц дефолта (k = 0): ECL = LGD × EAD
    assert e["ecl"].iloc[2] == pytest.approx(lgd * 1000.0)


def test_monthly_charge_and_annual_cor():
    rows = []
    for i, ym in enumerate(months(2014, 1, 12), start=1):
        rows.append(row(1, ym, i, bal=10_000_000_000.0))
    df = make_df(rows)
    res = ncl.run_ncl(df, "2014-01", "2014-12")
    m = res["monthly"]
    assert (m["reserve"] >= 0).all()
    # резерв не меняется → charge только в первый месяц
    assert m["provision_charge"].iloc[1:].abs().max() == pytest.approx(0.0)
    monthly = pd.DataFrame({"period_month": pd.date_range("2014-01-01", periods=12, freq="MS"),
                            "provision_charge": [100e6] * 12, "write_offs": [0.0] * 12,
                            "recoveries": [0.0] * 12, "gross": [10e9] * 12,
                            "new_defaults": [0] * 12, "new_default_ead": [0.0] * 12,
                            "reserve": [0.0] * 12, "coverage": [0.0] * 12,
                            "stage3_share": [0.0] * 12, "stage3_coverage": [0.0] * 12})
    a = ncl.annual_ncl(monthly)
    assert a["cor"].iloc[0] == pytest.approx(0.12)


def test_cli_outputs(tmp_path):
    from sqlalchemy import create_engine
    rows = [row(1, ym, i) for i, ym in enumerate(months(2012, 1, 6), start=1)]
    db = tmp_path / "t.db"
    engine = create_engine(f"sqlite:///{db}")
    pd.DataFrame(rows).to_sql("credit_fact_history", engine, index=False)
    out = tmp_path / "out"
    ncl.main(["--conn", f"sqlite:///{db}", "--outdir", str(out), "--start", "2012-01", "--end", "2012-12"])
    assert {p.name for p in out.iterdir()} == {"ncl_monthly.csv", "ncl_annual.csv", "ncl_parameters.json"}


def test_cli_empty_fact_creates_nothing(tmp_path):
    from sqlalchemy import create_engine
    db = tmp_path / "t.db"
    engine = create_engine(f"sqlite:///{db}")
    pd.DataFrame(columns=list(row(1, "2012-01", 1).keys())).to_sql("credit_fact_history", engine, index=False)
    out = tmp_path / "out"
    ncl.main(["--conn", f"sqlite:///{db}", "--outdir", str(out)])
    assert not out.exists()


def build_fact_db(tmp_path):
    from sqlalchemy import create_engine
    rows = []
    for loan in range(1, 4):
        for i, ym in enumerate(months(2012, 1, 12), start=1):
            rows.append(row(loan, ym, i, bal=1000.0 * loan))
    rows.append(row(1, "2013-01", 13, bucket="90+", status="default", days=90, bal=1000.0))
    rows.append(row(1, "2013-02", 14, bucket="90+", status="written_off", days=120, bal=0.0,
                    rec=400.0, wo_p=600.0))
    db = tmp_path / "t.db"
    engine = create_engine(f"sqlite:///{db}")
    pd.DataFrame(rows).to_sql("credit_fact_history", engine, index=False)
    return db, engine


def test_results_saved_to_db_and_rerun_overwrites(tmp_path):
    db, engine = build_fact_db(tmp_path)
    assert ncl.load_results(engine) is None
    args = ["--conn", f"sqlite:///{db}", "--outdir", str(tmp_path / "out"), "--start", "2012-01", "--end", "2013-12"]
    ncl.main(args)
    ncl.main(args)
    stored = ncl.load_results(engine)
    csv = pd.read_csv(tmp_path / "out" / "ncl_annual.csv")
    assert list(stored["annual"]["year"]) == [2012, 2013]
    pd.testing.assert_frame_equal(stored["annual"][ncl.ANNUAL_COLUMNS], csv[ncl.ANNUAL_COLUMNS], check_dtype=False)

    fresh = ncl.run_ncl(ncl.load_facts(engine), "2012-01", "2013-12")
    assert stored["parameters"] == fresh["parameters"]
    m = stored["monthly"][ncl.MONTHLY_COLUMNS]
    pd.testing.assert_frame_equal(m, fresh["monthly"][ncl.MONTHLY_COLUMNS], check_dtype=False)


def test_dashboard_tab_reads_tables_or_computes(tmp_path):
    from credit_simulation.src import dashboard_app

    db, _ = build_fact_db(tmp_path)
    conn = f"sqlite:///{db}"

    def tab_text(children):
        return " ".join(str(getattr(c, "children", "")) for c in children)

    computed = dashboard_app.build_ncl_tab(conn, "2012-01", "2013-12")
    assert "расчёт при старте" in tab_text(computed)
    ncl.main(["--conn", conn, "--outdir", str(tmp_path / "out"), "--start", "2012-01", "--end", "2013-12"])
    stored = dashboard_app.build_ncl_tab(conn, "2012-01", "2013-12")
    assert "таблицы ncl_*" in tab_text(stored)

    def annual_table(children):
        return next(c for c in children if type(c).__name__ == "DataTable" and c.columns[0]["id"] == "year").data

    assert annual_table(stored) == annual_table(computed)


def backtest_rows():
    """10 кредитов в "0" весь 2012 год; трое дефолтят в 2011 (для оценки PD), двое — в 2013."""
    rows = []
    for loan in range(1, 11):
        for i, ym in enumerate(months(2011, 1, 36), start=1):
            rows.append(row(loan, ym, i))
    # кредиты 11–13: дефолт в декабре 2011 после 11 месяцев в "0" → PD12("0") вне выборки > 0
    for loan in (11, 12, 13):
        for i, ym in enumerate(months(2011, 1, 11), start=1):
            rows.append(row(loan, ym, i))
        rows.append(row(loan, "2011-12", 12, bucket="90+", status="default", days=90))
    df = pd.DataFrame(rows)
    # кредиты 1 и 2 дефолтят в марте 2013
    for loan in (1, 2):
        mask = (df["loan_id"] == loan) & (df["period_month"] >= "2013-03")
        df.loc[mask, ["DPD_bucket", "status", "overdue_days"]] = ["90+", "default", 90]
    return df


def test_backtest_compares_forecast_with_actual():
    df = ncl.prepare(backtest_rows())
    bt = ncl.backtest(df, "2011-01", "2013-12", "2012-12").set_index("bucket")
    zero = bt.loc["0"]
    assert zero["loans"] == 10
    assert zero["actual_defaults"] == 2
    assert zero["predicted_defaults"] == pytest.approx(10 * zero["pd12_out_of_sample"])
    assert zero["actual_to_predicted"] == pytest.approx(2 / zero["predicted_defaults"])
    assert bt.loc["всего", "actual_defaults"] == 2


def test_backtest_does_not_look_ahead():
    raw = backtest_rows()
    full = ncl.backtest(ncl.prepare(raw), "2011-01", "2013-12", "2012-12").set_index("bucket")
    # те же данные до декабря 2012, но другое будущее: никто не дефолтит
    alt = raw.copy()
    alt.loc[alt["period_month"] >= "2013-01", ["DPD_bucket", "status", "overdue_days"]] = ["0", "active", 0]
    other = ncl.backtest(ncl.prepare(alt), "2011-01", "2013-12", "2012-12").set_index("bucket")
    assert other.loc["0", "pd12_out_of_sample"] == full.loc["0", "pd12_out_of_sample"]
    assert other.loc["0", "lgd_out_of_sample"] == full.loc["0", "lgd_out_of_sample"]
    assert other.loc["0", "actual_defaults"] == 0


def test_backtest_without_horizon_creates_nothing(tmp_path, capsys):
    from sqlalchemy import create_engine
    db = tmp_path / "t.db"
    engine = create_engine(f"sqlite:///{db}")
    backtest_rows().to_sql("credit_fact_history", engine, index=False)
    out = tmp_path / "out"
    ncl.main(["--conn", f"sqlite:///{db}", "--outdir", str(out), "--backtest", "2013-06"])
    assert "Горизонт проверки недоступен" in capsys.readouterr().out
    assert not out.exists()
    ncl.main(["--conn", f"sqlite:///{db}", "--outdir", str(out), "--start", "2011-01", "--backtest", "2012-12"])
    assert (out / "ncl_backtest.csv").exists()
    assert ncl.load_results(engine) is None  # таблицы NCL backtest не трогает


def discount_fixture():
    rows = []
    # кредит 1: 3 месяца в "0", дефолт, 2 месяца взыскания, списание
    for i, ym in enumerate(months(2012, 1, 3), start=1):
        rows.append(row(1, ym, i, bal=10_000.0))
    rows.append(row(1, "2012-04", 4, bucket="90+", status="default", days=90, bal=10_000.0))
    rows.append(row(1, "2012-05", 5, bucket="90+", status="default", days=120, bal=8_000.0, rec=2_000.0))
    rows.append(row(1, "2012-06", 6, bucket="90+", status="written_off", days=150, bal=0.0, rec=1_000.0,
                    wo_p=7_000.0))
    # кредит 2: живёт без просрочки
    for i, ym in enumerate(months(2012, 1, 6), start=1):
        rows.append(row(2, ym, i, bucket="1-30" if i == 3 else "0", days=10 if i == 3 else 0, bal=5_000.0))
    return ncl.prepare(pd.DataFrame(rows))


def test_time_to_default_estimated():
    df = discount_fixture()
    p = ncl.estimate_parameters(df, "2012-01", "2012-12")
    # строки кредита 1 в "0": MOB 1, 2, 3 → дефолт через 3, 2, 1 мес.
    assert p.ttd12["0"] == pytest.approx(2.0)
    assert p.ttd_lifetime["0"] == pytest.approx(2.0)
    assert p.recovery_curve == pytest.approx([0.2, 0.1])


def test_discount_with_zero_rate_matches_undiscounted():
    df = discount_fixture()
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd)
    plain = ncl.compute_ecl(df, p, fd)
    zero = ncl.compute_ecl(df, p, fd, pd.Series({1: 0.0, 2: 0.0}))
    assert zero["ecl"].tolist() == pytest.approx(plain["ecl"].tolist())


def test_discount_raises_stage3_and_lowers_performing():
    df = discount_fixture()
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd)
    r = 0.24 / 12
    plain = ncl.compute_ecl(df, p, fd)
    disc = ncl.compute_ecl(df, p, fd, pd.Series({1: r, 2: r}))
    s3 = (plain["stage"] == 3).to_numpy()
    # месяц дефолта: EAD 10 000, взыскание 20% через 1 мес. и 10% через 2 мес.
    i = int(np.flatnonzero(s3)[0])
    assert disc["ecl"].iloc[i] == pytest.approx(10_000 - 10_000 * (0.2 / (1 + r) + 0.1 / (1 + r) ** 2))
    assert (disc["ecl"][s3] >= plain["ecl"][s3] - 1e-9).all()
    assert disc["ecl"][s3].sum() > plain["ecl"][s3].sum()
    # Stage 1: LGD растёт от дисконтирования взыскания, но убыток дисконтируется на τ
    s1 = (plain["stage"] == 1).to_numpy() & (plain["ecl"] > 0).to_numpy()
    lgd_disc = 1 - (0.2 / (1 + r) + 0.1 / (1 + r) ** 2)
    ratio = lgd_disc / p.lgd * (1 + r) ** (-p.ttd12["0"])
    zero_rows = s1 & (df["DPD_bucket"] == "0").to_numpy()
    assert (disc["ecl"][zero_rows] / plain["ecl"][zero_rows]).tolist() == pytest.approx([ratio] * int(zero_rows.sum()))


def test_parameters_roundtrip_with_discount_flag(tmp_path):
    from sqlalchemy import create_engine
    df = discount_fixture()
    res = ncl.run_ncl(df, "2012-01", "2012-12", pd.Series({1: 0.02, 2: 0.02}))
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    ncl.save_results(engine, res)
    loaded = ncl.load_results(engine)["parameters"]
    assert loaded.discounted is True
    assert loaded == res["parameters"]


# ----------------------------------------------------------------------------
# Прогнозный ECL с макросценариями (change ncl-forward-looking)
# ----------------------------------------------------------------------------

from credit_simulation.src.utils.settings import MacroScenario, ScenarioSettings  # noqa: E402


def scen(weights=(0.6, 0.3, 0.1), shifts=(0.0, 5.0, -2.0), bounds=(0.25, 4.0)):
    names = ["base", "negative", "positive"][:len(weights)]
    return ScenarioSettings(multiplier_bounds=bounds, scenarios=[
        MacroScenario(name=n, weight=w, rate_cbr_shift=s) for n, w, s in zip(names, weights, shifts)])


def fl_dict(beta, z_mean=10.0, **kw):
    sc = scen(**kw)
    return {"driver": "rate_cbr", "horizon_months": 12, "beta": beta, "z_mean": z_mean, "months": 12,
            "z_range": 5.0, "multiplier_bounds": list(sc.multiplier_bounds),
            "scenarios": [s.model_dump() for s in sc.scenarios]}


def test_forward_average():
    z = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0], index=range(100, 105))
    fa = ncl.forward_average(z, 2)
    assert fa.loc[100] == pytest.approx(2.5) and fa.loc[102] == pytest.approx(4.5)
    assert np.isnan(fa.loc[103])


def test_scenario_weights_validated():
    with pytest.raises(Exception):
        scen(weights=(0.6, 0.3, 0.3))
    with pytest.raises(Exception):
        ScenarioSettings(scenarios=[MacroScenario(name="a", weight=0.5), MacroScenario(name="a", weight=0.5)])


def test_macro_sensitivity_recovers_beta():
    """Дефолты месяца t растут как exp(0.1·(z̄_{t+1..t+12} − 12)) — оценка β ≈ 0.1."""
    z = pd.Series({ncl.ym_index("2011-01") + i: 8.0 + 0.5 * i for i in range(48)})
    zf = ncl.forward_average(z, 12)
    rows, loan = [], 0
    for ym in months(2012, 1, 12):
        t = ncl.ym_index(ym)
        n_def = int(round(1000 * 0.1 * np.exp(0.1 * (zf[t] - 12.0))))
        nxt = ncl.index_to_ym(t + 1)
        for j in range(1000):
            loan += 1
            rows.append(row(loan, ym, 1))
            if j < n_def:
                rows.append(row(loan, nxt, 2, bucket="90+", status="default", days=90))
    df = make_df(rows)
    beta, zbar, n = ncl.estimate_macro_sensitivity(df, ncl.first_defaults(df), {"0": 0.1}, z,
                                                   ncl.ym_index("2012-01"), ncl.ym_index("2012-12"))
    assert n == 12
    assert beta == pytest.approx(0.1, abs=0.01)
    assert zf.loc[ncl.ym_index("2012-01"):ncl.ym_index("2012-12")].min() < zbar < zf.max()


def test_forward_looking_with_zero_beta_matches_ttc():
    df = discount_fixture()
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd)
    plain = ncl.compute_ecl(df, p, fd)
    p.forward_looking = fl_dict(beta=0.0)
    macro = pd.Series(15.0, index=df["mi"].unique())
    fl = ncl.compute_ecl(df, p, fd, macro=macro)
    assert fl["ecl"].tolist() == pytest.approx(plain["ecl"].tolist())
    # Только базовый сценарий и фактор на уровне z̄ — тоже TTC
    p.forward_looking = fl_dict(beta=0.2, weights=(1.0,), shifts=(0.0,))
    at_mean = ncl.compute_ecl(df, p, fd, macro=pd.Series(10.0, index=df["mi"].unique()))
    assert at_mean["ecl"].tolist() == pytest.approx(plain["ecl"].tolist())


def test_negative_scenario_weight_raises_reserve_and_pd_capped():
    df = discount_fixture()
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd)
    macro = pd.Series(10.0, index=df["mi"].unique())
    totals = []
    for w_neg in (0.0, 0.3, 0.6):
        p.forward_looking = fl_dict(beta=0.2, weights=(1.0 - w_neg, w_neg), shifts=(0.0, 5.0))
        ecl = ncl.compute_ecl(df, p, fd, macro=macro)
        totals.append(ecl.loc[ecl["stage"] < 3, "ecl"].sum())
        stage3 = ecl.loc[ecl["stage"] == 3, "ecl"].sum()
    assert totals[0] < totals[1] < totals[2]
    # Stage 3 не зависит от сценариев
    p.forward_looking = {}
    assert ncl.compute_ecl(df, p, fd).loc[lambda e: e["stage"] == 3, "ecl"].sum() == pytest.approx(stage3)
    # PD ≤ 1 даже при большом множителе
    a, b = ncl.forward_pd(np.array([0.5]), np.array([0.8]), np.array([[4.0]]), [1.0])
    assert a[0] == 1.0 and b[0] == 1.0


def test_forward_looking_requires_macro():
    df = discount_fixture()
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd)
    p.forward_looking = fl_dict(beta=0.1)
    with pytest.raises(ValueError):
        ncl.compute_ecl(df, p, fd)


def test_parameters_roundtrip_with_forward_looking(tmp_path):
    from sqlalchemy import create_engine
    df = discount_fixture()
    macro = pd.Series({mi: 8.0 + 0.3 * (mi - df["mi"].min()) for mi in range(df["mi"].min(), df["mi"].max() + 30)})
    res = ncl.run_ncl(df, "2012-01", "2012-12", scenarios=scen(), macro=macro)
    fl = res["parameters"].forward_looking
    assert fl["scenarios"][1] == {"name": "negative", "weight": 0.3, "rate_cbr_shift": 5.0}
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    ncl.save_results(engine, res)
    assert ncl.load_results(engine)["parameters"] == res["parameters"]


def test_backtest_forward_looking_does_not_look_ahead():
    raw = backtest_rows()
    macro = pd.Series({ncl.ym_index("2010-01") + i: 8.0 + 0.2 * i for i in range(72)})
    full = ncl.backtest(ncl.prepare(raw), "2011-01", "2013-12", "2012-12", scen(), macro).set_index("bucket")
    alt = raw.copy()
    alt.loc[alt["period_month"] >= "2013-01", ["DPD_bucket", "status", "overdue_days"]] = ["0", "active", 0]
    # другое будущее и другой путь макро после T — прогноз тот же
    macro_alt = macro.where(macro.index <= ncl.ym_index("2012-12"), 30.0)
    other = ncl.backtest(ncl.prepare(alt), "2011-01", "2013-12", "2012-12", scen(), macro_alt).set_index("bucket")
    assert other.loc["0", "predicted_defaults_fl"] == pytest.approx(full.loc["0", "predicted_defaults_fl"])
    assert full.loc["0", "predicted_defaults_fl"] == pytest.approx(
        full.loc["0", "predicted_defaults"] * full.loc["0", "fl_multiplier"])


def test_cli_forward_looking_json_db_and_dashboard(tmp_path):
    import json
    from credit_simulation.src import dashboard_app

    db, engine = build_fact_db(tmp_path)
    conn, out = f"sqlite:///{db}", tmp_path / "out"
    ncl.main(["--conn", conn, "--outdir", str(out), "--start", "2012-01", "--end", "2013-12", "--forward-looking"])
    saved = json.loads((out / "ncl_parameters.json").read_text(encoding="utf-8"))["forward_looking"]
    loaded = ncl.load_results(engine)["parameters"].forward_looking
    assert loaded["beta"] == pytest.approx(saved["beta"])
    assert [s["weight"] for s in loaded["scenarios"]] == [s["weight"] for s in saved["scenarios"]]
    tab = dashboard_app.build_ncl_tab(conn, "2012-01", "2013-12")
    assert any("прогнозной поправкой" in str(getattr(c, "children", "")) for c in tab)


# ----------------------------------------------------------------------------
# PD по бакету × группе MOB (change ncl-pd-by-mob, #34)
# ----------------------------------------------------------------------------

def test_mob_band_labels():
    bands = ncl.mob_band(pd.Series([0, 6, 7, 12, 13, 24, 25, 80]))
    assert bands.tolist() == ["0-6", "0-6", "7-12", "7-12", "13-24", "13-24", "25+", "25+"]


def seasoning_rows(young_default_share=0.0, old_default_share=0.2, n=200, start=(2012, 1), months_n=12):
    """Каждый месяц n новых кредитов с MOB 1 и n «старых» с MOB 30; дефолтят только доли каждой группы."""
    rows, loan = [], 0
    for ym in months(*start, months_n):
        t = ncl.ym_index(ym)
        nxt = ncl.index_to_ym(t + 1)
        for mob, share in ((1, young_default_share), (30, old_default_share)):
            for j in range(n):
                loan += 1
                rows.append(row(loan, ym, mob))
                if j < int(round(n * share)):
                    rows.append(row(loan, nxt, mob + 1, bucket="90+", status="default", days=90))
    return rows


def test_pd_estimated_by_bucket_and_mob():
    df = make_df(seasoning_rows())
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", min_segment_obs=100)
    assert p.pd12["0"] == pytest.approx(0.1)                 # бакет целиком — как раньше
    assert p.pd12_segments["0|0-6"] == pytest.approx(0.0)
    assert p.pd12_segments["0|25+"] == pytest.approx(0.2)
    assert p.segment_observations["0|25+"] == 12 * 200
    for key, v in p.pd12_segments.items():
        assert v <= p.pd_lifetime_segments[key] + 1e-12


def test_small_segment_falls_back_to_bucket():
    df = make_df(seasoning_rows())
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", min_segment_obs=10_000)
    assert p.pd12_segments == {}
    pd12, pdl = ncl.row_pd(df, p)
    assert pd12[df["status"] == "active"].to_numpy() == pytest.approx(0.1)


def test_ecl_uses_segment_pd():
    df = make_df(seasoning_rows())
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd, min_segment_obs=100)
    ecl = ncl.compute_ecl(df, p, fd)
    young = ((df["MOB"] == 1) & (df["status"] == "active")).to_numpy()
    old = ((df["MOB"] == 30) & (df["status"] == "active")).to_numpy()
    assert ecl["ecl"][young].sum() == pytest.approx(0.0)
    assert ecl["ecl"][old].to_numpy() == pytest.approx(0.2 * p.lgd * 1000.0)


def test_beta_not_confounded_by_seasoning():
    """Дефолты зависят только от MOB; молодых кредитов больше в начале, когда ставка ниже.
    С PD по бакету β ловит взросление (> 0), с PD по бакету × MOB — нет (≈ 0)."""
    rows, loan = [], 0
    for k, ym in enumerate(months(2012, 1, 12)):
        t = ncl.ym_index(ym)
        nxt = ncl.index_to_ym(t + 1)
        n_young, n_old = 300 - 20 * k, 60 + 20 * k        # портфель взрослеет
        for mob, n, share in ((1, n_young, 0.02), (30, n_old, 0.2)):
            for j in range(n):
                loan += 1
                rows.append(row(loan, ym, mob))
                if j < int(round(n * share)):
                    rows.append(row(loan, nxt, mob + 1, bucket="90+", status="default", days=90))
    df = make_df(rows)
    fd = ncl.first_defaults(df)
    z = pd.Series({ncl.ym_index("2012-01") + i: 8.0 + 0.5 * i for i in range(36)})  # ставка растёт со временем
    s, e = ncl.ym_index("2012-01"), ncl.ym_index("2012-12")
    by_bucket = ncl.estimate_parameters(df, "2012-01", "2012-12", fd, min_segment_obs=10_000)
    by_mob = ncl.estimate_parameters(df, "2012-01", "2012-12", fd, min_segment_obs=100)
    beta_bucket, _, _ = ncl.estimate_macro_sensitivity(df, fd, by_bucket, z, s, e)
    beta_mob, _, _ = ncl.estimate_macro_sensitivity(df, fd, by_mob, z, s, e)
    assert beta_bucket > 0.05
    assert abs(beta_mob) < 0.01


def test_parameters_roundtrip_with_segments(tmp_path):
    from sqlalchemy import create_engine
    df = make_df(seasoning_rows())
    res = ncl.run_ncl(df, "2012-01", "2012-12", min_segment_obs=100)
    assert res["parameters"].pd12_segments
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    ncl.save_results(engine, res)
    assert ncl.load_results(engine)["parameters"] == res["parameters"]


def test_forward_looking_reports_factor_range():
    """Диагностика: размах среднего фактора вперёд на окне оценки β (узкий размах — β ненадёжна)."""
    df = make_df(seasoning_rows())
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd, min_segment_obs=100)
    z = pd.Series({ncl.ym_index("2012-01") + i: 8.0 + 0.5 * i for i in range(36)})
    fl = ncl.forward_looking_settings(df, fd, p, z, scen(), ncl.ym_index("2012-01"), ncl.ym_index("2012-12"))
    zf = ncl.forward_average(z, 12).loc[ncl.ym_index("2012-01"):ncl.ym_index("2012-12")]
    assert fl["z_range"] == pytest.approx(zf.max() - zf.min())


# ----------------------------------------------------------------------------
# Надёжная β: стандартная ошибка Ньюи–Уэста и сжатие к априорному значению (#36)
# ----------------------------------------------------------------------------

def _wls_inputs(z_lo, z_hi, n=36, beta=0.1, noise=0.2, seed=1):
    """Месяцы с фактом a = e·exp(β·(zf − z̄) + шум); шум сглажен, как у перекрывающихся 12-месячных окон."""
    rng = np.random.default_rng(seed)
    zf = np.linspace(z_lo, z_hi, n)
    eps = np.convolve(rng.normal(0, noise, n + 11), np.ones(12) / np.sqrt(12), mode="valid")
    e = np.full(n, 100.0)
    a = e * np.exp(beta * (zf - zf.mean()) + eps)
    return a, e, zf


def test_wls_beta_exact_relation_has_zero_error():
    zf = np.linspace(8.0, 14.0, 24)
    e = np.full(24, 50.0)
    a = e * np.exp(0.1 * (zf - zf.mean()))
    beta, se, zbar = ncl.wls_beta(a, e, zf, lags=11)
    assert beta == pytest.approx(0.1, abs=1e-9)
    assert se == pytest.approx(0.0, abs=1e-9)
    assert zbar == pytest.approx(zf.mean())


def test_wls_beta_error_larger_for_narrow_factor_range():
    """Тот же шум: при размахе фактора 0.4 п.п. ошибка β намного больше, чем при 6 п.п."""
    _, se_wide, _ = ncl.wls_beta(*_wls_inputs(8.0, 14.0), lags=11)
    _, se_narrow, _ = ncl.wls_beta(*_wls_inputs(8.0, 8.4), lags=11)
    assert se_narrow > 5 * se_wide


def test_wls_beta_hac_error_accounts_for_overlap():
    """Остатки перекрывающихся окон автокоррелированы: ошибка с лагами больше, чем без них."""
    a, e, zf = _wls_inputs(8.0, 14.0, n=48)
    _, se0, _ = ncl.wls_beta(a, e, zf, lags=0)
    _, se11, _ = ncl.wls_beta(a, e, zf, lags=11)
    assert se11 > se0


def test_shrink_beta():
    assert ncl.shrink_beta(0.4, 0.0, 0.0, 0.1) == pytest.approx(0.4)
    assert ncl.shrink_beta(0.4, 0.1, 0.0, 0.1) == pytest.approx(0.2)     # se = τ — половина пути к априорному
    assert ncl.shrink_beta(0.4, 0.1, 0.2, 0.1) == pytest.approx(0.3)
    assert ncl.shrink_beta(0.4, 0.3, 0.0, None) == pytest.approx(0.4)   # без априорного — β как есть


def test_scenario_settings_beta_prior():
    sc = ncl.load_ncl_scenarios(ncl.SCENARIOS_PATH)
    assert sc.beta_prior_mean == 0.0 and sc.beta_prior_sd == pytest.approx(0.1)
    assert scen().beta_prior_sd == pytest.approx(0.1)
    with pytest.raises(Exception):
        ScenarioSettings(scenarios=[MacroScenario(name="a", weight=1.0)], beta_prior_sd=0.0)


def test_forward_looking_settings_shrinks_beta():
    df = make_df(seasoning_rows())
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd, min_segment_obs=100)
    z = pd.Series({ncl.ym_index("2012-01") + i: 8.0 + 0.5 * i for i in range(36)})
    sc = scen()
    fl = ncl.forward_looking_settings(df, fd, p, z, sc, ncl.ym_index("2012-01"), ncl.ym_index("2012-12"))
    raw, _, _ = ncl.estimate_macro_sensitivity(df, fd, p, z, ncl.ym_index("2012-01"), ncl.ym_index("2012-12"))
    assert fl["beta_raw"] == pytest.approx(raw)
    assert fl["beta_se"] >= 0.0
    assert fl["beta"] == pytest.approx(ncl.shrink_beta(raw, fl["beta_se"], 0.0, 0.1))
    assert (fl["beta_prior_mean"], fl["beta_prior_sd"]) == (0.0, 0.1)
    off = ncl.forward_looking_settings(df, fd, p, z, sc.model_copy(update={"beta_prior_sd": None}),
                                       ncl.ym_index("2012-01"), ncl.ym_index("2012-12"))
    assert off["beta"] == pytest.approx(raw)


def test_dashboard_text_shows_raw_beta():
    from credit_simulation.src.dashboard_app import forward_looking_text
    p = ncl.RiskParameters(**{**ncl.asdict(ncl.estimate_parameters(make_df(seasoning_rows()), "2012-01", "2012-12")),
                              "forward_looking": {**fl_dict(0.07), "beta_raw": 0.374, "beta_se": 0.206,
                                                  "beta_prior_mean": 0.0, "beta_prior_sd": 0.1}})
    text = forward_looking_text(p)
    assert "β = 0.070" in text and "0.374 ± 0.206" in text and "τ = 0.1" in text


# ----------------------------------------------------------------------------
# Без экстраполяции: фактор ограничен диапазоном окна оценки β (аудит С5)
# ----------------------------------------------------------------------------

def test_scenario_multipliers_clip_factor_to_estimation_range():
    fl = {**fl_dict(0.2, z_mean=6.0), "z_min": 5.0, "z_max": 8.0}
    m = ncl.scenario_multipliers(np.array([17.0, 7.0, 3.0]), fl)
    # base: 17 → 8, 7 → 7, 3 → 5; negative (+5): 8, 8, 8; positive (−2): 8, 5, 5
    assert m[0].tolist() == pytest.approx(np.exp(0.2 * np.array([2.0, 1.0, -1.0])).tolist())
    assert m[1].tolist() == pytest.approx([np.exp(0.4)] * 3)
    assert m[2].tolist() == pytest.approx(np.exp(0.2 * np.array([2.0, -1.0, -1.0])).tolist())


def test_scenario_multipliers_without_range_extrapolate():
    """Параметры без диапазона (база до change) — прежнее поведение, без ограничения."""
    m = ncl.scenario_multipliers(np.array([17.0]), fl_dict(0.1, z_mean=10.0, weights=(1.0,), shifts=(0.0,)))
    assert m[0, 0] == pytest.approx(np.exp(0.7))
    fl = {**fl_dict(0.1, z_mean=10.0, weights=(1.0,), shifts=(0.0,)), "z_min": None, "z_max": None}
    assert ncl.scenario_multipliers(np.array([17.0]), fl)[0, 0] == pytest.approx(np.exp(0.7))


def test_forward_looking_settings_store_estimation_range():
    df = make_df(seasoning_rows())
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd, min_segment_obs=100)
    z = pd.Series({ncl.ym_index("2012-01") + i: 8.0 + 0.5 * i for i in range(36)})
    s, e = ncl.ym_index("2012-01"), ncl.ym_index("2012-12")
    fl = ncl.forward_looking_settings(df, fd, p, z, scen(), s, e)
    zf = ncl.forward_average(z, 12).loc[s:e]
    assert (fl["z_min"], fl["z_max"]) == (pytest.approx(zf.min()), pytest.approx(zf.max()))
    off = ncl.forward_looking_settings(df, fd, p, z, scen().model_copy(update={"clip_to_estimation_range": False}), s, e)
    assert off["z_min"] is None and off["z_max"] is None


def test_scenario_settings_clip_by_default():
    assert scen().clip_to_estimation_range is True
    assert ncl.load_ncl_scenarios(ncl.SCENARIOS_PATH).clip_to_estimation_range is True


def test_parameters_roundtrip_keeps_estimation_range(tmp_path):
    from sqlalchemy import create_engine
    df = discount_fixture()
    macro = pd.Series({mi: 8.0 + 0.3 * (mi - df["mi"].min()) for mi in range(df["mi"].min(), df["mi"].max() + 30)})
    res = ncl.run_ncl(df, "2012-01", "2012-12", scenarios=scen(), macro=macro)
    fl = res["parameters"].forward_looking
    assert fl["z_min"] < fl["z_max"]
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    ncl.save_results(engine, res)
    loaded = ncl.load_results(engine)["parameters"].forward_looking
    assert (loaded["z_min"], loaded["z_max"]) == (pytest.approx(fl["z_min"]), pytest.approx(fl["z_max"]))
    # строки без диапазона (база до change) читаются без ограничения
    rows = ncl.parameters_to_rows(res["parameters"])
    old = ncl.parameters_from_rows(rows[rows["parameter"] != "fl_z_bounds"])
    assert old.forward_looking["z_min"] is None and old.forward_looking["z_max"] is None


def test_dashboard_text_shows_factor_range():
    from credit_simulation.src.dashboard_app import forward_looking_text
    p = ncl.RiskParameters(**{**ncl.asdict(ncl.estimate_parameters(make_df(seasoning_rows()), "2012-01", "2012-12")),
                              "forward_looking": {**fl_dict(0.1), "z_min": 5.06, "z_max": 12.85}})
    assert "5.06–12.85" in forward_looking_text(p)


# ----------------------------------------------------------------------------
# Определение CoR: портфель = тело + просроченные проценты, одно среднее (аудит У6)
# ----------------------------------------------------------------------------

def test_gross_includes_overdue_interest():
    rows = [row(1, ym, i, bal=1000.0, oi=50.0) for i, ym in enumerate(months(2014, 1, 3), start=1)]
    m = ncl.run_ncl(make_df(rows), "2014-01", "2014-03")["monthly"]
    assert m["gross"].tolist() == pytest.approx([1050.0] * 3)


def test_annual_average_is_mean_of_monthly_averages_with_prior_month():
    """Средний портфель года — среднее помесячных (портфель_{t−1} + портфель_t)/2, декабрь прошлого года входит."""
    bal = {ym: 1000.0 * (k + 1) for k, ym in enumerate(months(2013, 7, 18))}
    rows = [row(1, ym, k + 1, bal=b) for k, (ym, b) in enumerate(bal.items())]
    res = ncl.run_ncl(make_df(rows), "2014-01", "2014-12")
    g = [bal["2013-12"]] + [bal[ym] for ym in months(2014, 1, 12)]
    expected = np.mean([(a + b) / 2 for a, b in zip(g, g[1:])])
    a = res["annual"].iloc[0]
    assert a["avg_gross"] == pytest.approx(expected)
    assert a["cor"] == pytest.approx(a["provision_charge"] / expected)
    m = res["monthly"]
    assert m["cor_annualized"].iloc[0] == pytest.approx(m["provision_charge"].iloc[0] * 12 / ((g[0] + g[1]) / 2))


# ----------------------------------------------------------------------------
# Аудит У5: EAD на дату дефолта (амортизация) и LGD по годам дефолта
# ----------------------------------------------------------------------------

def amortizing_fixture():
    """Кредит 1 гасится 10 000 → 9 000 → 8 000 и дефолтит с EAD 7 500; кредит 2 живёт без дефолта."""
    rows = [row(1, "2012-01", 1, bal=10_000.0), row(1, "2012-02", 2, bal=9_000.0),
            row(1, "2012-03", 3, bucket="1-30", days=10, bal=8_000.0),
            row(1, "2012-04", 4, bucket="90+", status="default", days=95, bal=7_000.0, oi=500.0),
            row(1, "2012-05", 5, bucket="90+", status="written_off", days=125, bal=0.0, rec=3_000.0,
                wo_p=4_000.0, wo_i=500.0)]
    for i, ym in enumerate(months(2012, 1, 5), start=1):
        rows.append(row(2, ym, i, bal=5_000.0))
    return make_df(rows)


def test_ead_factor_estimated_from_defaulting_rows():
    df = amortizing_fixture()
    p = ncl.estimate_parameters(df, "2012-01", "2012-12")
    # бакет "0": строки 10 000 и 9 000 кредита 1 дефолтят с EAD 7 500 → 15 000 / 19 000
    assert p.ead_factor12["0"] == pytest.approx(15_000 / 19_000)
    assert p.ead_factor_lifetime["0"] == pytest.approx(15_000 / 19_000)
    assert p.ead_factor12["1-30"] == pytest.approx(7_500 / 8_000)
    # без дефолтов в бакете — коэффициент 1 (EAD не меняется)
    assert p.ead_factor12["61-90"] == 1.0
    # сегменты меньше порога не хранятся
    assert p.ead_factor12_segments == {}


def test_ecl_uses_ead_factor():
    df = amortizing_fixture()
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2012-01", "2012-12", fd)
    e = ncl.compute_ecl(df, p, fd)
    r = df.reset_index(drop=True)
    i = int(r.index[(r["loan_id"] == 1) & (r["MOB"] == 1)][0])
    assert e["ecl"].iloc[i] == pytest.approx(p.pd12["0"] * p.lgd * 10_000 * p.ead_factor12["0"])
    # без оценённых коэффициентов — прежняя формула (EAD на дату отчёта)
    plain = ncl.RiskParameters(**{**p.__dict__, "ead_factor12": {}, "ead_factor_lifetime": {}})
    e0 = ncl.compute_ecl(df, plain, fd)
    assert e0["ecl"].iloc[i] == pytest.approx(p.pd12["0"] * p.lgd * 10_000)
    # дисконтированный вариант тоже умножает EAD на коэффициент
    zero = ncl.compute_ecl(df, p, fd, pd.Series({1: 0.0, 2: 0.0}))
    assert zero["ecl"].tolist() == pytest.approx(e["ecl"].tolist())


def test_ead_factor_by_segment_with_fallback():
    df = amortizing_fixture()
    p = ncl.estimate_parameters(df, "2012-01", "2012-12")
    p.ead_factor12_segments = {"0|0-6": 0.5}
    f12, fl = ncl.row_ead_factor(df, p)
    r = df.reset_index(drop=True)
    zero = (r["DPD_bucket"] == "0").to_numpy()
    assert f12[zero].tolist() == pytest.approx([0.5] * int(zero.sum()))
    assert fl[zero].tolist() == pytest.approx([p.ead_factor_lifetime["0"]] * int(zero.sum()))


def test_lgd_by_default_year():
    rows = []
    for loan, (ym, rec) in enumerate((("2012-03", 400.0), ("2012-06", 200.0), ("2013-02", 100.0)), start=1):
        y, m = map(int, ym.split("-"))
        nxt = f"{y}-{m + 1:02d}"
        rows.append(row(loan, ym, 5, bucket="90+", status="default", days=95, bal=1_000.0))
        rows.append(row(loan, nxt, 6, bucket="90+", status="written_off", days=125, bal=0.0, rec=rec,
                        wo_p=1_000.0 - rec))
    # открытое взыскание в оценку не входит
    rows.append(row(9, "2013-05", 5, bucket="90+", status="default", days=95, bal=1_000.0))
    p = ncl.estimate_parameters(make_df(rows), "2012-01", "2013-12")
    assert p.lgd_by_year == pytest.approx({"2012": 0.7, "2013": 0.9})
    assert p.lgd_by_year_obs == {"2012": 2, "2013": 1}


def test_parameters_roundtrip_with_ead_factor_and_lgd_by_year(tmp_path):
    from sqlalchemy import create_engine
    df = amortizing_fixture()
    res = ncl.run_ncl(df, "2012-01", "2012-12")
    res["parameters"].ead_factor12_segments = {"0|0-6": 0.9}
    res["parameters"].ead_factor_lifetime_segments = {"0|0-6": 0.7}
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    ncl.save_results(engine, res)
    loaded = ncl.load_results(engine)["parameters"]
    assert loaded == res["parameters"]
    assert loaded.lgd_by_year == {"2012": pytest.approx(0.6)}


def test_backtest_predicted_ead_uses_factor_and_reports_actual_lgd():
    raw = backtest_rows()
    # кредиты 11–13 амортизируются до дефолта: EAD при дефолте вдвое меньше среднего остатка
    for loan in (11, 12, 13):
        m = raw["loan_id"] == loan
        raw.loc[m & (raw["status"] == "active"), "balance_principal"] = 1_000.0
        raw.loc[m & (raw["status"] == "default"), "balance_principal"] = 500.0
    bt = ncl.backtest(ncl.prepare(raw), "2011-01", "2013-12", "2012-12").set_index("bucket")
    zero = bt.loc["0"]
    assert zero["ead_factor12"] == pytest.approx(0.5)
    assert zero["predicted_default_ead"] == pytest.approx(zero["predicted_defaults"] * 0.5 * 1_000.0)
    # взыскание по дефолтам горизонта не завершено → фактический LGD не определён
    assert np.isnan(zero["lgd_actual"])


def test_dashboard_shows_lgd_by_year_and_ead_factor():
    from credit_simulation.src.dashboard_app import lgd_text, param_rows
    p = ncl.estimate_parameters(amortizing_fixture(), "2012-01", "2012-12")
    assert "2012: 60.0% (1)" in lgd_text(p)
    rows = {r["bucket"]: r for r in param_rows(p)}
    assert rows["0"]["f12"] == pytest.approx(round(15_000 / 19_000, 3))
    assert rows["61-90"]["fl"] == 1.0


# ----------------------------------------------------------------------------
# Аудит У8: LGD по недавним дефолтам (point-in-time) в прогнозном ECL
# ----------------------------------------------------------------------------

def pit_rows():
    """Дефолты 2010 года взыскивают 50% EAD в 1-м месяце, дефолты 2012 года — 20%; EAD 1000."""
    rows = []
    loan = 0
    for ym, share in (("2010-03", 0.5), ("2010-04", 0.5), ("2012-02", 0.2), ("2012-03", 0.2)):
        loan += 1
        y, m = map(int, ym.split("-"))
        nxt = f"{y}-{m + 1:02d}"
        rows.append(row(loan, ym, 5, bucket="90+", status="default", days=95, bal=1000.0))
        rows.append(row(loan, nxt, 6, bucket="90+", status="written_off", days=125, bal=0.0, rec=1000.0 * share,
                        wo_p=1000.0 * (1 - share)))
    # живой кредит до конца 2013 года — строки Stage 1 для ECL и горизонт backtest
    for i, ym in enumerate(months(2010, 1, 48), start=1):
        rows.append(row(99, ym, i, bal=10_000.0))
    return make_df(rows)


def test_recent_recovery_curve_known_at_month():
    df = pit_rows()
    fd = ncl.first_defaults(df)
    ttc = ncl.estimate_parameters(df, "2010-01", "2012-12", fd).recovery_curve
    assert ttc == pytest.approx([0.35])
    t = ncl.ym_index
    curves = ncl.recent_recovery_curves(df, fd, np.array([t("2012-03"), t("2012-04"), t("2012-06")]), 12, ttc,
                                        min_obs=1)
    # на 2012-03 виден только 1-й месяц дефолта 2012-02 (дефолт 2012-03 ещё нет)
    assert curves[0] == pytest.approx([0.2])
    assert curves[1] == pytest.approx([0.2])
    assert curves[2] == pytest.approx([0.2])
    # недавних дефолтов меньше порога — расширяющееся окно (все дефолты, известные на месяц)
    wide = ncl.recent_recovery_curves(df, fd, np.array([t("2012-06")]), 12, ttc, min_obs=3)
    assert wide[0] == pytest.approx([0.35])
    # на 2011-06 недавних дефолтов нет, известны дефолты 2010 года
    early = ncl.recent_recovery_curves(df, fd, np.array([t("2011-06")]), 12, ttc, min_obs=1)
    assert early[0] == pytest.approx([0.5])
    # до первого известного взыскания — кривая TTC
    first = ncl.recent_recovery_curves(df, fd, np.array([t("2010-02")]), 12, ttc, min_obs=1)
    assert first[0] == pytest.approx([0.35])


def test_forward_looking_ecl_uses_recent_lgd():
    df = pit_rows()
    fd = ncl.first_defaults(df)
    p = ncl.estimate_parameters(df, "2010-01", "2012-12", fd)
    p.pd12 = {b: 0.05 for b in ncl.PERFORMING_BUCKETS}  # живой кредит не дефолтит — PD задаём явно
    macro = pd.Series(10.0, index=range(ncl.ym_index("2009-01"), ncl.ym_index("2014-01")))
    p.forward_looking = {**fl_dict(0.0), "lgd_recent_months": 12, "lgd_min_obs": 1}
    e = ncl.compute_ecl(df, p, fd, macro=macro)
    r = df.reset_index(drop=True)
    live = (r["loan_id"] == 99).to_numpy()
    mi = r["mi"].to_numpy()
    i_2012 = int(np.flatnonzero(live & (mi == ncl.ym_index("2012-06")))[0])
    i_2011 = int(np.flatnonzero(live & (mi == ncl.ym_index("2011-06")))[0])
    pd12 = 0.05
    assert e["ecl"].iloc[i_2012] == pytest.approx(pd12 * 0.8 * 10_000 * p.ead_factor12["0"])
    assert e["ecl"].iloc[i_2011] == pytest.approx(pd12 * 0.5 * 10_000 * p.ead_factor12["0"])
    # без lgd_recent_months — LGD окна (TTC)
    p.forward_looking = fl_dict(0.0)
    e0 = ncl.compute_ecl(df, p, fd, macro=macro)
    assert e0["ecl"].iloc[i_2012] == pytest.approx(pd12 * 0.65 * 10_000 * p.ead_factor12["0"])
    # с дисконтированием при нулевой ставке — то же, что без него
    p.forward_looking = {**fl_dict(0.0), "lgd_recent_months": 12, "lgd_min_obs": 1}
    z = ncl.compute_ecl(df, p, fd, pd.Series(0.0, index=df["loan_id"].unique()), macro=macro)
    assert z["ecl"].tolist() == pytest.approx(e["ecl"].tolist())


def test_scenario_settings_lgd_recent_months():
    from credit_simulation.src.utils.settings import load_ncl_scenarios
    sc = load_ncl_scenarios(ncl.SCENARIOS_PATH)
    assert sc.lgd_recent_months == 24
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        ScenarioSettings(**{**scen().model_dump(), "lgd_recent_months": 0})
    assert ScenarioSettings(**{**scen().model_dump(), "lgd_recent_months": None}).lgd_recent_months is None


def test_forward_looking_settings_store_lgd_recent(tmp_path):
    from sqlalchemy import create_engine
    df = pit_rows()
    macro = pd.Series(10.0, index=range(ncl.ym_index("2009-01"), ncl.ym_index("2014-01")))
    sc = scen().model_copy(update={"lgd_recent_months": 12})
    res = ncl.run_ncl(df, "2010-01", "2012-12", scenarios=sc, macro=macro)
    fl = res["parameters"].forward_looking
    assert fl["lgd_recent_months"] == 12
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    ncl.save_results(engine, res)
    assert ncl.load_results(engine)["parameters"] == res["parameters"]


def test_backtest_reports_recent_lgd():
    df = pit_rows()
    macro = pd.Series(10.0, index=range(ncl.ym_index("2009-01"), ncl.ym_index("2014-01")))
    sc = scen().model_copy(update={"lgd_recent_months": 12})
    bt = ncl.backtest(df, "2010-01", "2012-12", "2012-06", sc, macro).set_index("bucket")
    assert "lgd_fl" in bt.columns
    assert 0.0 <= bt.loc["всего", "lgd_fl"] <= 1.0


def test_dashboard_text_mentions_recent_lgd():
    from credit_simulation.src.dashboard_app import forward_looking_text
    p = params()
    p.forward_looking = {**fl_dict(0.1), "lgd_recent_months": 24}
    assert "последних 24 мес." in forward_looking_text(p)
    p.forward_looking = fl_dict(0.1)
    assert "TTC" in forward_looking_text(p)
