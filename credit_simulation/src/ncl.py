"""Модуль 3: параметры риска, резервы ECL, NCL и Cost of Risk.

Методология — спека ``ncl-cost-of-risk`` и design.md change ``ncl-module`` (openspec).

Запуск из корня проекта::

    python -m credit_simulation.src.ncl [--start 2010-01 --end 2015-12] [--outdir logs]
"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

PERFORMING_BUCKETS = ["0", "1-30", "31-60", "61-90"]
PROJECT_ROOT = Path(__file__).resolve().parents[2]
NCL_TABLES = ("ncl_monthly", "ncl_annual", "ncl_parameters")
MONTHLY_COLUMNS = [
    "period_month", "gross", "reserve", "write_offs", "recoveries", "s3_ead", "s3_reserve", "new_defaults",
    "new_default_ead", "provision_charge", "cor_annualized", "coverage", "stage2_share", "stage3_share",
    "stage3_coverage",
]
ANNUAL_COLUMNS = [
    "year", "provision_charge", "write_offs", "recoveries", "avg_gross", "new_defaults", "new_default_ead",
    "reserve_end", "coverage_end", "stage3_share_end", "stage3_coverage_end", "cor", "ncl_rate",
]
NCL_COLUMNS = [
    "loan_id", "period_month", "MOB", "DPD_bucket", "overdue_days", "status",
    "balance_principal", "overdue_interest", "recovery_amount", "write_off_principal", "write_off_interest",
]


@dataclass
class RiskParameters:
    """Параметры риска, оценённые на данных (TTC)."""

    window_start: str
    window_end: str
    pd12: Dict[str, float]
    pd_lifetime: Dict[str, float]
    pd_observations: Dict[str, int]
    recovery_curve: List[float]
    lgd: float
    defaults_for_lgd: int

    @property
    def recovery_tail(self) -> np.ndarray:
        """tail[k] = Σ_{j>k} R(j), k = 0 … W; за пределами W — 0."""
        r = np.array(self.recovery_curve, dtype=float)
        tail = np.concatenate([np.cumsum(r[::-1])[::-1], [0.0]])
        return tail


# ----------------------------------------------------------------------------
# Подготовка данных
# ----------------------------------------------------------------------------

def load_facts(engine: Engine) -> pd.DataFrame:
    with engine.begin() as conn:
        df = pd.read_sql(text(f"SELECT {', '.join(NCL_COLUMNS)} FROM credit_fact_history"), conn)
    return prepare(df)


def prepare(df: pd.DataFrame) -> pd.DataFrame:
    """Добавить индекс месяца ``mi`` (год·12 + месяц − 1) и отсортировать."""
    df = df.copy()
    pm = pd.to_datetime(df["period_month"])
    df["mi"] = (pm.dt.year * 12 + pm.dt.month - 1).astype(int)
    return df.sort_values(["loan_id", "MOB"]).reset_index(drop=True)


def ym_index(ym: str) -> int:
    y, m = ym.split("-")
    return int(y) * 12 + int(m) - 1


def index_to_ym(mi: int) -> str:
    return f"{mi // 12:04d}-{mi % 12 + 1:02d}"


def index_to_month(mi: pd.Series) -> pd.Series:
    return pd.to_datetime({"year": mi // 12, "month": mi % 12 + 1, "day": 1})


def first_defaults(df: pd.DataFrame) -> pd.DataFrame:
    """Строка первого дефолта каждого кредита: месяц, MOB и EAD."""
    d = df[df["status"] == "default"].groupby("loan_id", sort=False).first()
    return pd.DataFrame({
        "default_mi": d["mi"],
        "default_mob": d["MOB"],
        "ead": d["balance_principal"] + d["overdue_interest"],
    })


# ----------------------------------------------------------------------------
# Оценка параметров
# ----------------------------------------------------------------------------

def estimate_pd(df: pd.DataFrame, fd: pd.DataFrame, start_mi: int, end_mi: int) -> tuple:
    act = df[(df["status"] == "active") & df["mi"].between(start_mi, end_mi)]
    dmi = act["loan_id"].map(fd["default_mi"])
    within12 = (dmi > act["mi"]) & (dmi <= act["mi"] + 12)
    ever = dmi > act["mi"]
    g = pd.DataFrame({"b": act["DPD_bucket"], "w": within12, "e": ever}).groupby("b").agg(
        n=("w", "size"), pd12=("w", "mean"), pdl=("e", "mean"))
    pd12, pdl, n = {}, {}, {}
    for b in PERFORMING_BUCKETS:
        if b in g.index:
            pd12[b], pdl[b], n[b] = float(g.at[b, "pd12"]), float(g.at[b, "pdl"]), int(g.at[b, "n"])
        else:
            pd12[b], pdl[b], n[b] = 0.0, 0.0, 0
    return pd12, pdl, n


def estimate_recovery(df: pd.DataFrame, fd: pd.DataFrame, start_mi: int, end_mi: int) -> tuple:
    """Кривая R(j) по дефолтам окна с завершённым взысканием."""
    last_status = df.groupby("loan_id", sort=False)["status"].last()
    in_window = fd[fd["default_mi"].between(start_mi, end_mi) & (fd["ead"] > 0)]
    closed = in_window[last_status.reindex(in_window.index).isin(["written_off", "repaid"])]
    if closed.empty:
        return [], 1.0, 0
    rows = df[df["loan_id"].isin(closed.index)]
    j = rows["MOB"] - rows["loan_id"].map(closed["default_mob"])
    rows = rows.assign(j=j, share=rows["recovery_amount"] / rows["loan_id"].map(closed["ead"]))
    rows = rows[rows["j"] >= 1]
    curve_sum = rows.groupby("j")["share"].sum()
    w = int(curve_sum.index.max())
    curve = [float(curve_sum.get(k, 0.0)) / len(closed) for k in range(1, w + 1)]
    return curve, float(1.0 - sum(curve)), int(len(closed))


def estimate_parameters(df: pd.DataFrame, start: str, end: str, fd: Optional[pd.DataFrame] = None) -> RiskParameters:
    fd = first_defaults(df) if fd is None else fd
    s, e = ym_index(start), ym_index(end)
    pd12, pdl, n = estimate_pd(df, fd, s, e)
    curve, lgd, ndef = estimate_recovery(df, fd, s, e)
    return RiskParameters(start, end, pd12, pdl, n, curve, lgd, ndef)


# ----------------------------------------------------------------------------
# ECL и агрегаты
# ----------------------------------------------------------------------------

def compute_ecl(df: pd.DataFrame, params: RiskParameters, fd: pd.DataFrame) -> pd.DataFrame:
    """Стадия и ECL каждой строки факта."""
    ead = df["balance_principal"] + df["overdue_interest"]
    s3 = (df["overdue_days"] >= 90) | (df["status"] == "default")
    s2 = ~s3 & (df["overdue_days"] >= 30)
    stage = np.where(s3, 3, np.where(s2, 2, 1))

    pd12 = df["DPD_bucket"].map(params.pd12).fillna(0.0)
    pdl = df["DPD_bucket"].map(params.pd_lifetime).fillna(0.0)
    ecl = np.where(stage == 1, pd12 * params.lgd * ead, pdl * params.lgd * ead)

    tail = params.recovery_tail
    k = (df["MOB"] - df["loan_id"].map(fd["default_mob"])).fillna(0).clip(lower=0).astype(int)
    k = k.clip(upper=len(tail) - 1)
    ead_def = df["loan_id"].map(fd["ead"]).fillna(ead)
    ecl_s3 = np.maximum(0.0, ead - ead_def * tail[k.to_numpy()])
    ecl = np.where(stage == 3, ecl_s3, ecl)

    return pd.DataFrame({"mi": df["mi"], "stage": stage, "ead": ead, "ecl": ecl,
                         "balance": df["balance_principal"],
                         "write_off": df["write_off_principal"] + df["write_off_interest"],
                         "recovery": df["recovery_amount"]})


def monthly_ncl(ecl: pd.DataFrame, fd: pd.DataFrame) -> pd.DataFrame:
    e = ecl.assign(
        s3_ead=np.where(ecl["stage"] == 3, ecl["ead"], 0.0),
        s3_ecl=np.where(ecl["stage"] == 3, ecl["ecl"], 0.0),
        s2_bal=np.where(ecl["stage"] == 2, ecl["balance"], 0.0),
        s3_bal=np.where(ecl["stage"] == 3, ecl["balance"], 0.0),
    )
    g = e.groupby("mi").agg(
        gross=("balance", "sum"), reserve=("ecl", "sum"), write_offs=("write_off", "sum"),
        recoveries=("recovery", "sum"), s3_ead=("s3_ead", "sum"), s3_reserve=("s3_ecl", "sum"),
        s2_bal=("s2_bal", "sum"), s3_bal=("s3_bal", "sum"),
    )
    full = pd.RangeIndex(int(g.index.min()), int(g.index.max()) + 1, name="mi")
    g = g.reindex(full, fill_value=0.0)
    nd = fd.groupby("default_mi").agg(new_defaults=("ead", "size"), new_default_ead=("ead", "sum"))
    g = g.join(nd, how="left").fillna({"new_defaults": 0, "new_default_ead": 0.0})

    g["provision_charge"] = g["reserve"].diff().fillna(g["reserve"]) + g["write_offs"]
    avg_gross = (g["gross"].shift(1, fill_value=0.0) + g["gross"]) / 2
    g["cor_annualized"] = (g["provision_charge"] * 12 / avg_gross.where(avg_gross > 0)).fillna(0.0)
    g["coverage"] = (g["reserve"] / g["gross"].where(g["gross"] > 0)).fillna(0.0)
    g["stage2_share"] = (g["s2_bal"] / g["gross"].where(g["gross"] > 0)).fillna(0.0)
    g["stage3_share"] = (g["s3_bal"] / g["gross"].where(g["gross"] > 0)).fillna(0.0)
    g["stage3_coverage"] = (g["s3_reserve"] / g["s3_ead"].where(g["s3_ead"] > 0)).fillna(0.0)
    g = g.reset_index()
    g.insert(0, "period_month", index_to_month(g["mi"]))
    return g.drop(columns=["s2_bal", "s3_bal"])


def annual_ncl(monthly: pd.DataFrame) -> pd.DataFrame:
    m = monthly.assign(year=monthly["period_month"].dt.year)
    a = m.groupby("year").agg(
        provision_charge=("provision_charge", "sum"), write_offs=("write_offs", "sum"),
        recoveries=("recoveries", "sum"), avg_gross=("gross", "mean"),
        new_defaults=("new_defaults", "sum"), new_default_ead=("new_default_ead", "sum"),
        reserve_end=("reserve", "last"), coverage_end=("coverage", "last"),
        stage3_share_end=("stage3_share", "last"), stage3_coverage_end=("stage3_coverage", "last"),
    ).reset_index()
    a["cor"] = a["provision_charge"] / a["avg_gross"].where(a["avg_gross"] > 0)
    a["ncl_rate"] = a["write_offs"] / a["avg_gross"].where(a["avg_gross"] > 0)
    return a


def run_ncl(df: pd.DataFrame, start: str, end: str) -> dict:
    """Полный расчёт: параметры, помесячные и годовые показатели в окне [start, end]."""
    fd = first_defaults(df)
    params = estimate_parameters(df, start, end, fd)
    monthly = monthly_ncl(compute_ecl(df, params, fd), fd)
    s, e = ym_index(start), ym_index(end)
    monthly = monthly[monthly["mi"].between(s, e)].drop(columns=["mi"]).reset_index(drop=True)
    return {"parameters": params, "monthly": monthly, "annual": annual_ncl(monthly)}


# ----------------------------------------------------------------------------
# Проверка вне выборки
# ----------------------------------------------------------------------------

class HorizonUnavailable(ValueError):
    """В данных нет 12 месяцев после даты backtest."""


def backtest(df: pd.DataFrame, start: str, end: str, asof: str) -> pd.DataFrame:
    """PD12, оценённая по данным до ``asof``, против фактических дефолтов следующих 12 месяцев.

    Окно оценки PD — от ``start`` до asof−12 (исход наблюдений полностью виден к asof);
    LGD — по дефолтам с завершённым к asof взысканием. Для сравнения выводится PD12,
    оценённая на всём окне ``start`` … ``end`` (in-sample).
    """
    t = ym_index(asof)
    if int(df["mi"].max()) < t + 12:
        raise HorizonUnavailable(f"В данных нет 12 месяцев после {asof}: последний месяц {index_to_ym(int(df['mi'].max()))}")
    known = df[df["mi"] <= t]
    oos = estimate_parameters(known, start, index_to_ym(t - 12))
    fd_full = first_defaults(df)
    full = estimate_parameters(df, start, end, fd_full)

    snap = df[(df["mi"] == t) & (df["status"] == "active")]
    dmi = snap["loan_id"].map(fd_full["default_mi"])
    defaulted = (dmi > t) & (dmi <= t + 12)
    pd12 = snap["DPD_bucket"].map(oos.pd12).fillna(0.0)
    ead_t = snap["balance_principal"] + snap["overdue_interest"]
    frame = pd.DataFrame({
        "bucket": snap["DPD_bucket"],
        "loans": 1,
        "predicted_defaults": pd12,
        "actual_defaults": defaulted.astype(int),
        "predicted_default_ead": pd12 * ead_t,
        "actual_default_ead": snap["loan_id"].map(fd_full["ead"]).where(defaulted, 0.0),
        "ead_t": ead_t,
    })
    g = frame.groupby("bucket").sum().reindex(PERFORMING_BUCKETS, fill_value=0)
    g.loc["всего"] = g.sum()
    g["pd12_out_of_sample"] = [oos.pd12[b] for b in PERFORMING_BUCKETS] + [np.nan]
    g["pd12_in_sample"] = [full.pd12[b] for b in PERFORMING_BUCKETS] + [np.nan]
    g["actual_default_rate"] = g["actual_defaults"] / g["loans"].where(g["loans"] > 0)
    g["actual_to_predicted"] = g["actual_defaults"] / g["predicted_defaults"].where(g["predicted_defaults"] > 0)
    g["actual_to_predicted_ead"] = g["actual_default_ead"] / g["predicted_default_ead"].where(
        g["predicted_default_ead"] > 0)
    g["lgd_out_of_sample"] = oos.lgd
    g["lgd_in_sample"] = full.lgd
    g = g.reset_index()
    g.insert(0, "asof", asof)
    g["pd_window"] = f"{oos.window_start}..{oos.window_end}"
    return g[["asof", "bucket", "loans", "pd12_out_of_sample", "pd12_in_sample", "predicted_defaults",
              "actual_defaults", "actual_default_rate", "actual_to_predicted", "predicted_default_ead",
              "actual_default_ead", "actual_to_predicted_ead", "lgd_out_of_sample", "lgd_in_sample", "pd_window"]]


# ----------------------------------------------------------------------------
# Хранение результатов в базе
# ----------------------------------------------------------------------------

def parameters_to_rows(p: RiskParameters) -> pd.DataFrame:
    rows = [("window_start", p.window_start, None, None), ("window_end", p.window_end, None, None),
            ("lgd", "all", p.lgd, p.defaults_for_lgd)]
    for b in PERFORMING_BUCKETS:
        rows.append(("pd12", b, p.pd12[b], p.pd_observations[b]))
        rows.append(("pd_lifetime", b, p.pd_lifetime[b], p.pd_observations[b]))
    rows += [("recovery", str(j), r, p.defaults_for_lgd) for j, r in enumerate(p.recovery_curve, start=1)]
    return pd.DataFrame(rows, columns=["parameter", "key", "value", "observations"])


def parameters_from_rows(df: pd.DataFrame) -> RiskParameters:
    def by_key(name: str) -> pd.DataFrame:
        return df[df["parameter"] == name].set_index("key")

    pd12, pdl, lgd = by_key("pd12"), by_key("pd_lifetime"), by_key("lgd")
    rec = by_key("recovery")
    rec = rec.set_index(rec.index.astype(int)).sort_index()
    return RiskParameters(
        window_start=str(by_key("window_start").index[0]),
        window_end=str(by_key("window_end").index[0]),
        pd12={b: float(pd12.at[b, "value"]) for b in PERFORMING_BUCKETS},
        pd_lifetime={b: float(pdl.at[b, "value"]) for b in PERFORMING_BUCKETS},
        pd_observations={b: int(pd12.at[b, "observations"]) for b in PERFORMING_BUCKETS},
        recovery_curve=[float(v) for v in rec["value"]],
        lgd=float(lgd.at["all", "value"]),
        defaults_for_lgd=int(lgd.at["all", "observations"]),
    )


def save_results(engine: Engine, res: dict) -> None:
    """Перезаписать таблицы ncl_monthly, ncl_annual, ncl_parameters (DDL — sql/create_ncl_tables.sql)."""
    ddl = (PROJECT_ROOT / "sql" / "create_ncl_tables.sql").read_text(encoding="utf-8")
    monthly = res["monthly"][MONTHLY_COLUMNS].copy()
    monthly["period_month"] = monthly["period_month"].dt.strftime("%Y-%m-%d")
    annual = res["annual"][ANNUAL_COLUMNS]
    with engine.begin() as conn:
        for stmt in filter(None, (x.strip() for x in ddl.split(";"))):
            conn.execute(text(stmt))
        for t in NCL_TABLES:
            conn.execute(text(f"DELETE FROM {t}"))
        monthly.to_sql("ncl_monthly", conn, if_exists="append", index=False)
        annual.to_sql("ncl_annual", conn, if_exists="append", index=False)
        parameters_to_rows(res["parameters"]).to_sql("ncl_parameters", conn, if_exists="append", index=False)


def load_results(engine: Engine) -> Optional[dict]:
    """Прочитать результаты из базы; None, если модуль NCL не запускался."""
    with engine.begin() as conn:
        existing = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))}
        if not set(NCL_TABLES) <= existing:
            return None
        monthly = pd.read_sql(text("SELECT * FROM ncl_monthly ORDER BY period_month"), conn,
                              parse_dates=["period_month"])
        annual = pd.read_sql(text("SELECT * FROM ncl_annual ORDER BY year"), conn)
        params = pd.read_sql(text("SELECT * FROM ncl_parameters"), conn)
    if monthly.empty or annual.empty or params.empty:
        return None
    return {"parameters": parameters_from_rows(params), "monthly": monthly, "annual": annual}


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Модуль 3: NCL и Cost of Risk")
    parser.add_argument("--conn", default="sqlite:///credit_sim.db")
    parser.add_argument("--outdir", default="logs")
    parser.add_argument("--start", default="2010-01")
    parser.add_argument("--end", default="2015-12")
    parser.add_argument("--backtest", metavar="YYYY-MM",
                        help="проверка вне выборки: PD12 по данным до даты против дефолтов следующих 12 мес.")
    args = parser.parse_args(argv)

    engine = create_engine(args.conn, future=True)
    df = load_facts(engine)
    if df.empty:
        print("credit_fact_history пуста. Запустите модули 1 и 2.")
        return
    if args.backtest:
        run_backtest_cli(df, args)
        return
    res = run_ncl(df, args.start, args.end)
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    res["monthly"].to_csv(out / "ncl_monthly.csv", index=False)
    res["annual"].to_csv(out / "ncl_annual.csv", index=False)
    (out / "ncl_parameters.json").write_text(
        json.dumps(asdict(res["parameters"]), ensure_ascii=False, indent=2), encoding="utf-8")
    save_results(engine, res)

    p = res["parameters"]
    print(f"LGD = {p.lgd:.1%} (по {p.defaults_for_lgd} дефолтам)")
    print("PD12:", {b: round(v, 4) for b, v in p.pd12.items()})
    cols = ["year", "cor", "ncl_rate", "coverage_end", "stage3_share_end", "new_defaults"]
    print(res["annual"][cols].to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print(f"Сохранено в {out} и в таблицы {', '.join(NCL_TABLES)}")


def run_backtest_cli(df: pd.DataFrame, args: argparse.Namespace) -> None:
    try:
        bt = backtest(df, args.start, args.end, args.backtest)
    except HorizonUnavailable as exc:
        print(f"Горизонт проверки недоступен. {exc}")
        return
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    bt.to_csv(out / "ncl_backtest.csv", index=False)
    cols = ["bucket", "loans", "pd12_out_of_sample", "pd12_in_sample", "predicted_defaults", "actual_defaults",
            "actual_to_predicted", "actual_to_predicted_ead"]
    print(f"Backtest на {args.backtest}: PD по окну {bt['pd_window'].iloc[0]}, "
          f"LGD вне выборки {bt['lgd_out_of_sample'].iloc[0]:.1%} (на всём окне {bt['lgd_in_sample'].iloc[0]:.1%})")
    print(bt[cols].to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("Сохранено в", out / "ncl_backtest.csv")


if __name__ == "__main__":
    main()
