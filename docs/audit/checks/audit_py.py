"""Математический аудит: проверки, которым нужна модель (docs/audit).

Запуск из корня репозитория: PYTHONPATH=. python docs/audit/checks/audit_py.py
"""
import inspect
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import create_engine

from credit_simulation.src import module2_simulator as m2
from credit_simulation.src import ncl
from credit_simulation.src.utils.settings import load_ncl_scenarios

ROOT = Path.cwd()
engine = create_engine("sqlite:///credit_sim.db", future=True)

# ---------------------------------------------------------------------------
# C1. Фактический FIFO-возраст просрочки против записанного DPD.
# Модель политик (payment_model = policy): в базе хранится DPD после подъёма к границе итогового
# бакета, поэтому каждый 10-й кредит моделируется заново, а fact-DPD перехватывается в вызове
# bucket_for_days до выбора бакета. Модель взносов (installments): записанный DPD — сам FIFO-возраст,
# перехватывать нечего; согласованность с деньгами проверяют B1, B2 и A1 в audit_sql.py.
# ---------------------------------------------------------------------------
loans = m2.load_loans(engine)[::10]
ctx = m2.build_context(ROOT, "audit")
_orig = m2.bucket_for_days
POLICY = ctx.payment_model == "policy"
_src, _first = inspect.getsourcelines(m2._simulate_policy)
FACT_LINE = _first + next(i for i, s in enumerate(_src) if "fact_bucket = bucket_for_days(dpd)" in s)


def simulate_with_fact(loan):
    fact = []

    def spy(days):
        if sys._getframe(1).f_lineno == FACT_LINE:
            fact.append(days)
        return _orig(days)

    m2.bucket_for_days = spy
    try:
        rows = m2.simulate_loan(loan, ctx, m2.loan_rng(42, loan.loan_id))
    finally:
        m2.bucket_for_days = _orig
    return rows, fact


recs = []
for ln in loans:
    if POLICY:
        rows, fact = simulate_with_fact(ln)
    else:
        rows = m2.simulate_loan(ln, ctx, m2.loan_rng(42, ln.loan_id))
        fact = [r[4] for r in rows if r[17] not in ("recovery", "write_off", "early_repay")]
    i = 0
    for r in rows:  # r — кортеж в порядке m2.FACT_COLUMNS
        if r[17] in ("recovery", "write_off", "early_repay"):
            continue  # в этих месяцах fact-DPD не считается
        recs.append((r[3], fact[i], r[4]))
        i += 1
    assert i == len(fact), (ln.loan_id, i, len(fact))
fv = pd.DataFrame(recs, columns=["bucket", "fact_dpd", "rep_dpd"])
d = fv[fv["bucket"] != "0"].assign(fact_bucket=lambda x: x["fact_dpd"].map(_orig))
print(f"C1. Выборка: {len(loans)} кредитов, {len(fv)} строк. Итоговый бакет (строки) × фактический (столбцы):")
print(pd.crosstab(d["bucket"], d["fact_bucket"], margins=True))
print("Доля строк с поднятым DPD:\n", (d["rep_dpd"] > d["fact_dpd"]).groupby(d["bucket"]).mean().round(3).to_string())

# ---------------------------------------------------------------------------
# C2. Тождество Σ provision charge = Σ списаний за всю жизнь портфеля; параметры риска.
# ---------------------------------------------------------------------------
df = ncl.load_facts(engine)
fd = ncl.first_defaults(df)
params = ncl.estimate_parameters(df, "2010-01", "2015-12", fd)
mon = ncl.monthly_ncl(ncl.compute_ecl(df, params, fd), fd)
print(f"\nC2. Σ provision charge = {mon['provision_charge'].sum():,.2f}; Σ списаний = {mon['write_offs'].sum():,.2f}; "
      f"резерв в последнем месяце = {mon['reserve'].iloc[-1]:,.2f}")
print("PD12:", {k: round(v, 4) for k, v in params.pd12.items()})
print("PDL :", {k: round(v, 4) for k, v in params.pd_lifetime.items()})
print("LGD :", round(params.lgd, 4), "по", params.defaults_for_lgd, "дефолтам")
s3_nd = (df["overdue_days"] >= 90) & (df["status"] != "default") & (df["balance_principal"] > 0)
print("Stage 3 без дефолта с остатком:", int(s3_nd.sum()))

# ---------------------------------------------------------------------------
# C3. PD12 бакета "0" по году наблюдения против TTC.
# ---------------------------------------------------------------------------
act0 = df[(df["status"] == "active") & (df["DPD_bucket"] == "0")]
dmi = act0["loan_id"].map(fd["default_mi"])
hit = (dmi > act0["mi"]) & (dmi <= act0["mi"] + 12)
print(f"\nC3. PD12 бакета '0' по году (TTC = {params.pd12['0']:.4f}):")
print(hit.groupby(act0["mi"] // 12).mean().loc[2010:2015].round(4).to_string())

# ---------------------------------------------------------------------------
# C4. Смещение LGD в backtest: те же дефолты окна, исход по усечённым и по полным данным.
# ---------------------------------------------------------------------------
print()
for asof in ["2012-12", "2013-06", "2013-12", "2014-06"]:
    t = ncl.ym_index(asof)
    oos = ncl.estimate_parameters(df[df["mi"] <= t], "2010-01", ncl.index_to_ym(t - 12))
    _, lgd_full, n_full = ncl.estimate_recovery(df, fd, ncl.ym_index("2010-01"), t - 12)
    print(f"C4. asof {asof}: LGD по усечённым данным {oos.lgd:.4f} (N={oos.defaults_for_lgd}); "
          f"по полным {lgd_full:.4f} (N={n_full})")

# ---------------------------------------------------------------------------
# C5. β прогнозной поправки: HAC-ошибка (Newey–West), автокорреляция, смешение с MOB.
# ---------------------------------------------------------------------------
sc = load_ncl_scenarios(ncl.SCENARIOS_PATH)
z = ncl.load_macro_series("rate_cbr")
s, e = ncl.ym_index("2010-01"), ncl.ym_index("2015-12")
beta, zbar, n = ncl.estimate_macro_sensitivity(df, fd, params.pd12, z, s, e)
act = df[(df["status"] == "active") & df["mi"].between(s, e)]
dmi = act["loan_id"].map(fd["default_mi"])
h = (dmi > act["mi"]) & (dmi <= act["mi"] + 12)
g = pd.DataFrame({"a": h.groupby(act["mi"]).sum(),
                  "e": act["DPD_bucket"].map(params.pd12).fillna(0).groupby(act["mi"]).sum()})
g["zf"] = ncl.forward_average(z, 12).reindex(g.index)
g = g[(g.a > 0) & (g.e > 0) & g.zf.notna()]
w = g.e.to_numpy(float)
x = g.zf.to_numpy(float) - np.average(g.zf, weights=w)
y = np.log(g.a / g.e).to_numpy(float)
res = y - np.average(y, weights=w) - beta * x
sxx = np.sum(w * x * x)
u = w * x * res
S = np.sum(u * u) + sum(2 * (1 - lag / 13) * np.sum(u[lag:] * u[:-lag]) for lag in range(1, 13))
se_naive = np.sqrt(np.sum(w * res ** 2) / (len(y) - 2) / sxx)
print(f"\nC5. beta = {beta:.4f} (z̄ = {zbar:.2f}, {n} мес.); SE наивная {se_naive:.4f}, "
      f"SE Newey–West(12) {np.sqrt(S) / sxx:.4f}; автокорреляция остатков lag 1 = {np.corrcoef(res[1:], res[:-1])[0, 1]:.3f}")
mob = act.groupby("mi")["MOB"].mean().reindex(g.index)
print("    корреляция регрессора со средним MOB портфеля:", round(float(np.corrcoef(g.zf, mob)[0, 1]), 3))
fl = ncl.forward_looking_settings(df, fd, params.pd12, z, sc, s, e)
z13 = z[ncl.ym_index("2013-12")]
print(f"    множитель PD12 на 2013-12 (ставка {z13:.2f}): {ncl.weighted_multiplier(z13, fl):.3f}")

# ---------------------------------------------------------------------------
# C6. Интерполированная ставка ЦБ 2013–2016.
# ---------------------------------------------------------------------------
print("\nC6. Ставка ЦБ после интерполяции (каждый 3-й месяц):")
win = {ncl.index_to_ym(k): round(v, 2) for k, v in z.items() if ncl.ym_index("2013-01") <= k <= ncl.ym_index("2016-01")}
print(pd.Series(win).iloc[::3].to_string())
