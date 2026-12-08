"""Стресс-тест: чувствительность CoR к параметрам симуляции и взыскания (спека ncl-cost-of-risk).

Прогоняет модуль 2 и NCL в памяти на выборке кредитов из ``loan_issue``: базовый вариант
(параметры из конфига) и по одному отклонению на каждое значение сетки. Таблицы базы не меняются.

    python -m credit_simulation.src.stress_test            # вся сетка, каждый 4-й кредит
    python -m credit_simulation.src.stress_test --param k_crisis --sample-every 8
"""
from __future__ import annotations

import argparse
import logging
import os
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd
from sqlalchemy import create_engine

from credit_simulation.src import module2_simulator as m2
from credit_simulation.src import ncl
from credit_simulation.src.analysis_risk_module2 import compute_par_and_stage

# Сетка: значения каждого параметра; базовое значение берётся из конфига и добавляется само.
GRID: Dict[str, List[float]] = {
    "k_crisis": [0.85, 1.0, 1.15, 1.3],      # множитель ухудшения в 2014–2015
    "recovery_scale": [0.5, 1.0, 1.5],       # множитель кривой взыскания
    "write_off_months": [12, 24, 36],        # срок списания после дефолта, мес.
    "rate_cbr_shift": [0.0, 3.0, 6.0],       # сдвиг ставки ЦБ во всех месяцах, п.п.
}
PARAM_LABELS = {
    "k_crisis": "Кризисный множитель 2014–2015",
    "recovery_scale": "Множитель кривой взыскания",
    "write_off_months": "Срок списания, мес.",
    "rate_cbr_shift": "Сдвиг ставки ЦБ, п.п.",
}
RESULT_COLUMNS = [
    "parameter", "value", "is_base", "cor_2012_2013", "cor_2014_2015", "ncl_rate_2014_2015",
    "par90_end", "lgd", "pd12_current", "stage3_coverage_end", "loans", "seconds",
]


@dataclass(frozen=True)
class Scenario:
    parameter: str   # "base" для базового прогона
    value: float


def base_values(ctx: m2.SimContext) -> Dict[str, float]:
    """Значения параметров в конфиге."""
    return {
        "k_crisis": float(ctx.crisis_multiplier),
        "recovery_scale": 1.0,
        "write_off_months": float(ctx.recovery.write_off_after_months),
        "rate_cbr_shift": 0.0,
    }


def apply_scenario(ctx: m2.SimContext, sc: Scenario) -> m2.SimContext:
    """Контекст с одним изменённым параметром."""
    if sc.parameter == "base":
        return ctx
    if sc.parameter == "k_crisis":
        return replace(ctx, crisis_multiplier=float(sc.value))
    if sc.parameter == "recovery_scale":
        curve = [min(1.0, x * sc.value) for x in ctx.recovery.monthly_recovery_curve]
        return replace(ctx, recovery=ctx.recovery.model_copy(update={"monthly_recovery_curve": curve}))
    if sc.parameter == "write_off_months":
        n = int(sc.value)
        curve = list(ctx.recovery.monthly_recovery_curve[:n])
        curve += [0.0] * (n - len(curve))   # после конца кривой взысканий нет
        return replace(ctx, recovery=ctx.recovery.model_copy(
            update={"write_off_after_months": n, "monthly_recovery_curve": curve}))
    if sc.parameter == "rate_cbr_shift":
        drivers = {k: replace(d, rate_cbr=d.rate_cbr + sc.value) for k, d in ctx.drivers.items()}
        return replace(ctx, drivers=drivers)
    raise ValueError(f"неизвестный параметр: {sc.parameter}")


def scenarios(ctx: m2.SimContext, params: Sequence[str]) -> List[Scenario]:
    """Базовый прогон и отклонения по одному параметру (значение из конфига не повторяется)."""
    base = base_values(ctx)
    out = [Scenario("base", 0.0)]
    for p in params:
        out += [Scenario(p, float(v)) for v in GRID[p] if not np.isclose(v, base[p])]
    return out


def simulate_facts(loans: Sequence[m2.LoanInput], ctx: m2.SimContext, seed: int, workers: int,
                   chunk_size: int = 1000) -> pd.DataFrame:
    """Факт модуля 2 в памяти (колонки NCL), без записи в базу."""
    chunks = list(m2._chunks(loans, chunk_size))
    if workers <= 1:
        m2._init_worker(ctx, seed)
        parts = [m2._simulate_chunk(ch) for ch in chunks]
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=m2._init_worker,
                                 initargs=(ctx, seed)) as pool:
            parts = list(pool.map(m2._simulate_chunk, chunks))
    rows = [r for part in parts for r in part]
    df = pd.DataFrame(rows, columns=m2.FACT_COLUMNS)
    return df[ncl.NCL_COLUMNS]


def _pooled(annual: pd.DataFrame, col: str, years: Sequence[int]) -> float:
    """Σ показателя за годы / Σ среднего портфеля (годовой показатель за период)."""
    a = annual.set_index("year").reindex(list(years))
    if a["avg_gross"].isna().any() or a["avg_gross"].sum() <= 0:
        return float("nan")
    return float(a[col].sum() / a["avg_gross"].sum())


def scenario_metrics(facts: pd.DataFrame, start: str, end: str) -> dict:
    """CoR, NCL rate, PAR90, LGD и PD12 по факту одного прогона."""
    df = ncl.prepare(facts)
    res = ncl.run_ncl(df, start, end)
    annual, p = res["annual"], res["parameters"]
    end_year = int(end[:4])
    last = facts[facts["period_month"].astype(str).str.startswith(end)]
    par90 = float(compute_par_and_stage(last)[0]["par90"].iloc[0]) if not last.empty else float("nan")
    s3 = annual.loc[annual["year"] == end_year, "stage3_coverage_end"]
    return {
        "cor_2012_2013": _pooled(annual, "provision_charge", [end_year - 3, end_year - 2]),
        "cor_2014_2015": _pooled(annual, "provision_charge", [end_year - 1, end_year]),
        "ncl_rate_2014_2015": _pooled(annual, "write_offs", [end_year - 1, end_year]),
        "par90_end": par90,
        "lgd": float(p.lgd),
        "pd12_current": float(p.pd12["0"]),
        "stage3_coverage_end": float(s3.iloc[0]) if not s3.empty else float("nan"),
    }


def run_stress_test(loans: Sequence[m2.LoanInput], ctx: m2.SimContext, params: Sequence[str],
                    start: str = "2010-01", end: str = "2015-12", seed: int = 42, workers: int = 1,
                    log: Optional[logging.Logger] = None) -> pd.DataFrame:
    """Прогнать все сценарии и вернуть таблицу RESULT_COLUMNS."""
    base = base_values(ctx)
    rows = []
    for sc in scenarios(ctx, params):
        t0 = time.perf_counter()
        facts = simulate_facts(loans, apply_scenario(ctx, sc), seed, workers)
        m = scenario_metrics(facts, start, end)
        secs = time.perf_counter() - t0
        rows.append({"parameter": sc.parameter, "value": sc.value, "is_base": sc.parameter == "base",
                     **m, "loans": len(loans), "seconds": round(secs, 1)})
        if log:
            log.info("%s = %s: CoR 2014–15 %.2f%%, LGD %.1f%% (%.0f с)", sc.parameter, sc.value,
                     100 * m["cor_2014_2015"], 100 * m["lgd"], secs)
    out = pd.DataFrame(rows, columns=RESULT_COLUMNS)
    # Базовая строка повторяется в блоке каждого параметра — так таблицу легче читать.
    b = out[out["is_base"]].iloc[0]
    blocks = []
    for p in params:
        block = out[out["parameter"] == p]
        base_row = b.copy()
        base_row["parameter"], base_row["value"] = p, base[p]
        blocks.append(pd.concat([block, base_row.to_frame().T]).sort_values("value"))
    return pd.concat(blocks, ignore_index=True)[RESULT_COLUMNS]


def to_markdown(res: pd.DataFrame) -> str:
    """Таблица для docs: проценты, база помечена «(база)»."""
    lines = ["| Параметр | Значение | CoR 2012–13 | CoR 2014–15 | NCL rate 2014–15 | PAR90 на конец | LGD | "
             "PD12 «0» | Покрытие S3 |",
             "|---|---|---|---|---|---|---|---|---|"]
    pct = lambda x: "—" if pd.isna(x) else f"{100 * float(x):.2f}%"  # noqa: E731
    for _, r in res.iterrows():
        v = f"{float(r['value']):g}" + (" (база)" if r["is_base"] else "")
        lines.append(f"| {PARAM_LABELS.get(r['parameter'], r['parameter'])} | {v} | {pct(r['cor_2012_2013'])} | "
                     f"{pct(r['cor_2014_2015'])} | {pct(r['ncl_rate_2014_2015'])} | {pct(r['par90_end'])} | "
                     f"{pct(r['lgd'])} | {pct(r['pd12_current'])} | {pct(r['stage3_coverage_end'])} |")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Стресс-тест: чувствительность CoR к параметрам")
    parser.add_argument("--conn", default="sqlite:///credit_sim.db")
    parser.add_argument("--outdir", default="logs")
    parser.add_argument("--start", default="2010-01")
    parser.add_argument("--end", default="2015-12")
    parser.add_argument("--param", action="append", choices=list(GRID),
                        help="параметр сетки (можно несколько раз); по умолчанию все")
    parser.add_argument("--sample-every", type=int, default=4, help="брать каждый N-й кредит")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    log = logging.getLogger("stress_test")
    engine = create_engine(args.conn, future=True)
    loans = m2.load_loans(engine)[::max(1, args.sample_every)]
    if not loans:
        print("loan_issue пуст. Запустите модуль 1.")
        return
    ctx = m2.build_context(ncl.PROJECT_ROOT, "stress_test")
    params = args.param or list(GRID)
    t0 = time.perf_counter()
    res = run_stress_test(loans, ctx, params, args.start, args.end, args.seed, args.workers, log)

    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    res.to_csv(out / "stress_test.csv", index=False)
    md = to_markdown(res)
    (out / "stress_test.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"{len(loans)} кредитов, {time.perf_counter() - t0:.0f} с. Сохранено в {out / 'stress_test.csv'}")


if __name__ == "__main__":
    main()
