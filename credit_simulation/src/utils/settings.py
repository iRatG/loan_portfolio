"""Pydantic-модели конфигурации и справочников (Pydantic v2).

Требования к валидации — спека ``data-storage`` (openspec).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

BUCKETS = ("0", "1-30", "31-60", "61-90", "90+")


def _check_bucket_keys(v: Dict[str, object], what: str) -> None:
    unknown = set(v) - set(BUCKETS)
    if unknown:
        raise ValueError(f"{what}: неизвестные бакеты {sorted(unknown)}; допустимы {list(BUCKETS)}")


class CollectionsSettings(BaseModel):
    # installments — бакет и дефолт по деньгам, матрица задаёт целевой бакет (change money-driven-delinquency);
    # policy — прежняя модель: доли оплаты по intent-бакету, итоговый бакет по bucket_priority
    payment_model: Literal["installments", "policy"] = "installments"
    bucket_priority: Literal["fact", "max", "intent"] = "fact"
    dpd_mode: Literal["age_oldest", "cap_to_bucket"] = "age_oldest"
    escalation_after_n_missed_principal: int = Field(3, ge=0)
    p_cure_by_bucket: Dict[str, float]
    typical_cure_multiple: float = Field(..., ge=0)
    intent_worsen_multiplier_2014_2015: float = Field(1.0, gt=0)
    max_worsen_steps_per_month: int = Field(1, ge=0)
    payment_policy_by_bucket: Dict[str, List[float]]

    @field_validator("p_cure_by_bucket")
    @classmethod
    def cure_probs(cls, v: Dict[str, float]) -> Dict[str, float]:
        # cure применяется только к intent-бакетам "1-30"…"61-90" (спека loan-lifecycle-simulation,
        # аудит У4): в "0" cure бессмыслен, в "90+" не предотвращает дефолт
        want = {"1-30", "31-60", "61-90"}
        if set(v) != want:
            raise ValueError(f"p_cure_by_bucket: нужны ровно ключи {sorted(want)}, получено {sorted(v)}")
        for b, p in v.items():
            if not 0.0 <= p <= 1.0:
                raise ValueError(f"p_cure_by_bucket[{b}] = {p} вне [0, 1]")
        return v

    @field_validator("payment_policy_by_bucket")
    @classmethod
    def policies(cls, v: Dict[str, List[float]]) -> Dict[str, List[float]]:
        _check_bucket_keys(v, "payment_policy_by_bucket")
        for b, fr in v.items():
            if len(fr) != 4:
                raise ValueError(f"payment_policy_by_bucket[{b}]: нужно 4 доли, получено {len(fr)}")
            if any(not 0.0 <= x <= 1.0 for x in fr):
                raise ValueError(f"payment_policy_by_bucket[{b}]: доли должны быть в [0, 1]")
        return v

    @model_validator(mode="after")
    def installments_use_fact_bucket(self) -> "CollectionsSettings":
        if self.payment_model == "installments" and self.bucket_priority != "fact":
            raise ValueError("payment_model = installments: бакет считается только по деньгам, нужен bucket_priority = fact")
        return self


class SimulationSettings(BaseModel):
    start_year: int
    end_year: int
    base_monthly_issuance: int = Field(..., ge=0)
    random_seed: int

    @model_validator(mode="after")
    def years(self) -> "SimulationSettings":
        if self.start_year > self.end_year:
            raise ValueError("start_year must be <= end_year")
        return self


class LoanParameters(BaseModel):
    min_amount: float
    max_amount: float
    avg_amount: float
    min_term_months: int
    max_term_months: int
    avg_term_months: int
    rate_margin: float = Field(0.05, ge=0.0, le=0.5)


class Sensitivity(BaseModel):
    alpha_rate: float
    beta_employment: float
    gamma_macro: float = Field(..., ge=0)


class DatabaseSettings(BaseModel):
    connection_string: str
    table_name: str


class AppSettings(BaseModel):
    simulation: SimulationSettings
    loan_parameters: LoanParameters
    sensitivity: Sensitivity
    database: DatabaseSettings
    collections: CollectionsSettings


# ----------------------------------------------------------------------------
# Справочники модуля 2
# ----------------------------------------------------------------------------

def _prob(v: float, name: str) -> float:
    if not 0.0 <= v <= 1.0:
        raise ValueError(f"{name} = {v} вне [0, 1]")
    return v


class NoiseSettings(BaseModel):
    """noise_reference.json → ключ ``noise``."""

    tech_delay_prob: float
    tech_delay_days: Tuple[int, int]
    jump_to_delinquency_prob: float
    full_early_repay_prob: float
    partial_repay_prob: float
    partial_repay_share: Tuple[float, float] = (0.05, 0.30)
    shock_multiplier: float = Field(1.0, ge=1.0)

    @field_validator("tech_delay_prob", "jump_to_delinquency_prob", "full_early_repay_prob", "partial_repay_prob")
    @classmethod
    def probs(cls, v: float, info: ValidationInfo) -> float:
        return _prob(v, str(info.field_name))

    @field_validator("tech_delay_days")
    @classmethod
    def delay_days(cls, v: Tuple[int, int]) -> Tuple[int, int]:
        lo, hi = v
        if not 1 <= lo <= hi <= 30:
            raise ValueError("tech_delay_days: нужно 1 <= min <= max <= 30")
        return v

    @field_validator("partial_repay_share")
    @classmethod
    def share(cls, v: Tuple[float, float]) -> Tuple[float, float]:
        lo, hi = v
        if not 0.0 < lo <= hi <= 1.0:
            raise ValueError("partial_repay_share: нужно 0 < min <= max <= 1")
        return v


class RecoverySettings(BaseModel):
    """recovery_reference.json."""

    write_off_after_months: int = Field(..., ge=1)
    monthly_recovery_curve: List[float]
    noise_range: Tuple[float, float] = (1.0, 1.0)
    # Эластичность взыскания по макрострессу: доля взыскания месяца × k_macro^(−η); 0 — без макро (аудит У5)
    macro_elasticity: float = Field(0.0, ge=0.0, le=10.0)

    @field_validator("monthly_recovery_curve")
    @classmethod
    def curve_items(cls, v: List[float]) -> List[float]:
        for i, x in enumerate(v):
            _prob(x, f"monthly_recovery_curve[{i}]")
        return v

    @field_validator("noise_range")
    @classmethod
    def noise(cls, v: Tuple[float, float]) -> Tuple[float, float]:
        lo, hi = v
        if not 0.0 <= lo <= hi:
            raise ValueError("noise_range: нужно 0 <= min <= max")
        return v

    @model_validator(mode="after")
    def curve_len(self) -> "RecoverySettings":
        n, curve = self.write_off_after_months, self.monthly_recovery_curve
        if len(curve) != n:
            raise ValueError(f"monthly_recovery_curve: длина {len(curve)} != write_off_after_months {n}")
        return self


def load_noise(path: Path) -> NoiseSettings:
    return NoiseSettings(**json.loads(path.read_text(encoding="utf-8"))["noise"])


def load_recovery(path: Path) -> RecoverySettings:
    return RecoverySettings(**json.loads(path.read_text(encoding="utf-8")))


class MacroScenario(BaseModel):
    """Макросценарий прогнозного ECL: сдвиг ставки ЦБ к текущему уровню на горизонте прогноза."""

    name: str
    weight: float = Field(..., ge=0.0, le=1.0)
    rate_cbr_shift: float = 0.0


class ScenarioSettings(BaseModel):
    """ncl_scenarios.json (спека ncl-cost-of-risk, требование «Прогнозный ECL»)."""

    driver: Literal["rate_cbr"] = "rate_cbr"
    horizon_months: int = Field(12, ge=1, le=60)
    multiplier_bounds: Tuple[float, float] = (0.25, 4.0)
    # Сжатие β к априорному значению (#36): β = β₀ + (β̂ − β₀)·τ² / (τ² + se²); None — без сжатия
    beta_prior_mean: float = 0.0
    beta_prior_sd: Optional[float] = Field(0.1, gt=0.0)
    # Без экстраполяции (аудит С5): z_T + Δ_s ограничивается диапазоном среднего фактора вперёд на окне оценки β
    clip_to_estimation_range: bool = True
    # LGD по дефолтам последних N месяцев на месяц строки, по данным на этот месяц (аудит У8); None — LGD окна
    lgd_recent_months: Optional[int] = Field(24, ge=6, le=120)
    scenarios: List[MacroScenario]

    @field_validator("scenarios")
    @classmethod
    def weights_sum_to_one(cls, v: List[MacroScenario]) -> List[MacroScenario]:
        if not v:
            raise ValueError("нужен хотя бы один сценарий")
        if len({s.name for s in v}) != len(v):
            raise ValueError("имена сценариев должны быть уникальны")
        total = sum(s.weight for s in v)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"сумма весов сценариев = {total}, должна быть 1")
        return v

    @field_validator("multiplier_bounds")
    @classmethod
    def bounds(cls, v: Tuple[float, float]) -> Tuple[float, float]:
        if not 0 < v[0] <= 1.0 <= v[1]:
            raise ValueError("multiplier_bounds: нужно 0 < нижняя ≤ 1 ≤ верхняя")
        return v


def load_ncl_scenarios(path: Path) -> ScenarioSettings:
    return ScenarioSettings(**json.loads(path.read_text(encoding="utf-8")))


def load_migration_matrix(path: Path) -> Dict[int, Dict[str, Dict[str, float]]]:
    """Прочитать матрицы миграций по годам и проверить, что строки — распределения."""
    raw = json.loads(path.read_text(encoding="utf-8"))["yearly"]
    out: Dict[int, Dict[str, Dict[str, float]]] = {}
    for year, rows in raw.items():
        _check_bucket_keys(rows, f"migration_matrix[{year}]")
        for frm, row in rows.items():
            _check_bucket_keys(row, f"migration_matrix[{year}][{frm}]")
            total = sum(row.values())
            if any(p < 0 for p in row.values()) or abs(total - 1.0) > 1e-6:
                raise ValueError(f"migration_matrix[{year}][{frm}]: вероятности должны быть >= 0 и в сумме 1 (сейчас {total})")
        out[int(year)] = rows
    if not out:
        raise ValueError("migration_matrix: нет ни одного года")
    return out
