"""Модуль 3: параметры риска, резервы ECL, NCL и Cost of Risk.

Методология — спека ``ncl-cost-of-risk`` и design.md change ``ncl-module`` (openspec).

Запуск из корня проекта::

    python -m credit_simulation.src.ncl [--start 2010-01 --end 2015-12] [--outdir logs]
                                        [--discount] [--forward-looking] [--backtest YYYY-MM]
"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from credit_simulation.src.generators.macro_calculator import load_monthly_macro
from credit_simulation.src.utils.settings import ScenarioSettings, load_ncl_scenarios

PERFORMING_BUCKETS = ["0", "1-30", "31-60", "61-90"]
MOB_BANDS = ("0-6", "7-12", "13-24", "25+")
MIN_SEGMENT_OBS = 500  # меньше наблюдений в сегменте бакет × MOB — берётся PD бакета
MIN_LGD_OBS = 30  # меньше дефолтов, у которых виден месяц j, — R(j) по более широкому окну (аудит У8)
MIN_EAD_SEGMENT_OBS = 100  # меньше дефолтных строк в сегменте — коэффициент EAD бакета (аудит У5)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCENARIOS_PATH = PROJECT_ROOT / "credit_simulation" / "config" / "ncl_scenarios.json"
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
    ttd12: Dict[str, float] = field(default_factory=dict)        # среднее время до дефолта, мес. (горизонт 12)
    ttd_lifetime: Dict[str, float] = field(default_factory=dict)  # то же для lifetime
    discounted: bool = False
    # Прогнозная поправка (change ncl-forward-looking): beta, z_mean, сценарии; пусто — TTC
    forward_looking: Dict[str, Any] = field(default_factory=dict)
    # PD по сегментам «бакет|группа MOB» (change ncl-pd-by-mob); сегменты с n < min_segment_obs не хранятся
    pd12_segments: Dict[str, float] = field(default_factory=dict)
    pd_lifetime_segments: Dict[str, float] = field(default_factory=dict)
    segment_observations: Dict[str, int] = field(default_factory=dict)
    min_segment_obs: int = MIN_SEGMENT_OBS
    # Коэффициент EAD (аудит У5): Σ EAD при дефолте / Σ EAD строки по строкам, дефолтнувшим в горизонте;
    # ключ — бакет или сегмент «бакет|группа MOB»; пусто — EAD на дату отчёта (коэффициент 1)
    ead_factor12: Dict[str, float] = field(default_factory=dict)
    ead_factor_lifetime: Dict[str, float] = field(default_factory=dict)
    ead_factor12_segments: Dict[str, float] = field(default_factory=dict)
    ead_factor_lifetime_segments: Dict[str, float] = field(default_factory=dict)
    ead_factor_obs12: Dict[str, int] = field(default_factory=dict)
    ead_factor_obs_lifetime: Dict[str, int] = field(default_factory=dict)
    # LGD по годам первого дефолта (дефолты окна с завершённым взысканием); в ECL не входит — диагностика
    lgd_by_year: Dict[str, float] = field(default_factory=dict)
    lgd_by_year_obs: Dict[str, int] = field(default_factory=dict)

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
    wait = dmi - act["mi"]
    g = pd.DataFrame({
        "b": act["DPD_bucket"], "w": within12, "e": ever,
        "t12": wait.where(within12), "tl": wait.where(ever),
    }).groupby("b").agg(n=("w", "size"), pd12=("w", "mean"), pdl=("e", "mean"), t12=("t12", "mean"),
                        tl=("tl", "mean"))
    g = g.reindex(PERFORMING_BUCKETS)
    pd12 = {b: float(g.at[b, "pd12"]) if pd.notna(g.at[b, "pd12"]) else 0.0 for b in PERFORMING_BUCKETS}
    pdl = {b: float(g.at[b, "pdl"]) if pd.notna(g.at[b, "pdl"]) else 0.0 for b in PERFORMING_BUCKETS}
    n = {b: int(g.at[b, "n"]) if pd.notna(g.at[b, "n"]) else 0 for b in PERFORMING_BUCKETS}
    t12 = {b: float(g.at[b, "t12"]) if pd.notna(g.at[b, "t12"]) else 0.0 for b in PERFORMING_BUCKETS}
    tl = {b: float(g.at[b, "tl"]) if pd.notna(g.at[b, "tl"]) else 0.0 for b in PERFORMING_BUCKETS}
    return pd12, pdl, n, t12, tl


def mob_band(mob: pd.Series) -> pd.Series:
    """Группа MOB: 0-6, 7-12, 13-24, 25+."""
    m = mob.to_numpy()
    return pd.Series(np.select([m <= 6, m <= 12, m <= 24], MOB_BANDS[:3], MOB_BANDS[3]), index=mob.index)


def segment_key(df: pd.DataFrame) -> pd.Series:
    """Ключ сегмента «бакет|группа MOB»."""
    return df["DPD_bucket"].astype(str) + "|" + mob_band(df["MOB"])


def estimate_segment_pd(df: pd.DataFrame, fd: pd.DataFrame, start_mi: int, end_mi: int,
                        min_obs: int) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, int]]:
    """PD12 и PD lifetime по сегментам бакет × MOB; только сегменты с числом строк ≥ min_obs."""
    act = df[(df["status"] == "active") & df["mi"].between(start_mi, end_mi)
             & df["DPD_bucket"].isin(PERFORMING_BUCKETS)]
    dmi = act["loan_id"].map(fd["default_mi"])
    g = pd.DataFrame({
        "k": segment_key(act), "w": (dmi > act["mi"]) & (dmi <= act["mi"] + 12), "e": dmi > act["mi"],
    }).groupby("k").agg(n=("w", "size"), pd12=("w", "mean"), pdl=("e", "mean"))
    g = g[g["n"] >= min_obs]
    return ({k: float(v) for k, v in g["pd12"].items()}, {k: float(v) for k, v in g["pdl"].items()},
            {k: int(v) for k, v in g["n"].items()})


def row_pd(df: pd.DataFrame, params: RiskParameters) -> Tuple[pd.Series, pd.Series]:
    """PD12 и PD lifetime каждой строки: по сегменту бакет × MOB, если он оценён, иначе по бакету."""
    pd12 = df["DPD_bucket"].map(params.pd12)
    pdl = df["DPD_bucket"].map(params.pd_lifetime)
    if params.pd12_segments:
        key = segment_key(df)
        pd12 = key.map(params.pd12_segments).combine_first(pd12)
        pdl = key.map(params.pd_lifetime_segments).combine_first(pdl)
    return pd12.fillna(0.0), pdl.fillna(0.0)


def closed_recovery_rates(df: pd.DataFrame, fd: pd.DataFrame, loans: pd.Index) -> pd.Series:
    """Доля EAD, взысканная после первого дефолта, по кредитам ``loans`` с завершённым взысканием."""
    last_status = df.groupby("loan_id", sort=False)["status"].last()
    f = fd.reindex(loans)
    f = f[(f["ead"] > 0) & last_status.reindex(f.index).isin(["written_off", "repaid"]).to_numpy()]
    rows = df[df["loan_id"].isin(f.index)]
    after = rows["MOB"] > rows["loan_id"].map(f["default_mob"])
    rec = rows[after].groupby("loan_id")["recovery_amount"].sum().reindex(f.index, fill_value=0.0)
    return rec / f["ead"]


def estimate_lgd_by_year(df: pd.DataFrame, fd: pd.DataFrame, start_mi: int,
                         end_mi: int) -> Tuple[Dict[str, float], Dict[str, int]]:
    """LGD = 1 − средняя доля взыскания по году первого дефолта (дефолты окна, взыскание завершено)."""
    in_window = fd.index[fd["default_mi"].between(start_mi, end_mi)]
    rr = closed_recovery_rates(df, fd, in_window)
    if rr.empty:
        return {}, {}
    g = rr.groupby((fd.loc[rr.index, "default_mi"] // 12).astype(int)).agg(["mean", "size"])
    return ({str(y): float(1.0 - v) for y, v in g["mean"].items()},
            {str(y): int(v) for y, v in g["size"].items()})


def estimate_ead_factor(df: pd.DataFrame, fd: pd.DataFrame, start_mi: int, end_mi: int,
                        min_obs: int = MIN_EAD_SEGMENT_OBS) -> Dict[str, Dict]:
    """Коэффициент EAD = Σ EAD при первом дефолте / Σ EAD строки по активным строкам окна, дефолтнувшим
    в горизонте (12 мес. или lifetime). По бакетам (без дефолтов — 1) и сегментам бакет × MOB с числом
    дефолтных строк ≥ ``min_obs``. Учитывает амортизацию тела и рост просроченных процентов до дефолта."""
    act = df[(df["status"] == "active") & df["mi"].between(start_mi, end_mi)
             & df["DPD_bucket"].isin(PERFORMING_BUCKETS)]
    dmi = act["loan_id"].map(fd["default_mi"])
    base = pd.DataFrame({"b": act["DPD_bucket"], "k": segment_key(act),
                         "now": act["balance_principal"] + act["overdue_interest"],
                         "d": act["loan_id"].map(fd["ead"])})
    out: Dict[str, Dict] = {}
    for name, mask in (("12", (dmi > act["mi"]) & (dmi <= act["mi"] + 12)), ("lifetime", dmi > act["mi"])):
        t = base[mask.to_numpy()]
        gb = t.groupby("b").agg(d=("d", "sum"), now=("now", "sum"), n=("d", "size")).reindex(PERFORMING_BUCKETS)
        gs = t.groupby("k").agg(d=("d", "sum"), now=("now", "sum"), n=("d", "size"))
        gs = gs[(gs["n"] >= min_obs) & (gs["now"] > 0)]
        out[name] = {b: float(gb.at[b, "d"] / gb.at[b, "now"]) if pd.notna(gb.at[b, "now"]) and gb.at[b, "now"] > 0
                     else 1.0 for b in PERFORMING_BUCKETS}
        out[name + "_obs"] = {b: int(gb.at[b, "n"]) if pd.notna(gb.at[b, "n"]) else 0 for b in PERFORMING_BUCKETS}
        out[name + "_seg"] = {str(k): float(v) for k, v in (gs["d"] / gs["now"]).items()}
        out[name + "_seg_obs"] = {str(k): int(v) for k, v in gs["n"].items()}
    return out


def row_ead_factor(df: pd.DataFrame, params: RiskParameters) -> Tuple[pd.Series, pd.Series]:
    """Коэффициенты EAD строки для горизонта 12 мес. и lifetime: сегмент, иначе бакет, иначе 1."""
    out = []
    for by_bucket, by_seg in ((params.ead_factor12, params.ead_factor12_segments),
                              (params.ead_factor_lifetime, params.ead_factor_lifetime_segments)):
        f = df["DPD_bucket"].map(by_bucket) if by_bucket else pd.Series(np.nan, index=df.index)
        if by_seg:
            f = segment_key(df).map(by_seg).combine_first(f)
        out.append(f.fillna(1.0).astype(float))
    return out[0], out[1]


def recovery_share_matrix(df: pd.DataFrame, fd: pd.DataFrame, loans: pd.Index,
                          width: Optional[int] = None) -> Tuple[np.ndarray, np.ndarray]:
    """Доли EAD, взысканные в месяцы j = 1 … W после первого дефолта, по кредитам ``loans`` (EAD > 0).

    Возвращает (S: дефолты × W, месяц дефолта). Месяц без строки (кредит закрыт) — доля 0.
    """
    f = fd.reindex(loans)
    f = f[f["ead"] > 0]
    if f.empty:
        return np.zeros((0, int(width or 0))), np.zeros(0, dtype=int)
    rows = df[df["loan_id"].isin(f.index)]
    j = (rows["MOB"] - rows["loan_id"].map(f["default_mob"])).to_numpy(dtype=int)
    share = (rows["recovery_amount"] / rows["loan_id"].map(f["ead"])).to_numpy()
    keep = j >= 1
    w = int(j[keep].max()) if width is None and keep.any() else int(width or 0)
    keep &= j <= w
    pos = pd.Index(f.index).get_indexer(rows["loan_id"].to_numpy()[keep])
    mat = np.zeros((len(f), w))
    np.add.at(mat, (pos, j[keep] - 1), share[keep])
    return mat, f["default_mi"].to_numpy(dtype=int)


def development_curve(mat: np.ndarray, dmi: np.ndarray, obs_end: int, mask: np.ndarray,
                      min_obs: int = 1) -> Tuple[np.ndarray, np.ndarray]:
    """R(j) «развитием»: средняя доля месяца j по дефолтам ``mask``, у которых месяц j виден к ``obs_end``.

    Возвращает (R, число дефолтов по j); если таких дефолтов меньше ``min_obs`` — R(j) = NaN.
    """
    w = mat.shape[1]
    seen = mask[:, None] & (dmi[:, None] + np.arange(1, w + 1)[None, :] <= obs_end)
    n = seen.sum(axis=0)
    total = np.where(seen, mat, 0.0).sum(axis=0)
    return np.where(n >= max(min_obs, 1), total / np.maximum(n, 1), np.nan), n


def estimate_recovery(df: pd.DataFrame, fd: pd.DataFrame, start_mi: int, end_mi: int) -> tuple:
    """Кривая R(j) по дефолтам окна «развитием»: в R(j) входят все дефолты, у которых виден месяц j
    (аудит У8: не только с завершённым взысканием, иначе оценка по усечённым данным смещена)."""
    loans = fd.index[fd["default_mi"].between(start_mi, end_mi)]
    mat, dmi = recovery_share_matrix(df, fd, loans)
    if mat.shape[1] == 0:
        return [], 1.0, 0
    curve, _ = development_curve(mat, dmi, int(df["mi"].max()), np.ones(len(dmi), dtype=bool))
    curve = np.nan_to_num(curve)
    ndef = int((dmi + 1 <= int(df["mi"].max())).sum())
    return [float(x) for x in curve], float(1.0 - curve.sum()), ndef


def recent_recovery_curves(df: pd.DataFrame, fd: pd.DataFrame, months: np.ndarray, window: int,
                           fallback: List[float], min_obs: int = MIN_LGD_OBS) -> np.ndarray:
    """Кривая взыскания на каждый месяц t по данным, известным на t (аудит У8), форма (месяцы × W).

    R_t(j) — по дефолтам последних ``window`` месяцев (t − window, t], у которых месяц j виден к t;
    если таких меньше ``min_obs`` — по всем дефолтам до t; если и их меньше — R(j) из ``fallback`` (TTC).
    """
    w = len(fallback)
    out = np.tile(np.asarray(fallback, dtype=float), (len(months), 1)) if w else np.zeros((len(months), 0))
    if w == 0:
        return out
    mat, dmi = recovery_share_matrix(df, fd, fd.index, width=w)
    for i, t in enumerate(np.asarray(months, dtype=int)):
        recent, _ = development_curve(mat, dmi, t, (dmi > t - window) & (dmi <= t), min_obs)
        wide, _ = development_curve(mat, dmi, t, dmi <= t, min_obs)
        out[i] = np.where(np.isnan(recent), np.where(np.isnan(wide), out[i], wide), recent)
    return out


def estimate_parameters(df: pd.DataFrame, start: str, end: str, fd: Optional[pd.DataFrame] = None,
                        min_segment_obs: int = MIN_SEGMENT_OBS) -> RiskParameters:
    fd = first_defaults(df) if fd is None else fd
    s, e = ym_index(start), ym_index(end)
    pd12, pdl, n, t12, tl = estimate_pd(df, fd, s, e)
    seg12, segl, segn = estimate_segment_pd(df, fd, s, e, min_segment_obs)
    curve, lgd, ndef = estimate_recovery(df, fd, s, e)
    ef = estimate_ead_factor(df, fd, s, e)
    lgd_y, lgd_n = estimate_lgd_by_year(df, fd, s, e)
    return RiskParameters(start, end, pd12, pdl, n, curve, lgd, ndef, t12, tl,
                          pd12_segments=seg12, pd_lifetime_segments=segl, segment_observations=segn,
                          min_segment_obs=min_segment_obs,
                          ead_factor12=ef["12"], ead_factor_lifetime=ef["lifetime"],
                          ead_factor12_segments=ef["12_seg"], ead_factor_lifetime_segments=ef["lifetime_seg"],
                          ead_factor_obs12={**ef["12_obs"], **ef["12_seg_obs"]},
                          ead_factor_obs_lifetime={**ef["lifetime_obs"], **ef["lifetime_seg_obs"]},
                          lgd_by_year=lgd_y, lgd_by_year_obs=lgd_n)


# ----------------------------------------------------------------------------
# Прогнозная поправка PD (макросценарии)
# ----------------------------------------------------------------------------

def load_macro_series(driver: str = "rate_cbr", project_root: Path = PROJECT_ROOT,
                      start_year: int = 2010, end_year: int = 2035) -> pd.Series:
    """Помесячный ряд макрофактора из macro_reference.json (как в модулях 1–2), индекс mi."""
    monthly = load_monthly_macro(project_root / "credit_simulation" / "config" / "macro_reference.json",
                                 start_year, end_year)
    return pd.Series({ym_index(k[:7]): float(getattr(v, driver)) for k, v in monthly.items()}).sort_index()


def forward_average(z: pd.Series, horizon: int) -> pd.Series:
    """Среднее значение фактора за месяцы t+1 … t+horizon (NaN, если ряд короче)."""
    z = z.sort_index()
    return z.rolling(horizon).mean().shift(-horizon)


def wls_beta(a: np.ndarray, e: np.ndarray, zf: np.ndarray, lags: int) -> Tuple[float, float, float]:
    """Взвешенная МНК-оценка β в log(a / e) = c + β·(zf − z̄) и её стандартная ошибка (Ньюи–Уэст).

    Месяцы — в хронологическом порядке. Исходы соседних месяцев перекрываются (окна дефолтов
    по 12 месяцев), поэтому остатки автокоррелированы: ошибка считается с ``lags`` лагами и весами
    Бартлетта. Веса — e. Возвращает (β, se, z̄); при < 3 месяцах или нулевом разбросе фактора — (0, 0, z̄).
    """
    a, e, zf = (np.asarray(v, dtype=float) for v in (a, e, zf))
    w = e / e.sum()
    zbar = float(np.sum(w * zf))
    x = zf - zbar
    y = np.log(a / e)
    sxx = float(np.sum(w * x * x))
    if len(a) < 3 or sxx <= 1e-12:
        return 0.0, 0.0, zbar
    ybar = float(np.sum(w * y))
    beta = float(np.sum(w * x * (y - ybar)) / sxx)
    u = w * x * (y - ybar - beta * x)
    s = float(np.sum(u * u))
    for lag in range(1, min(lags, len(u) - 1) + 1):
        s += 2.0 * (1.0 - lag / (lags + 1.0)) * float(np.sum(u[lag:] * u[:-lag]))
    return beta, float(np.sqrt(max(s, 0.0)) / sxx), zbar


def shrink_beta(beta: float, se: float, prior_mean: float, prior_sd: Optional[float]) -> float:
    """Апостериорное среднее β при нормальном априорном N(β₀, τ²): β₀ + (β̂ − β₀)·τ² / (τ² + se²)."""
    if prior_sd is None:
        return float(beta)
    tau2 = float(prior_sd) ** 2
    return float(prior_mean + (beta - prior_mean) * tau2 / (tau2 + float(se) ** 2))


def macro_regression(df: pd.DataFrame, fd: pd.DataFrame, pd12: Any, z: pd.Series,
                     start_mi: int, end_mi: int, horizon: int = 12) -> Tuple[float, float, float, int]:
    """(β, se, z̄, число месяцев) регрессии log(факт / TTC-прогноз) на средний фактор вперёд."""
    """Чувствительность β дефолтов к макро: WLS log(факт / TTC-прогноз) месяца t на среднее фактора за t+1 … t+h.

    Факт — число активных кредитов месяца t с первым дефолтом в t+1 … t+12; прогноз — Σ PD12 TTC
    их сегментов (``pd12`` — RiskParameters: бакет × MOB с откатом на бакет; или словарь по бакетам);
    веса — прогноз. Возвращает (β, z̄ — взвешенное среднее фактора, число месяцев).
    """
    act = df[(df["status"] == "active") & df["mi"].between(start_mi, end_mi)]
    dmi = act["loan_id"].map(fd["default_mi"])
    hit = (dmi > act["mi"]) & (dmi <= act["mi"] + 12)
    expected = row_pd(act, pd12)[0] if isinstance(pd12, RiskParameters) else act["DPD_bucket"].map(pd12).fillna(0.0)
    g = pd.DataFrame({
        "a": hit.groupby(act["mi"]).sum(),
        "e": expected.groupby(act["mi"]).sum(),
    })
    g["zf"] = forward_average(z, horizon).reindex(g.index)
    g = g[(g["a"] > 0) & (g["e"] > 0) & g["zf"].notna()]
    if g.empty:
        return 0.0, 0.0, float(z.mean()), 0
    g = g.sort_index()
    beta, se, zbar = wls_beta(g["a"].to_numpy(), g["e"].to_numpy(), g["zf"].to_numpy(), lags=horizon - 1)
    return beta, se, zbar, int(len(g))


def estimate_macro_sensitivity(df: pd.DataFrame, fd: pd.DataFrame, pd12: Any, z: pd.Series,
                               start_mi: int, end_mi: int, horizon: int = 12) -> Tuple[float, float, int]:
    """Чувствительность β без сжатия: (β, z̄, число месяцев); см. ``macro_regression``."""
    beta, _, zbar, n = macro_regression(df, fd, pd12, z, start_mi, end_mi, horizon)
    return beta, zbar, n


def forward_looking_settings(df: pd.DataFrame, fd: pd.DataFrame, pd12: Any, z: pd.Series,
                             sc: ScenarioSettings, start_mi: int, end_mi: int) -> Dict[str, Any]:
    beta_raw, se, zbar, n = macro_regression(df, fd, pd12, z, start_mi, end_mi, sc.horizon_months)
    beta = shrink_beta(beta_raw, se, sc.beta_prior_mean, sc.beta_prior_sd)
    zf = forward_average(z, sc.horizon_months)
    zf = zf[(zf.index >= start_mi) & (zf.index <= end_mi)].dropna()
    z_range = float(zf.max() - zf.min()) if not zf.empty else 0.0  # узкий размах — β оценена ненадёжно
    clip = sc.clip_to_estimation_range and not zf.empty
    return {"driver": sc.driver, "horizon_months": sc.horizon_months, "beta": beta, "z_mean": zbar,
            "z_range": z_range, "beta_raw": beta_raw, "beta_se": se,
            # диапазон фактора, на котором оценена β; за его пределы зависимость не продлевается
            "z_min": float(zf.min()) if clip else None, "z_max": float(zf.max()) if clip else None,
            "beta_prior_mean": float(sc.beta_prior_mean),
            "beta_prior_sd": None if sc.beta_prior_sd is None else float(sc.beta_prior_sd),
            "months": n, "multiplier_bounds": [float(b) for b in sc.multiplier_bounds],
            # LGD по дефолтам последних N месяцев на месяц строки (аудит У8); None — LGD окна
            "lgd_recent_months": sc.lgd_recent_months,
            "scenarios": [s.model_dump() for s in sc.scenarios]}


def scenario_multipliers(z_now: np.ndarray, fl: Dict[str, Any]) -> np.ndarray:
    """Множители PD12 по сценариям, форма (сценарии × строки): exp(β·(z − z̄)) в границах.

    z = z_T + Δ_s, ограниченный диапазоном [z_min, z_max] окна оценки β, если он задан (аудит С5).
    """
    lo, hi = fl["multiplier_bounds"]
    shifts = np.array([s["rate_cbr_shift"] for s in fl["scenarios"]], dtype=float)[:, None]
    z = np.asarray(z_now, dtype=float)[None, :] + shifts
    if fl.get("z_min") is not None and fl.get("z_max") is not None:
        z = np.clip(z, fl["z_min"], fl["z_max"])
    return np.clip(np.exp(fl["beta"] * (z - fl["z_mean"])), lo, hi)


def forward_pd(pd12: np.ndarray, pdl: np.ndarray, mult: np.ndarray,
               weights: Sequence[float]) -> Tuple[np.ndarray, np.ndarray]:
    """Взвешенные по сценариям PD12 и PD lifetime.

    PD12_s = min(1, PD12 × M_s); поправка lifetime — только на первый год: PDL_s = PDL + (PD12_s − PD12).
    """
    pd12 = np.asarray(pd12, dtype=float)[None, :]
    pdl = np.asarray(pdl, dtype=float)[None, :]
    pd12_s = np.minimum(1.0, pd12 * mult)
    pdl_s = np.clip(pdl + pd12_s - pd12, 0.0, 1.0)
    w = np.asarray(weights, dtype=float)[:, None]
    return (w * pd12_s).sum(axis=0), (w * pdl_s).sum(axis=0)


def clip_note(fl: Dict[str, Any]) -> str:
    """Подпись к отчёту: диапазон фактора, которым ограничена поправка (пусто, если ограничения нет)."""
    lo, hi = fl.get("z_min"), fl.get("z_max")
    if lo is None or hi is None or pd.isna(lo) or pd.isna(hi):
        return ""
    return f", ставка сценария ограничена {lo:.2f}–{hi:.2f}"


def weighted_multiplier(z_now: float, fl: Dict[str, Any]) -> float:
    """Средневзвешенный множитель PD12 при значении фактора z_now (для отчётов)."""
    m = scenario_multipliers(np.array([z_now]), fl)[:, 0]
    return float(np.dot([s["weight"] for s in fl["scenarios"]], m))


# ----------------------------------------------------------------------------
# ECL и агрегаты
# ----------------------------------------------------------------------------

def discounted_tail_rows(curves: np.ndarray, cidx: np.ndarray, k: np.ndarray, r: np.ndarray,
                         chunk: int = 200_000) -> np.ndarray:
    """Σ_{j>k} R_c(j) × (1+r)^−(j−k) для строк с кривой ``curves[cidx]``; считается кусками по памяти."""
    out = np.zeros(len(k))
    if curves.shape[1] == 0:
        return out
    for a in range(0, len(k), chunk):
        b = min(a + chunk, len(k))
        out[a:b] = _discounted_tail_block(curves[cidx[a:b]], k[a:b], r[a:b])
    return out


def _discounted_tail_block(rc: np.ndarray, k: np.ndarray, r: np.ndarray) -> np.ndarray:
    j = np.arange(1, rc.shape[1] + 1)[None, :]
    lag = j - k[:, None]
    w = np.where(lag > 0, rc * (1.0 + r[:, None]) ** (-np.maximum(lag, 0)), 0.0)
    return w.sum(axis=1)


def compute_ecl(df: pd.DataFrame, params: RiskParameters, fd: pd.DataFrame,
                monthly_rate: Optional[pd.Series] = None, macro: Optional[pd.Series] = None) -> pd.DataFrame:
    """Стадия и ECL каждой строки факта.

    ``monthly_rate`` — месячная ставка кредита (interest_rate / 1200), индекс loan_id.
    Если задана, ECL дисконтируется (design.md change ``ncl-discounting``).
    Если ``params.forward_looking`` не пусто, PD взвешиваются по макросценариям; ``macro`` —
    ряд фактора по месяцам (индекс mi), design.md change ``ncl-forward-looking``.
    """
    ead = df["balance_principal"] + df["overdue_interest"]
    s3 = (df["overdue_days"] >= 90) | (df["status"] == "default")
    s2 = ~s3 & (df["overdue_days"] >= 30)
    stage = np.where(s3, 3, np.where(s2, 2, 1))

    pd12, pdl = row_pd(df, params)
    fl = params.forward_looking
    if fl:
        if macro is None:
            raise ValueError("для прогнозного ECL нужен ряд макрофактора (macro)")
        z_now = df["mi"].map(macro).fillna(fl["z_mean"]).to_numpy(dtype=float)
        a, b = forward_pd(pd12.to_numpy(dtype=float), pdl.to_numpy(dtype=float), scenario_multipliers(z_now, fl),
                          [s["weight"] for s in fl["scenarios"]])
        pd12, pdl = pd.Series(a, index=df.index), pd.Series(b, index=df.index)
    k = (df["MOB"] - df["loan_id"].map(fd["default_mob"])).fillna(0).clip(lower=0).astype(int).to_numpy()
    ead_def = df["loan_id"].map(fd["ead"]).fillna(ead)
    f12, flife = row_ead_factor(df, params)
    ead_at_default = np.where(stage == 1, ead * f12, ead * flife)  # EAD на дату дефолта (аудит У5)

    # Кривая взыскания строки: TTC или, в прогнозном режиме, по недавним дефолтам на месяц строки (аудит У8)
    if fl and fl.get("lgd_recent_months"):
        months = np.unique(df["mi"].to_numpy(dtype=int))
        curves = recent_recovery_curves(df, fd, months, int(fl["lgd_recent_months"]), params.recovery_curve,
                                        int(fl.get("lgd_min_obs", MIN_LGD_OBS)))
        cidx = np.searchsorted(months, df["mi"].to_numpy(dtype=int))
    else:
        curves = np.asarray(params.recovery_curve, dtype=float)[None, :]
        cidx = np.zeros(len(df), dtype=int)

    if monthly_rate is None:
        tails = np.concatenate([np.cumsum(curves[:, ::-1], axis=1)[:, ::-1], np.zeros((len(curves), 1))], axis=1)
        lgd_row = 1.0 - tails[cidx, 0] if curves.shape[1] else np.full(len(df), params.lgd)
        ecl = np.where(stage == 1, pd12, pdl) * lgd_row * ead_at_default
        ecl_s3 = np.maximum(0.0, ead - ead_def * tails[cidx, np.minimum(k, tails.shape[1] - 1)])
    else:
        rate = df["loan_id"].map(monthly_rate).fillna(0.0).to_numpy(dtype=float)
        lgd_disc = 1.0 - discounted_tail_rows(curves, cidx, np.zeros(len(df), dtype=int), rate)
        tau = np.where(stage == 1, df["DPD_bucket"].map(params.ttd12).fillna(0.0),
                       df["DPD_bucket"].map(params.ttd_lifetime).fillna(0.0))
        pd_row = np.where(stage == 1, pd12, pdl)
        ecl = pd_row * lgd_disc * ead_at_default * (1.0 + rate) ** (-tau)
        ecl_s3 = np.zeros(len(df))
        m3 = stage == 3
        tail3 = discounted_tail_rows(curves, cidx[m3], k[m3], rate[m3])
        ecl_s3[m3] = np.maximum(0.0, ead.to_numpy()[m3] - ead_def.to_numpy()[m3] * tail3)
    ecl = np.where(stage == 3, ecl_s3, ecl)

    return pd.DataFrame({"mi": df["mi"], "stage": stage, "ead": ead, "ecl": ecl,
                         "balance": ead,   # валовый портфель: тело + просроченные проценты (аудит У6)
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
    # средний портфель месяца — (портфель_{t−1} + портфель_t)/2; до первого месяца данных портфель 0
    g["avg_gross"] = (g["gross"].shift(1, fill_value=0.0) + g["gross"]) / 2
    g["cor_annualized"] = (g["provision_charge"] * 12 / g["avg_gross"].where(g["avg_gross"] > 0)).fillna(0.0)
    g["coverage"] = (g["reserve"] / g["gross"].where(g["gross"] > 0)).fillna(0.0)
    g["stage2_share"] = (g["s2_bal"] / g["gross"].where(g["gross"] > 0)).fillna(0.0)
    g["stage3_share"] = (g["s3_bal"] / g["gross"].where(g["gross"] > 0)).fillna(0.0)
    g["stage3_coverage"] = (g["s3_reserve"] / g["s3_ead"].where(g["s3_ead"] > 0)).fillna(0.0)
    g = g.reset_index()
    g.insert(0, "period_month", index_to_month(g["mi"]))
    return g.drop(columns=["s2_bal", "s3_bal"])


def annual_ncl(monthly: pd.DataFrame) -> pd.DataFrame:
    """Годовые показатели. Средний портфель года — среднее помесячных средних (портфель_{t−1} + портфель_t)/2,
    то же определение, что у помесячного CoR. Без колонки ``avg_gross`` портфель до первого месяца
    кадра считается равным портфелю первого месяца."""
    m = monthly.assign(year=monthly["period_month"].dt.year)
    if "avg_gross" not in m:
        m["avg_gross"] = (m["gross"].shift(1).fillna(m["gross"]) + m["gross"]) / 2
    a = m.groupby("year").agg(
        provision_charge=("provision_charge", "sum"), write_offs=("write_offs", "sum"),
        recoveries=("recoveries", "sum"), avg_gross=("avg_gross", "mean"),
        new_defaults=("new_defaults", "sum"), new_default_ead=("new_default_ead", "sum"),
        reserve_end=("reserve", "last"), coverage_end=("coverage", "last"),
        stage3_share_end=("stage3_share", "last"), stage3_coverage_end=("stage3_coverage", "last"),
    ).reset_index()
    a["cor"] = a["provision_charge"] / a["avg_gross"].where(a["avg_gross"] > 0)
    a["ncl_rate"] = a["write_offs"] / a["avg_gross"].where(a["avg_gross"] > 0)
    return a


def load_monthly_rates(engine: Engine) -> pd.Series:
    """Месячная ставка кредита (interest_rate, % годовых / 1200), индекс loan_id."""
    with engine.begin() as conn:
        r = pd.read_sql(text("SELECT loan_id, interest_rate FROM loan_issue"), conn)
    return (r.set_index("loan_id")["interest_rate"] / 1200.0).astype(float)


def run_ncl(df: pd.DataFrame, start: str, end: str, monthly_rate: Optional[pd.Series] = None,
            scenarios: Optional[ScenarioSettings] = None, macro: Optional[pd.Series] = None,
            min_segment_obs: int = MIN_SEGMENT_OBS) -> dict:
    """Полный расчёт: параметры, помесячные и годовые показатели в окне [start, end].

    С ``monthly_rate`` ECL дисконтируется по ставке кредита. Со ``scenarios`` PD взвешиваются
    по макросценариям (β оценивается на том же окне); ``macro`` по умолчанию — из macro_reference.json.
    """
    fd = first_defaults(df)
    params = estimate_parameters(df, start, end, fd, min_segment_obs)
    params.discounted = monthly_rate is not None
    if scenarios is not None:
        macro = load_macro_series(scenarios.driver) if macro is None else macro
        params.forward_looking = forward_looking_settings(df, fd, params, macro, scenarios,
                                                          ym_index(start), ym_index(end))
    monthly = monthly_ncl(compute_ecl(df, params, fd, monthly_rate, macro), fd)
    s, e = ym_index(start), ym_index(end)
    monthly = monthly[monthly["mi"].between(s, e)].drop(columns=["mi"]).reset_index(drop=True)
    return {"parameters": params, "monthly": monthly, "annual": annual_ncl(monthly)}


# ----------------------------------------------------------------------------
# Проверка вне выборки
# ----------------------------------------------------------------------------

class HorizonUnavailable(ValueError):
    """В данных нет 12 месяцев после даты backtest."""


def backtest(df: pd.DataFrame, start: str, end: str, asof: str,
             scenarios: Optional[ScenarioSettings] = None, macro: Optional[pd.Series] = None) -> pd.DataFrame:
    """PD12, оценённая по данным до ``asof``, против фактических дефолтов следующих 12 месяцев.

    Окно оценки PD — от ``start`` до asof−12 (исход наблюдений полностью виден к asof);
    LGD — по дефолтам с завершённым к asof взысканием. Для сравнения выводится PD12,
    оценённая на всём окне ``start`` … ``end`` (in-sample). Со ``scenarios`` добавляется прогноз
    с макропоправкой: β по тому же окну, фактор — его значение на дату asof.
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
    pd12 = row_pd(snap, oos)[0]
    pd12_fl = pd.Series(np.nan, index=snap.index)
    fl: Dict[str, Any] = {}
    lgd_fl = np.nan
    if scenarios is not None:
        macro = load_macro_series(scenarios.driver) if macro is None else macro
        fl = forward_looking_settings(known, first_defaults(known), oos, macro[macro.index <= t], scenarios,
                                      ym_index(start), t - 12)
        z_t = float(macro.get(t, fl["z_mean"]))
        pd12_fl = pd12 * weighted_multiplier(z_t, fl)  # PD12 ≪ 1, ограничение min(1, ·) не срабатывает
        if fl.get("lgd_recent_months"):
            rc = recent_recovery_curves(known, first_defaults(known), np.array([t]), int(fl["lgd_recent_months"]),
                                        oos.recovery_curve)
            lgd_fl = float(1.0 - rc[0].sum())
    ead_t = snap["balance_principal"] + snap["overdue_interest"]
    f12 = row_ead_factor(snap, oos)[0]
    rr = closed_recovery_rates(df, fd_full, fd_full.index[fd_full["default_mi"].between(t + 1, t + 12)])
    frame = pd.DataFrame({
        "bucket": snap["DPD_bucket"],
        "loans": 1,
        "predicted_defaults": pd12,
        "predicted_defaults_fl": pd12_fl,
        "actual_defaults": defaulted.astype(int),
        "predicted_default_ead": pd12 * f12 * ead_t,
        "f12_ead": f12 * ead_t,
        "actual_default_ead": snap["loan_id"].map(fd_full["ead"]).where(defaulted, 0.0),
        "ead_t": ead_t,
    })
    g = frame.groupby("bucket").sum(min_count=1).reindex(PERFORMING_BUCKETS)
    g[["loans", "actual_defaults"]] = g[["loans", "actual_defaults"]].fillna(0).astype(int)
    g.loc["всего"] = g.sum()
    g["pd12_out_of_sample"] = [oos.pd12[b] for b in PERFORMING_BUCKETS] + [np.nan]
    g["pd12_in_sample"] = [full.pd12[b] for b in PERFORMING_BUCKETS] + [np.nan]
    g["actual_default_rate"] = g["actual_defaults"] / g["loans"].where(g["loans"] > 0)
    g["actual_to_predicted"] = g["actual_defaults"] / g["predicted_defaults"].where(g["predicted_defaults"] > 0)
    g["actual_to_predicted_ead"] = g["actual_default_ead"] / g["predicted_default_ead"].where(
        g["predicted_default_ead"] > 0)
    g["actual_to_predicted_fl"] = g["actual_defaults"] / g["predicted_defaults_fl"].where(g["predicted_defaults_fl"] > 0)
    g["fl_beta"] = fl.get("beta", np.nan)
    g["fl_z_range"] = fl.get("z_range", np.nan)
    g["fl_z_min"] = np.nan if fl.get("z_min") is None else fl["z_min"]
    g["fl_z_max"] = np.nan if fl.get("z_max") is None else fl["z_max"]
    g["fl_beta_raw"] = fl.get("beta_raw", np.nan)
    g["fl_beta_se"] = fl.get("beta_se", np.nan)
    g["fl_multiplier"] = weighted_multiplier(z_t, fl) if fl else np.nan
    g["ead_factor12"] = g["f12_ead"] / g["ead_t"].where(g["ead_t"] > 0)
    g["lgd_out_of_sample"] = oos.lgd
    g["lgd_in_sample"] = full.lgd
    g["lgd_fl"] = lgd_fl
    g["lgd_actual"] = float(1.0 - rr.mean()) if len(rr) else np.nan
    g["lgd_actual_defaults"] = int(len(rr))
    g = g.reset_index()
    g.insert(0, "asof", asof)
    g["pd_window"] = f"{oos.window_start}..{oos.window_end}"
    return g[["asof", "bucket", "loans", "pd12_out_of_sample", "pd12_in_sample", "predicted_defaults",
              "actual_defaults", "actual_default_rate", "actual_to_predicted", "predicted_default_ead",
              "actual_default_ead", "actual_to_predicted_ead", "ead_factor12", "lgd_out_of_sample", "lgd_in_sample",
              "lgd_fl", "lgd_actual", "lgd_actual_defaults", "pd_window",
              "predicted_defaults_fl", "actual_to_predicted_fl", "fl_beta", "fl_beta_raw", "fl_beta_se", "fl_z_range",
              "fl_z_min", "fl_z_max", "fl_multiplier"]]


# ----------------------------------------------------------------------------
# Хранение результатов в базе
# ----------------------------------------------------------------------------

def parameters_to_rows(p: RiskParameters) -> pd.DataFrame:
    rows = [("window_start", p.window_start, None, None), ("window_end", p.window_end, None, None),
            ("lgd", "all", p.lgd, p.defaults_for_lgd), ("discounted", "all", float(p.discounted), None)]
    for b in PERFORMING_BUCKETS:
        rows.append(("pd12", b, p.pd12[b], p.pd_observations[b]))
        rows.append(("pd_lifetime", b, p.pd_lifetime[b], p.pd_observations[b]))
        rows.append(("ttd12", b, p.ttd12.get(b, 0.0), p.pd_observations[b]))
        rows.append(("ttd_lifetime", b, p.ttd_lifetime.get(b, 0.0), p.pd_observations[b]))
    rows += [("recovery", str(j), r, p.defaults_for_lgd) for j, r in enumerate(p.recovery_curve, start=1)]
    rows += [("lgd_year", y, v, p.lgd_by_year_obs.get(y)) for y, v in sorted(p.lgd_by_year.items())]
    for name, by_b, by_s, obs in (("ead_factor12", p.ead_factor12, p.ead_factor12_segments, p.ead_factor_obs12),
                                  ("ead_factor_lifetime", p.ead_factor_lifetime, p.ead_factor_lifetime_segments,
                                   p.ead_factor_obs_lifetime)):
        rows += [(name, k, v, obs.get(k)) for k, v in by_b.items()]
        rows += [(name + "_seg", k, v, obs.get(k)) for k, v in sorted(by_s.items())]
    rows.append(("min_segment_obs", "all", float(p.min_segment_obs), None))
    for k in sorted(p.pd12_segments):
        rows.append(("pd12_seg", k, p.pd12_segments[k], p.segment_observations.get(k)))
        rows.append(("pd_lifetime_seg", k, p.pd_lifetime_segments[k], p.segment_observations.get(k)))
    fl = p.forward_looking
    if fl:
        rows += [("fl_beta", fl["driver"], fl["beta"], fl["months"]), ("fl_z_mean", fl["driver"], fl["z_mean"], None),
                 ("fl_z_range", fl["driver"], fl.get("z_range", 0.0), None),
                 ("fl_beta_raw", fl["driver"], fl.get("beta_raw", fl["beta"]), None),
                 ("fl_beta_se", fl["driver"], fl.get("beta_se", 0.0), None),
                 ("fl_beta_prior", "mean", fl.get("beta_prior_mean", 0.0), None),
                 ("fl_horizon", "all", float(fl["horizon_months"]), None),
                 ("fl_bounds", "low", fl["multiplier_bounds"][0], None),
                 ("fl_bounds", "high", fl["multiplier_bounds"][1], None)]
        if fl.get("z_min") is not None and fl.get("z_max") is not None:
            rows += [("fl_z_bounds", "low", fl["z_min"], None), ("fl_z_bounds", "high", fl["z_max"], None)]
        if fl.get("beta_prior_sd") is not None:
            rows.append(("fl_beta_prior", "sd", fl["beta_prior_sd"], None))
        if fl.get("lgd_recent_months"):
            rows.append(("fl_lgd_recent", "months", float(fl["lgd_recent_months"]), None))
        for sc in fl["scenarios"]:
            rows += [("fl_weight", sc["name"], sc["weight"], None), ("fl_shift", sc["name"], sc["rate_cbr_shift"], None)]
    return pd.DataFrame(rows, columns=["parameter", "key", "value", "observations"])


def parameters_from_rows(df: pd.DataFrame) -> RiskParameters:
    def by_key(name: str) -> pd.DataFrame:
        return df[df["parameter"] == name].set_index("key")

    pd12, pdl, lgd = by_key("pd12"), by_key("pd_lifetime"), by_key("lgd")
    t12, tl, disc = by_key("ttd12"), by_key("ttd_lifetime"), by_key("discounted")
    rec = by_key("recovery")
    rec = rec.set_index(rec.index.astype(int)).sort_index()
    fl: Dict[str, Any] = {}
    beta = by_key("fl_beta")
    if not beta.empty:
        weights, shifts, bounds = by_key("fl_weight"), by_key("fl_shift"), by_key("fl_bounds")
        raw, se, prior = by_key("fl_beta_raw"), by_key("fl_beta_se"), by_key("fl_beta_prior")
        zb = by_key("fl_z_bounds")  # нет строк (база до аудита С5) — без ограничения фактора
        fl = {"driver": str(beta.index[0]), "horizon_months": int(by_key("fl_horizon")["value"].iloc[0]),
              "beta": float(beta["value"].iloc[0]), "z_mean": float(by_key("fl_z_mean")["value"].iloc[0]),
              "z_range": float(by_key("fl_z_range")["value"].iloc[0]) if not by_key("fl_z_range").empty else 0.0,
              "months": int(beta["observations"].iloc[0]),
              # без строк сжатия (база до #36) — β без сжатия
              "beta_raw": float(raw["value"].iloc[0]) if not raw.empty else float(beta["value"].iloc[0]),
              "beta_se": float(se["value"].iloc[0]) if not se.empty else 0.0,
              "beta_prior_mean": float(prior.at["mean", "value"]) if "mean" in prior.index else 0.0,
              "beta_prior_sd": float(prior.at["sd", "value"]) if "sd" in prior.index else None,
              "z_min": float(zb.at["low", "value"]) if "low" in zb.index else None,
              "z_max": float(zb.at["high", "value"]) if "high" in zb.index else None,
              # нет строки (база до аудита У8) — LGD окна
              "lgd_recent_months": (int(by_key("fl_lgd_recent").at["months", "value"])
                                    if "months" in by_key("fl_lgd_recent").index else None),
              "multiplier_bounds": [float(bounds.at["low", "value"]), float(bounds.at["high", "value"])],
              "scenarios": [{"name": str(n), "weight": float(weights.at[n, "value"]),
                             "rate_cbr_shift": float(shifts.at[n, "value"])} for n in weights.index]}
    seg12, segl, mso = by_key("pd12_seg"), by_key("pd_lifetime_seg"), by_key("min_segment_obs")

    def values(name: str) -> Dict[str, float]:
        return {str(k): float(v) for k, v in by_key(name)["value"].items()}

    def counts(*names: str) -> Dict[str, int]:
        return {str(k): int(v) for n in names for k, v in by_key(n)["observations"].dropna().items()}
    # нет строк (база до аудита У5) — коэффициент EAD 1, LGD по годам не оценён
    return RiskParameters(
        window_start=str(by_key("window_start").index[0]),
        window_end=str(by_key("window_end").index[0]),
        pd12={b: float(pd12.at[b, "value"]) for b in PERFORMING_BUCKETS},
        pd_lifetime={b: float(pdl.at[b, "value"]) for b in PERFORMING_BUCKETS},
        pd_observations={b: int(pd12.at[b, "observations"]) for b in PERFORMING_BUCKETS},
        recovery_curve=[float(v) for v in rec["value"]],
        lgd=float(lgd.at["all", "value"]),
        defaults_for_lgd=int(lgd.at["all", "observations"]),
        ttd12={b: float(t12.at[b, "value"]) for b in PERFORMING_BUCKETS if b in t12.index},
        ttd_lifetime={b: float(tl.at[b, "value"]) for b in PERFORMING_BUCKETS if b in tl.index},
        discounted=bool(disc["value"].iloc[0]) if not disc.empty else False,
        forward_looking=fl,
        pd12_segments={str(k): float(v) for k, v in seg12["value"].items()},
        pd_lifetime_segments={str(k): float(v) for k, v in segl["value"].items()},
        segment_observations={str(k): int(v) for k, v in seg12["observations"].items()},
        min_segment_obs=int(mso["value"].iloc[0]) if not mso.empty else MIN_SEGMENT_OBS,
        ead_factor12=values("ead_factor12"), ead_factor_lifetime=values("ead_factor_lifetime"),
        ead_factor12_segments=values("ead_factor12_seg"),
        ead_factor_lifetime_segments=values("ead_factor_lifetime_seg"),
        ead_factor_obs12=counts("ead_factor12", "ead_factor12_seg"),
        ead_factor_obs_lifetime=counts("ead_factor_lifetime", "ead_factor_lifetime_seg"),
        lgd_by_year=values("lgd_year"), lgd_by_year_obs=counts("lgd_year"),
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
    parser.add_argument("--discount", action="store_true",
                        help="дисконтировать ECL по ставке кредита (interest_rate / 12)")
    parser.add_argument("--forward-looking", action="store_true",
                        help="взвесить PD по макросценариям из --scenarios")
    parser.add_argument("--scenarios", default=str(SCENARIOS_PATH), help="файл макросценариев (JSON)")
    parser.add_argument("--backtest", metavar="YYYY-MM",
                        help="проверка вне выборки: PD12 по данным до даты против дефолтов следующих 12 мес.")
    args = parser.parse_args(argv)

    engine = create_engine(args.conn, future=True)
    df = load_facts(engine)
    if df.empty:
        print("credit_fact_history пуста. Запустите модули 1 и 2.")
        return
    scenarios = load_ncl_scenarios(Path(args.scenarios)) if args.forward_looking else None
    if args.backtest:
        run_backtest_cli(df, args, scenarios)
        return
    res = run_ncl(df, args.start, args.end, load_monthly_rates(engine) if args.discount else None, scenarios)
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    res["monthly"].to_csv(out / "ncl_monthly.csv", index=False)
    res["annual"].to_csv(out / "ncl_annual.csv", index=False)
    (out / "ncl_parameters.json").write_text(
        json.dumps(asdict(res["parameters"]), ensure_ascii=False, indent=2), encoding="utf-8")
    save_results(engine, res)

    p = res["parameters"]
    print(f"LGD = {p.lgd:.1%} (по {p.defaults_for_lgd} дефолтам); "
          f"дисконтирование: {'да' if p.discounted else 'нет'}")
    print("PD12:", {b: round(v, 4) for b, v in p.pd12.items()})
    print("Коэффициент EAD (12 мес. / lifetime):",
          {b: (round(p.ead_factor12.get(b, 1.0), 3), round(p.ead_factor_lifetime.get(b, 1.0), 3))
           for b in PERFORMING_BUCKETS})
    if p.lgd_by_year:
        print("LGD по году дефолта:", {y: f"{v:.1%} ({p.lgd_by_year_obs.get(y)})" for y, v in p.lgd_by_year.items()})
    if p.forward_looking:
        fl = p.forward_looking
        z_end = float(load_macro_series(fl["driver"]).get(ym_index(args.end), fl["z_mean"]))
        print(f"Прогнозная поправка: beta = {fl['beta']:.4f} на 1 п.п. {fl['driver']} (по {fl['months']} мес.; "
              f"оценка {fl.get('beta_raw', fl['beta']):.4f} ± {fl.get('beta_se', 0.0):.4f}, сжатие к "
              f"{fl.get('beta_prior_mean', 0.0):g} с τ = {fl.get('beta_prior_sd')}), "
              f"средний фактор {fl['z_mean']:.2f}, размах {fl.get('z_range', 0.0):.2f} п.п.{clip_note(fl)}; множитель PD12 на {args.end}: {weighted_multiplier(z_end, fl):.3f}")
    cols = ["year", "cor", "ncl_rate", "coverage_end", "stage3_share_end", "new_defaults"]
    print(res["annual"][cols].to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print(f"Сохранено в {out} и в таблицы {', '.join(NCL_TABLES)}")


def run_backtest_cli(df: pd.DataFrame, args: argparse.Namespace,
                     scenarios: Optional[ScenarioSettings] = None) -> None:
    try:
        bt = backtest(df, args.start, args.end, args.backtest, scenarios)
    except HorizonUnavailable as exc:
        print(f"Горизонт проверки недоступен. {exc}")
        return
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    bt.to_csv(out / "ncl_backtest.csv", index=False)
    cols = ["bucket", "loans", "pd12_out_of_sample", "pd12_in_sample", "predicted_defaults", "actual_defaults",
            "actual_to_predicted", "actual_to_predicted_ead"]
    if scenarios is not None:
        cols += ["predicted_defaults_fl", "actual_to_predicted_fl"]
        print(f"Макропоправка: beta = {bt['fl_beta'].iloc[0]:.4f} (оценка {bt['fl_beta_raw'].iloc[0]:.4f} "
              f"± {bt['fl_beta_se'].iloc[0]:.4f}; размах фактора {bt['fl_z_range'].iloc[0]:.2f} п.п.{clip_note({'z_min': bt['fl_z_min'].iloc[0], 'z_max': bt['fl_z_max'].iloc[0]})}), множитель PD12 на дату {bt['fl_multiplier'].iloc[0]:.3f}")
    print(f"Backtest на {args.backtest}: PD по окну {bt['pd_window'].iloc[0]}, "
          f"LGD вне выборки {bt['lgd_out_of_sample'].iloc[0]:.1%} (на всём окне {bt['lgd_in_sample'].iloc[0]:.1%}; "
          f"факт по дефолтам горизонта {bt['lgd_actual'].iloc[0]:.1%} из {int(bt['lgd_actual_defaults'].iloc[0])}"
          + (f"; по недавним дефолтам {bt['lgd_fl'].iloc[0]:.1%}" if pd.notna(bt['lgd_fl'].iloc[0]) else "") + ")")
    print(bt[cols].to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("Сохранено в", out / "ncl_backtest.csv")


if __name__ == "__main__":
    main()
