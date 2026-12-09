"""Проверка реалистичности и целостности сгенерированных данных.

Запуск из корня проекта::

    python -m credit_simulation.src.validation [--conn sqlite:///credit_sim.db] [--out logs/validation_report.json]

Код выхода 0 — все проверки пройдены, 1 — есть провалы. Требования —
спека ``simulation-validation`` (openspec).
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, List

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from credit_simulation.src.analysis_risk_module2 import (
    BUCKET_ORDER,
    compute_default_rate,
    with_prev_rows,
)
from credit_simulation.src import ncl

MONEY_TOL = 0.011  # копейка плюс погрешность хранения NUMERIC как float

BUCKET_DAY_RANGES = {
    "0": (0, 0),
    "1-30": (1, 30),
    "31-60": (31, 60),
    "61-90": (61, 90),
    "90+": (91, 10**9),
}


@dataclass
class CheckResult:
    """Результат одной проверки."""

    name: str
    group: str
    value: Any
    threshold: str
    passed: bool
    details: dict = field(default_factory=dict)


# ----------------------------------------------------------------------------
# Загрузка
# ----------------------------------------------------------------------------

def load_issues(engine: Engine) -> pd.DataFrame:
    with engine.begin() as conn:
        return pd.read_sql(
            text("SELECT loan_id, cohort_month, issue_date, loan_amount FROM loan_issue"),
            conn,
            parse_dates=["cohort_month", "issue_date"],
        )


def load_macro(engine: Engine) -> pd.DataFrame:
    with engine.begin() as conn:
        return pd.read_sql(
            text("SELECT year_month, rate_cbr FROM macro_params_log"), conn, parse_dates=["year_month"]
        )


def load_facts(engine: Engine) -> pd.DataFrame:
    cols = (
        "loan_id, period_month, MOB, DPD_bucket, overdue_days, status, balance_principal, "
        "overdue_principal, overdue_interest, paid_principal, paid_interest, actual_payment, recovery_amount, "
        "write_off_principal"
    )
    with engine.begin() as conn:
        df = pd.read_sql(text(f"SELECT {cols} FROM credit_fact_history"), conn, parse_dates=["period_month"])
    return df.sort_values(["loan_id", "MOB"]).reset_index(drop=True)


# ----------------------------------------------------------------------------
# Проверки выдач
# ----------------------------------------------------------------------------

def check_issuance(issues: pd.DataFrame, macro: pd.DataFrame) -> List[CheckResult]:
    out: List[CheckResult] = []
    monthly = issues.groupby("cohort_month").size().rename("cnt").reset_index()

    bad = monthly[(monthly["cnt"] < 500) | (monthly["cnt"] > 2000)]
    out.append(CheckResult(
        "Выдач в месяц от 500 до 2000", "issuance",
        f"min={int(monthly['cnt'].min())}, max={int(monthly['cnt'].max())}", "[500, 2000]",
        bad.empty,
        {"months_out_of_range": {d.strftime("%Y-%m"): int(c) for d, c in zip(bad["cohort_month"], bad["cnt"])}},
    ))

    avg_amount = float(issues["loan_amount"].mean())
    out.append(CheckResult(
        "Средняя сумма кредита", "issuance", round(avg_amount, 2), "[400000, 600000]",
        400_000 <= avg_amount <= 600_000,
    ))

    monthly["year"] = monthly["cohort_month"].dt.year
    monthly["month"] = monthly["cohort_month"].dt.month
    failed_years = []
    for year, g in monthly.groupby("year"):
        peak = g.loc[g["month"].isin([11, 12]), "cnt"].mean()
        rest = g.loc[~g["month"].isin([11, 12]), "cnt"].mean()
        if not peak > rest:
            failed_years.append(int(year))
    out.append(CheckResult(
        "Пик выдач в ноябре–декабре каждого года", "issuance",
        "ok" if not failed_years else f"нет пика в {failed_years}", "каждый год", not failed_years,
    ))

    m = monthly.merge(macro, left_on="cohort_month", right_on="year_month", how="inner")
    corr = float(np.corrcoef(m["rate_cbr"], m["cnt"])[0, 1]) if len(m) > 2 else float("nan")
    out.append(CheckResult(
        "Корреляция ставки ЦБ и выдач", "issuance", round(corr, 3), "< 0", bool(corr < 0),
    ))
    return out


# ----------------------------------------------------------------------------
# Проверки целостности факта
# ----------------------------------------------------------------------------

def check_fact_integrity(facts: pd.DataFrame, issues: pd.DataFrame) -> List[CheckResult]:
    out: List[CheckResult] = []
    g = facts.groupby("loan_id")["MOB"].agg(["min", "max", "count"])
    gaps = g[(g["min"] != 0) | (g["max"] - g["min"] + 1 != g["count"])]
    out.append(CheckResult(
        "MOB идут подряд с 0", "fact", int(len(gaps)), "0 кредитов с разрывами", gaps.empty,
    ))

    terminal = facts["status"].isin(["repaid", "written_off"])
    term_cnt = terminal.groupby(facts["loan_id"]).sum()
    last = facts.groupby("loan_id").tail(1)
    bad_last = last[~last["status"].isin(["repaid", "written_off"])]
    bad_cnt = term_cnt[term_cnt != 1]
    out.append(CheckResult(
        "Ровно одна терминальная строка, и она последняя", "fact",
        {"last_not_terminal": int(len(bad_last)), "terminal_count_not_1": int(len(bad_cnt))},
        "0 / 0", bad_last.empty and bad_cnt.empty,
        {"last_status_counts": bad_last["status"].value_counts().to_dict()},
    ))

    amounts = issues.set_index("loan_id")["loan_amount"]
    prev_bal = facts.groupby("loan_id")["balance_principal"].shift(1)
    prev_bal = prev_bal.fillna(facts["loan_id"].map(amounts))
    d_bal = prev_bal - facts["balance_principal"] - facts["paid_principal"] - facts["write_off_principal"]
    d_pay = facts["actual_payment"] - facts["paid_principal"] - facts["paid_interest"]
    bad_bal = int((d_bal.abs() > MONEY_TOL).sum())
    bad_pay = int((d_pay.abs() > MONEY_TOL).sum())
    out.append(CheckResult(
        "Сохранение денег", "fact", {"balance_rows": bad_bal, "payment_rows": bad_pay}, "0 / 0",
        bad_bal == 0 and bad_pay == 0,
        {"max_balance_diff": round(float(d_bal.abs().max()), 4), "max_payment_diff": round(float(d_pay.abs().max()), 4)},
    ))

    lo = facts["DPD_bucket"].map(lambda b: BUCKET_DAY_RANGES[b][0])
    hi = facts["DPD_bucket"].map(lambda b: BUCKET_DAY_RANGES[b][1])
    inconsistent = facts[(facts["overdue_days"] < lo) | (facts["overdue_days"] > hi)]
    out.append(CheckResult(
        "overdue_days в границах бакета", "fact", int(len(inconsistent)), "0 строк", inconsistent.empty,
        {"by_bucket": inconsistent["DPD_bucket"].value_counts().to_dict()},
    ))

    missing = set(issues["loan_id"]) - set(facts["loan_id"].unique())
    out.append(CheckResult(
        "У каждой выдачи есть факт", "fact", len(missing), "0 выдач без факта", not missing,
    ))
    return out


def check_money_consistency(facts: pd.DataFrame, issues: pd.DataFrame) -> List[CheckResult]:
    """Бакет, DPD и дефолт следуют из денег (ADR 0004, 0006, 0010; аудит К1)."""
    out: List[CheckResult] = []
    issued = facts["loan_id"].map(issues.set_index("loan_id")["issue_date"])
    age = (facts["period_month"] - issued).dt.days
    too_old = facts[facts["overdue_days"] > age]
    out.append(CheckResult(
        "DPD не больше возраста кредита", "money", int(len(too_old)), "0 строк", too_old.empty,
        {"max_excess_days": int((too_old["overdue_days"] - age[too_old.index]).max()) if not too_old.empty else 0},
    ))

    active = facts[facts["status"] == "active"]
    no_debt = active[(active["DPD_bucket"] != "0")
                     & (active["overdue_principal"] <= 0) & (active["overdue_interest"] <= 0)]
    out.append(CheckResult(
        "Просроченный бакет — только при просроченном долге", "money", int(len(no_debt)), "0 строк", no_debt.empty,
        {"by_bucket": no_debt["DPD_bucket"].value_counts().to_dict()},
    ))

    first = facts[facts["status"] == "default"].groupby("loan_id").head(1)
    early = first[first["overdue_days"] <= 90]
    out.append(CheckResult(
        "Дефолт только при просрочке больше 90 дней", "money", int(len(early)),
        f"0 из {len(first)} первых дефолтов", early.empty,
    ))
    return out


# ----------------------------------------------------------------------------
# Реакция на драйверы
# ----------------------------------------------------------------------------

def check_drivers(facts: pd.DataFrame) -> List[CheckResult]:
    out: List[CheckResult] = []
    dr = compute_default_rate(facts)
    dr["year"] = dr["period_month"].dt.year
    crisis = float(dr.loc[dr["year"].isin([2014, 2015]), "default_rate"].mean())
    calm = float(dr.loc[dr["year"].isin([2012, 2013]), "default_rate"].mean())
    out.append(CheckResult(
        "Default rate 2014–2015 выше 2012–2013", "drivers",
        {"2012_2013": round(calm, 5), "2014_2015": round(crisis, 5)}, "crisis > calm", bool(crisis > calm),
    ))

    p = with_prev_rows(facts)
    from0 = p[p["prev_bucket"] == "0"].copy()
    from0["worse"] = from0["DPD_bucket"].map(BUCKET_ORDER) > 0
    from0["moy"] = from0["period_month"].dt.month
    share = from0.groupby("moy")["worse"].mean()
    winter = float(share.loc[[1, 2]].mean())
    summer = float(share.loc[[6, 7, 8]].mean())
    out.append(CheckResult(
        "Ухудшение из 0 зимой выше, чем летом", "drivers",
        {"jan_feb": round(winter, 5), "jun_aug": round(summer, 5)}, "winter > summer", bool(winter > summer),
    ))

    out += check_drivers_recovery(facts)
    return out


def closed_recovery_rates(facts: pd.DataFrame) -> pd.DataFrame:
    """По кредитам с завершённым взысканием: год первого дефолта и доля EAD, взысканная после него."""
    f = facts.sort_values(["loan_id", "period_month"])
    first = f[f["status"] == "default"].groupby("loan_id", sort=False).first()
    ead = first["balance_principal"] + first["overdue_interest"]
    last = f.groupby("loan_id", sort=False)["status"].last()
    closed = ead.index[(ead > 0).to_numpy() & last.reindex(ead.index).isin(["written_off", "repaid"]).to_numpy()]
    after = f["loan_id"].isin(closed) & (f["period_month"] > f["loan_id"].map(first["period_month"]))
    rec = f[after].groupby("loan_id")["recovery_amount"].sum().reindex(closed, fill_value=0.0)
    return pd.DataFrame({"year": first.loc[closed, "period_month"].dt.year, "rr": rec / ead.reindex(closed)})


def recovery_rate_by_default_year(facts: pd.DataFrame) -> pd.Series:
    """Средняя доля EAD, взысканная после первого дефолта, по году дефолта (взыскание завершено)."""
    return closed_recovery_rates(facts).groupby("year")["rr"].mean().rename("recovery_rate")


def check_drivers_recovery(facts: pd.DataFrame) -> List[CheckResult]:
    """Средний recovery rate и его реакция на кризис (аудит У5: взыскание зависит от макро)."""
    rr = closed_recovery_rates(facts)
    mean_rr = float(rr["rr"].mean()) if len(rr) else float("nan")
    by_year = rr.groupby("year")["rr"].mean()
    calm = float(rr.loc[rr["year"].between(2010, 2013), "rr"].mean())
    crisis = float(rr.loc[rr["year"].between(2014, 2015), "rr"].mean())
    return [
        CheckResult("Средний recovery rate по закрытым дефолтам", "drivers", round(mean_rr, 4), "[0.3, 0.5]",
                    bool(0.3 <= mean_rr <= 0.5), {"defaults_closed": int(len(rr))}),
        CheckResult("Recovery rate дефолтов кризиса (2014–2015) ниже, чем 2010–2013", "drivers",
                    {"2010_2013": round(calm, 4), "2014_2015": round(crisis, 4)}, "crisis < calm",
                    bool(crisis < calm), {str(int(y)): round(float(v), 4) for y, v in by_year.items()}),
    ]


# ----------------------------------------------------------------------------
# Проверки NCL
# ----------------------------------------------------------------------------

def check_ncl(ncl_facts: pd.DataFrame, start: str = "2010-01", end: str = "2015-12") -> List[CheckResult]:
    out: List[CheckResult] = []
    res = ncl.run_ncl(ncl_facts, start, end)
    annual = res["annual"].set_index("year")
    monthly = res["monthly"]

    calm = float(annual["cor"].reindex([2012, 2013]).mean())
    crisis = float(annual["cor"].reindex([2014, 2015]).mean())
    out.append(CheckResult(
        "Cost of Risk 2014–2015 выше 2012–2013", "ncl",
        {"2012_2013": round(calm, 4), "2014_2015": round(crisis, 4)}, "crisis > calm", bool(crisis > calm),
    ))

    min_reserve = float(monthly["reserve"].min())
    out.append(CheckResult(
        "Резерв неотрицателен во всех месяцах", "ncl", round(min_reserve, 2), ">= 0", bool(min_reserve >= 0),
    ))

    end_row = monthly.iloc[-1]
    cov = float(end_row["stage3_coverage"])
    out.append(CheckResult(
        f"Покрытие Stage 3 на {end_row['period_month']:%Y-%m}", "ncl", round(cov, 4), "[0.4, 1.0]",
        bool(0.4 <= cov <= 1.0), {"lgd": round(res["parameters"].lgd, 4)},
    ))

    # Тождество резервов: за всю жизнь портфеля резерв возвращается к нулю, поэтому
    # Σ provision charge = Σ списаний (параметры окна, ECL — на всём горизонте факта)
    fd = ncl.first_defaults(ncl_facts)
    full = ncl.monthly_ncl(ncl.compute_ecl(ncl_facts, res["parameters"], fd), fd)
    charge, write_offs = float(full["provision_charge"].sum()), float(full["write_offs"].sum())
    end_reserve = float(full["reserve"].iloc[-1])
    out.append(CheckResult(
        "Σ provision charge = Σ списаний за всю жизнь портфеля", "ncl",
        {"charge": round(charge, 2), "write_offs": round(write_offs, 2), "end_reserve": round(end_reserve, 2)},
        "расхождение ≤ 1 руб.", bool(abs(charge - write_offs) <= 1.0),
    ))
    return out


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

def run_checks(engine: Engine) -> List[CheckResult]:
    """Выполнить все проверки. Ошибка группы превращается в проваленную проверку."""
    results: List[CheckResult] = []

    def guarded(group: str, fn: Callable[[], List[CheckResult]]) -> None:
        try:
            results.extend(fn())
        except Exception as exc:  # noqa: BLE001 — отчёт должен собраться всегда
            results.append(CheckResult(f"Группа {group} не выполнена", group, repr(exc), "без ошибок", False))

    issues = pd.DataFrame()
    facts = pd.DataFrame()
    try:
        issues = load_issues(engine)
        facts = load_facts(engine)
    except Exception as exc:  # noqa: BLE001
        return [CheckResult("Загрузка данных", "load", repr(exc), "без ошибок", False)]
    if issues.empty or facts.empty:
        return [CheckResult("Данные сгенерированы", "load", {"loans": len(issues), "facts": len(facts)}, "> 0", False)]

    guarded("issuance", lambda: check_issuance(issues, load_macro(engine)))
    guarded("fact", lambda: check_fact_integrity(facts, issues))
    guarded("money", lambda: check_money_consistency(facts, issues))
    guarded("drivers", lambda: check_drivers(facts))
    guarded("ncl", lambda: check_ncl(ncl.load_facts(engine)))
    return results


def print_table(results: List[CheckResult]) -> None:
    w = max(len(r.name) for r in results)
    for r in results:
        mark = "PASS" if r.passed else "FAIL"
        print(f"[{mark}] {r.name:<{w}}  {r.value}  (порог: {r.threshold})")


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка реалистичности данных симуляции")
    parser.add_argument("--conn", default="sqlite:///credit_sim.db")
    parser.add_argument("--out", default="logs/validation_report.json")
    args = parser.parse_args(argv)

    engine = create_engine(args.conn, future=True)
    results = run_checks(engine)
    print_table(results)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    ok = all(r.passed for r in results)
    out.write_text(
        json.dumps({"passed": ok, "checks": [asdict(r) for r in results]}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(f"\n{'Все проверки пройдены' if ok else 'Есть проваленные проверки'}. Отчёт: {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
