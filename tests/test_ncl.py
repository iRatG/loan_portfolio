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
    # открытый дефолт — в кривую не входит
    rows.append(row(3, "2012-01", 1, bucket="90+", status="default", days=90))
    rows.append(row(3, "2012-02", 2, bucket="90+", status="default", days=120, rec=900.0))
    p = ncl.estimate_parameters(make_df(rows), "2012-01", "2012-12")
    assert p.defaults_for_lgd == 2
    assert p.recovery_curve == pytest.approx([0.2, 0.1])
    assert p.lgd == pytest.approx(0.7)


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
