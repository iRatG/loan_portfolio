"""Риск-метрики портфеля по ``credit_fact_history``.

Определения — спека ``risk-analytics`` (openspec). Эти функции — единственный
источник метрик: их используют CLI, дашборд и проверка ``validation``.

Запуск из корня проекта::

    python -m credit_simulation.src.analysis_risk_module2 [--plots] [--plotly] [--start 2010-01 --end 2015-12]
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import List, Optional, Tuple

import matplotlib
import pandas as pd
from sqlalchemy import create_engine, text

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import plotly.express as px  # noqa: E402
import plotly.graph_objects as go  # noqa: E402

BUCKETS = ["0", "1-30", "31-60", "61-90", "90+"]
BUCKET_ORDER = {b: i for i, b in enumerate(BUCKETS)}
DELINQUENT = ["1-30", "31-60", "61-90"]

FACT_COLUMNS = [
    "loan_id", "period_month", "MOB", "DPD_bucket", "overdue_days", "balance_principal",
    "overdue_principal", "overdue_interest", "interest_scheduled", "scheduled_payment",
    "actual_payment", "status",
]


# ----------------------------------------------------------------------------
# Загрузка и период
# ----------------------------------------------------------------------------

def load_facts(conn_str: str, columns: Optional[List[str]] = None) -> pd.DataFrame:
    """Загрузить факт; ``period_month`` приводится к первому числу месяца."""
    cols = ", ".join(columns or FACT_COLUMNS)
    engine = create_engine(conn_str, future=True)
    with engine.begin() as conn:
        df = pd.read_sql(text(f"SELECT {cols} FROM credit_fact_history"), conn, parse_dates=["period_month"])
    df["period_month"] = df["period_month"].dt.to_period("M").dt.to_timestamp()
    return df


def load_issues(conn_str: str) -> pd.DataFrame:
    engine = create_engine(conn_str, future=True)
    with engine.begin() as conn:
        return pd.read_sql(
            text("SELECT loan_id, cohort_month, loan_amount, interest_rate, term_months FROM loan_issue"),
            conn,
            parse_dates=["cohort_month"],
        )


def month_start(value: str) -> pd.Timestamp:
    return pd.to_datetime(value + "-01").to_period("M").to_timestamp()


def trim_period(df: pd.DataFrame, start_ym: Optional[str], end_ym: Optional[str],
                col: str = "period_month") -> pd.DataFrame:
    """Оставить месяцы в включительном диапазоне YYYY-MM (метрики считаются до обрезки)."""
    if df.empty or col not in df.columns:
        return df
    out = df
    if start_ym:
        out = out[out[col] >= month_start(start_ym)]
    if end_ym:
        out = out[out[col] <= month_start(end_ym)]
    return out.reset_index(drop=True)


def with_prev_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Добавить бакет и статус предыдущей строки того же кредита."""
    if "prev_bucket" in df.columns:
        return df
    d = df.sort_values(["loan_id", "period_month"]).copy()
    g = d.groupby("loan_id", sort=False)
    d["prev_bucket"] = g["DPD_bucket"].shift(1)
    d["prev_status"] = g["status"].shift(1)
    return d


# ----------------------------------------------------------------------------
# Метрики
# ----------------------------------------------------------------------------

def compute_bucket_distribution(df: pd.DataFrame) -> pd.DataFrame:
    """Количество и доля строк месяца по DPD-бакетам."""
    g = df.groupby(["period_month", "DPD_bucket"]).size().rename("cnt").reset_index()
    g["share"] = g["cnt"] / g.groupby("period_month")["cnt"].transform("sum")
    return g.sort_values(["period_month", "DPD_bucket"]).reset_index(drop=True)


def compute_roll_rates(df: pd.DataFrame) -> pd.DataFrame:
    """Матрица переходов «бакет прошлой строки → бакет текущей» по месяцам."""
    d = with_prev_rows(df).dropna(subset=["prev_bucket"])
    g = d.groupby(["period_month", "prev_bucket", "DPD_bucket"]).size().rename("cnt").reset_index()
    g["rate"] = g["cnt"] / g.groupby(["period_month", "prev_bucket"])["cnt"].transform("sum")
    return g.sort_values(["period_month", "prev_bucket", "DPD_bucket"]).reset_index(drop=True)


def compute_cure_rates(df: pd.DataFrame) -> pd.DataFrame:
    """Cure rate: из 1-30/31-60/61-90 прошлого месяца в "0" / все, кто был в этих бакетах."""
    d = with_prev_rows(df)
    d = d[d["prev_bucket"].isin(DELINQUENT)]
    g = d.assign(cured=d["DPD_bucket"] == "0").groupby("period_month").agg(
        delinquent_prev=("cured", "size"), cured=("cured", "sum")
    ).reset_index()
    g["cure_rate"] = g["cured"] / g["delinquent_prev"]
    return g


def compute_default_rate(df: pd.DataFrame) -> pd.DataFrame:
    """Default rate: новые дефолты месяца / кредиты, активные на конец прошлого месяца."""
    d = with_prev_rows(df)
    d = d[d["prev_status"] == "active"]
    g = d.assign(new_default=d["status"] == "default").groupby("period_month").agg(
        active_prev=("new_default", "size"), new_defaults=("new_default", "sum")
    ).reset_index()
    g["default_rate"] = (g["new_defaults"] / g["active_prev"]).fillna(0.0)
    return g


def compute_payment_ratios(df: pd.DataFrame) -> pd.DataFrame:
    """Платёжная дисциплина: суммы платежей и доля собранного от планового.

    ``actual_vs_scheduled`` = Σ min(actual, scheduled) / Σ scheduled по строкам с графиком
    (scheduled_payment > 0): досрочные погашения и взыскания её не завышают.
    """
    capped = df["actual_payment"].clip(upper=df["scheduled_payment"]).where(df["scheduled_payment"] > 0, 0.0)
    g = df.assign(collected_in_schedule=capped).groupby("period_month").agg(
        scheduled_sum=("scheduled_payment", "sum"),
        actual_sum=("actual_payment", "sum"),
        collected_in_schedule=("collected_in_schedule", "sum"),
        interest_scheduled_sum=("interest_scheduled", "sum"),
        overdue_interest_sum=("overdue_interest", "sum"),
        overdue_principal_sum=("overdue_principal", "sum"),
    ).reset_index()
    g["actual_vs_scheduled"] = (g["collected_in_schedule"] / g["scheduled_sum"].where(g["scheduled_sum"] > 0)).fillna(0.0)
    return g


def compute_vintage_pd(df: pd.DataFrame, issues: pd.DataFrame, months: int = 12) -> pd.DataFrame:
    """Vintage PD: доля кредитов когорты выдачи с первым дефолтом на MOB 0 … months−1."""
    first_def = df[df["status"] == "default"].groupby("loan_id")["MOB"].min()
    early = set(first_def[first_def < months].index)
    v = issues[["loan_id", "cohort_month"]].copy()
    v["cohort_month"] = pd.to_datetime(v["cohort_month"]).dt.to_period("M").dt.to_timestamp()
    v["defaulted"] = v["loan_id"].isin(early)
    out = v.groupby("cohort_month").agg(loans=("loan_id", "size"), defaults=("defaulted", "sum")).reset_index()
    out[f"vintage_pd_{months}m"] = out["defaults"] / out["loans"]
    return out


def compute_par_and_stage(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """PAR30/60/90 и прокси стадий IFRS9 — доли остатка тела по DPD."""
    days = df["overdue_days"]
    bal = df["balance_principal"]
    d = pd.DataFrame({
        "period_month": df["period_month"],
        "bal": bal,
        "b30": bal.where(days >= 30, 0.0),
        "b60": bal.where(days >= 60, 0.0),
        "b90": bal.where(days >= 90, 0.0),
    })
    g = d.groupby("period_month").sum().reset_index()
    denom = g["bal"].clip(lower=1.0)
    par = pd.DataFrame({
        "period_month": g["period_month"],
        "par30": g["b30"] / denom,
        "par60": g["b60"] / denom,
        "par90": g["b90"] / denom,
    })
    stage = pd.DataFrame({
        "period_month": g["period_month"],
        "stage1": (g["bal"] - g["b30"]) / denom,
        "stage2": (g["b30"] - g["b90"]) / denom,
        "stage3": g["b90"] / denom,
    })
    return par, stage


def compute_summary_kpis(df: pd.DataFrame, bucket_dist: pd.DataFrame, cure: pd.DataFrame,
                         default_r: pd.DataFrame, pay: pd.DataFrame) -> pd.DataFrame:
    base = df.groupby("period_month").agg(
        loans_cnt=("loan_id", "nunique"),
        bal_sum=("balance_principal", "sum"),
        ovd_pr_sum=("overdue_principal", "sum"),
        ovd_int_sum=("overdue_interest", "sum"),
    ).reset_index()
    piv = bucket_dist.pivot(index="period_month", columns="DPD_bucket", values="share").fillna(0.0)
    piv = piv.rename_axis(None, axis=1).reset_index().rename(columns={
        "0": "share_0", "1-30": "share_1_30", "31-60": "share_31_60", "61-90": "share_61_90", "90+": "share_90p",
    })
    out = (
        base.merge(piv, on="period_month", how="left")
        .merge(cure[["period_month", "cure_rate"]], on="period_month", how="left")
        .merge(default_r[["period_month", "default_rate"]], on="period_month", how="left")
        .merge(pay, on="period_month", how="left")
    )
    return out.sort_values("period_month").reset_index(drop=True)


def compute_all(df: pd.DataFrame, issues: pd.DataFrame) -> dict:
    """Все метрики по полному факту (переходы считаются до обрезки периода)."""
    df = with_prev_rows(df)
    bucket_dist = compute_bucket_distribution(df)
    cure = compute_cure_rates(df)
    default_r = compute_default_rate(df)
    pay = compute_payment_ratios(df)
    par, stage = compute_par_and_stage(df)
    return {
        "bucket_distribution": bucket_dist,
        "roll_rates": compute_roll_rates(df),
        "cure_rates": cure,
        "default_rates": default_r,
        "payment_ratios": pay,
        "vintage_pd_12m": compute_vintage_pd(df, issues),
        "par": par,
        "stage_mix": stage,
        "summary_monthly": compute_summary_kpis(df, bucket_dist, cure, default_r, pay),
    }


def trim_all(metrics: dict, start_ym: Optional[str], end_ym: Optional[str]) -> dict:
    out = {}
    for name, frame in metrics.items():
        col = "cohort_month" if name == "vintage_pd_12m" else "period_month"
        out[name] = trim_period(frame, start_ym, end_ym, col)
    return out


# ----------------------------------------------------------------------------
# Графики и интерпретация
# ----------------------------------------------------------------------------

def _save_line(out: Path, x, ys: dict, title: str, fname: str) -> None:
    plt.figure(figsize=(10, 4))
    for label, y in ys.items():
        plt.plot(x, y, label=label)
    plt.title(title)
    plt.grid(True, alpha=0.3)
    if len(ys) > 1:
        plt.legend()
    plt.tight_layout()
    plt.savefig(out / fname, dpi=150)
    plt.close()


def make_plots(m: dict, outdir: Path) -> None:
    bd = m["bucket_distribution"]
    pivot = bd.pivot(index="period_month", columns="DPD_bucket", values="share").fillna(0)
    cols = [c for c in BUCKETS if c in pivot.columns]
    plt.figure(figsize=(10, 5))
    plt.stackplot(pivot.index, [pivot[c] for c in cols], labels=cols, alpha=0.85)
    plt.legend(loc="upper left", fontsize=8)
    plt.title("Распределение портфеля по бакетам DPD")
    plt.grid(True, alpha=0.3)
    plt.tight_layout()
    plt.savefig(outdir / "risk_plot_bucket_distribution.png", dpi=150)
    plt.close()

    roll = m["roll_rates"]
    for prev in [b for b in BUCKETS if b in set(roll["prev_bucket"])]:
        sub = roll[roll["prev_bucket"] == prev].pivot(index="period_month", columns="DPD_bucket", values="rate").fillna(0)
        fname = f"risk_plot_roll_rate_from_{prev.replace('+', 'plus')}.png"
        _save_line(outdir, sub.index, {f"→ {c}": sub[c] for c in sub.columns}, f"Roll-rate из бакета {prev}", fname)

    cure, dr, pay = m["cure_rates"], m["default_rates"], m["payment_ratios"]
    _save_line(outdir, cure["period_month"], {"cure": cure["cure_rate"]}, "Cure rate", "risk_plot_cure_rate.png")
    _save_line(outdir, dr["period_month"], {"default": dr["default_rate"]}, "Default rate (месячный)", "risk_plot_default_rate.png")
    _save_line(outdir, pay["period_month"], {"actual/scheduled": pay["actual_vs_scheduled"]},
               "Фактические платежи к плановым", "risk_plot_actual_vs_scheduled.png")
    v = m["vintage_pd_12m"]
    _save_line(outdir, v["cohort_month"], {"PD 12m": v["vintage_pd_12m"]}, "Vintage PD 12m", "risk_plot_vintage_pd_12m.png")
    par = m["par"]
    _save_line(outdir, par["period_month"], {"PAR30": par["par30"], "PAR60": par["par60"], "PAR90": par["par90"]},
               "PAR 30/60/90 (по остатку)", "risk_plot_par.png")
    st = m["stage_mix"]
    plt.figure(figsize=(10, 5))
    plt.stackplot(st["period_month"], st["stage1"], st["stage2"], st["stage3"],
                  labels=["Stage 1", "Stage 2", "Stage 3"], alpha=0.85)
    plt.title("IFRS9 Stage mix (прокси)")
    plt.legend(loc="upper left", fontsize=8)
    plt.grid(True, alpha=0.3)
    plt.tight_layout()
    plt.savefig(outdir / "risk_plot_stage_mix.png", dpi=150)
    plt.close()


def make_plotly(m: dict, outdir: Path) -> None:
    bd, cure, dr, pay = m["bucket_distribution"], m["cure_rates"], m["default_rates"], m["payment_ratios"]
    px.area(bd, x="period_month", y="share", color="DPD_bucket", title="DPD bucket distribution").write_html(
        str(outdir / "risk_bucket_distribution.html"))
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=cure["period_month"], y=cure["cure_rate"], name="Cure"))
    fig.add_trace(go.Scatter(x=dr["period_month"], y=dr["default_rate"], name="Default"))
    fig.add_trace(go.Scatter(x=pay["period_month"], y=pay["actual_vs_scheduled"], name="Actual/Scheduled", yaxis="y2"))
    fig.update_layout(title="Cure / Default / Payment ratios", yaxis2=dict(overlaying="y", side="right"))
    fig.write_html(str(outdir / "risk_cure_default_payment.html"))


def interpretation(m: dict, alert_90p: float, alert_cure: float) -> List[str]:
    bd = m["bucket_distribution"]
    last = bd["period_month"].max()
    share_90 = float(bd.loc[(bd["period_month"] == last) & (bd["DPD_bucket"] == "90+"), "share"].sum())

    def last_value(frame: pd.DataFrame, col: str) -> float:
        row = frame[frame["period_month"] == last]
        return float(row[col].iloc[0]) if len(row) else 0.0

    cure_last = last_value(m["cure_rates"], "cure_rate")
    alerts = []
    if share_90 > alert_90p:
        alerts.append(f"ALERT: Доля 90+ ({share_90:.2%}) выше порога {alert_90p:.2%}")
    if cure_last < alert_cure:
        alerts.append(f"ALERT: Cure rate ({cure_last:.2%}) ниже порога {alert_cure:.2%}")
    return [
        f"Период: {last.date()}",
        f"Доля 90+ в портфеле: {share_90:.2%}",
        f"PAR90: {last_value(m['par'], 'par90'):.2%}",
        f"Default rate (месячный): {last_value(m['default_rates'], 'default_rate'):.2%}",
        f"Cure rate: {cure_last:.2%}",
        f"Actual/Scheduled: {last_value(m['payment_ratios'], 'actual_vs_scheduled'):.2f}",
        *(alerts or ["ALERTS: OK"]),
    ]


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Риск-метрики по credit_fact_history")
    parser.add_argument("--conn", default="sqlite:///credit_sim.db")
    parser.add_argument("--outdir", default="logs")
    parser.add_argument("--plots", action="store_true", help="PNG-графики и risk_interpretation.txt")
    parser.add_argument("--plotly", action="store_true", help="Интерактивные HTML")
    parser.add_argument("--alert_90p", type=float, default=0.15)
    parser.add_argument("--alert_cure", type=float, default=0.05)
    parser.add_argument("--start", default="2010-01")
    parser.add_argument("--end", default="2015-12")
    args = parser.parse_args(argv)

    df = load_facts(args.conn)
    if df.empty:
        print("credit_fact_history пуста. Запустите модуль 2.")
        return
    metrics = trim_all(compute_all(df, load_issues(args.conn)), args.start, args.end)

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    for name, frame in metrics.items():
        frame.to_csv(outdir / f"risk_{name}.csv", index=False)
    summary = metrics["summary_monthly"]
    if not summary.empty:
        summary.tail(1).to_csv(outdir / "risk_summary_last.csv", index=False)
    print("Saved CSV to", outdir)

    if args.plots:
        make_plots(metrics, outdir)
        lines = interpretation(metrics, args.alert_90p, args.alert_cure)
        (outdir / "risk_interpretation.txt").write_text("\n".join(lines), encoding="utf-8")
        print("\n".join(lines))
    if args.plotly:
        make_plotly(metrics, outdir)


if __name__ == "__main__":
    main()
