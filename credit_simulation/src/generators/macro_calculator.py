from __future__ import annotations

import calendar
import json
import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np


@dataclass
class MacroParams:
    rate_cbr: float
    employment_rate: float
    unemployment_rate: float
    macro_index: float


@dataclass
class SeasonalParams:
    k_issue: float
    k_amount: float
    period_name: str | None
    k_delinquency: float = 1.0


def month_key(y: int, m: int) -> str:
    return f"{y:04d}-{m:02d}-01"


# Поля с годовыми якорями (линейная интерполяция по месяцам, края держатся).
ANCHOR_FIELDS = ("employment_rate", "unemployment_rate", "macro_index")
RATE_KINDS = ("repo_1w_min", "key_rate", "scenario")


def load_macro_reference(path: Path) -> Dict:
    """Справочник как есть: блок ``rate_cbr`` (точки изменения ставки) и ``macro_data`` (годовые якоря)."""
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def rate_changes(raw: Dict) -> List[Tuple[date, float]]:
    """Точки изменения ставки ЦБ: (дата вступления в силу, % годовых), по возрастанию даты."""
    out: List[Tuple[date, float]] = []
    for rec in raw["rate_cbr"]["changes"]:
        if rec["kind"] not in RATE_KINDS:
            raise ValueError(f"Неизвестный вид ставки: {rec['kind']}")
        out.append((date.fromisoformat(rec["date"]), float(rec["value"])))
    if [d for d, _ in out] != sorted(d for d, _ in out):
        raise ValueError("Точки изменения ставки ЦБ должны идти по возрастанию даты")
    return out


def monthly_average_rate(
    changes: List[Tuple[date, float]], start_year: int, end_year: int, start_month: int = 1
) -> Dict[str, float]:
    """Ставка месяца — среднее по календарным дням значения, действовавшего в каждый день."""
    if not changes:
        raise ValueError("Нет точек изменения ставки ЦБ")
    out: Dict[str, float] = {}
    for y in range(start_year, end_year + 1):
        for m in range(start_month if y == start_year else 1, 13):
            first = date(y, m, 1)
            if first < changes[0][0]:
                raise ValueError(f"Ставка ЦБ на {first} не задана: первая точка {changes[0][0]}")
            days = calendar.monthrange(y, m)[1]
            total = 0.0
            for d in range(1, days + 1):
                day = date(y, m, d)
                total += next(v for dt, v in reversed(changes) if dt <= day)
            out[month_key(y, m)] = total / days
    return out


def interpolate_anchors(
    anchors: List[Dict], fields: Tuple[str, ...], start_year: int, end_year: int
) -> Dict[str, Dict[str, float]]:
    """Линейная интерполяция годовых якорей по месяцам; до первого и после последнего — значение края."""
    grid = [month_key(y, m) for y in range(start_year, end_year + 1) for m in range(1, 13)]
    x = np.arange(len(grid), dtype=float)
    pos = {k: i for i, k in enumerate(grid)}
    series: Dict[str, np.ndarray] = {}
    for f in fields:
        pts = sorted((month_key(int(r["year"]), int(r["month"])), float(r[f])) for r in anchors if f in r)
        inside = [(pos[k], v) for k, v in pts if k in pos]
        if not inside:
            raise ValueError(f"Якоря поля {f} не пересекаются с периодом {start_year}–{end_year}")
        series[f] = np.interp(x, [i for i, _ in inside], [v for _, v in inside])
    return {k: {f: float(series[f][i]) for f in fields} for i, k in enumerate(grid)}


def load_monthly_macro(path: Path, start_year: int, end_year: int) -> Dict[str, MacroParams]:
    """Помесячные макропараметры: ставка ЦБ по точкам изменения cbr.ru, остальное — по годовым якорям."""
    raw = load_macro_reference(path)
    rate = monthly_average_rate(rate_changes(raw), start_year, end_year)
    other = interpolate_anchors(raw.get("macro_data", []), ANCHOR_FIELDS, start_year, end_year)
    return {k: MacroParams(rate_cbr=rate[k], **other[k]) for k in other}


def load_season_reference(path: Path) -> List[Dict]:
    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    return raw.get("seasonal_coefficients", [])


def get_seasonal_params(seasons: List[Dict], dt: date) -> SeasonalParams:
    m = dt.month
    d = dt.day
    for period in seasons:
        sm = int(period["start_month"]) ; sd = int(period["start_day"]) ; em = int(period["end_month"]) ; ed = int(period["end_day"]) 
        in_range = False
        if sm < em or (sm == em and sd <= ed):
            in_range = (m > sm or (m == sm and d >= sd)) and (m < em or (m == em and d <= ed))
        else:
            # wrap around year end
            in_range = (m > sm or (m == sm and d >= sd)) or (m < em or (m == em and d <= ed))
        if in_range:
            return SeasonalParams(
                k_issue=float(period.get("k_issue", 1.0)),
                k_amount=float(period.get("k_amount", 1.0)),
                period_name=str(period.get("period_name")) if period.get("period_name") else None,
                k_delinquency=float(period.get("k_delinquency", 1.0)),
            )
    return SeasonalParams(k_issue=1.0, k_amount=1.0, period_name=None)


def calculate_k_macro(
    macro: MacroParams,
    alpha_rate: float,
    beta_employment: float,
) -> float:
    k_rate = 1.0 - alpha_rate * (macro.rate_cbr - 8.0) / 8.0
    k_emp = 1.0 + beta_employment * (macro.employment_rate - 94.0) / 94.0
    return float(k_rate * k_emp * macro.macro_index)
