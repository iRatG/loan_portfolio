"""Модуль 2: эмуляция операционного факта по кредитам.

Для каждого кредита из ``loan_issue`` помесячно моделируются платежи, просрочка,
DPD-бакеты, cure, шумовые сценарии, фаза после срока, дефолт, взыскание и списание.
Результат — таблица ``credit_fact_history``. Требования — спека
``loan-lifecycle-simulation`` (openspec).

Запуск из корня проекта::

    python -m credit_simulation.src.module2_simulator [--workers N] [--seed 42]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from calendar import isleap, monthrange
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, getcontext
from pathlib import Path
from random import Random
from typing import Deque, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Engine

from credit_simulation.src.database.connection import get_engine, run_ddl_sqlite, run_sql_file
from credit_simulation.src.generators.macro_calculator import (
    get_seasonal_params,
    load_monthly_macro,
    load_season_reference,
    month_key,
)
from credit_simulation.src.utils.config_loader import get_project_root, load_settings
from credit_simulation.src.utils.settings import (
    AppSettings,
    NoiseSettings,
    RecoverySettings,
    load_migration_matrix,
    load_noise,
    load_recovery,
)

getcontext().prec = 28

BUCKETS = ["0", "1-30", "31-60", "61-90", "90+"]
ORDER = {b: i for i, b in enumerate(BUCKETS)}
LOWER_DAYS = {"0": 0, "1-30": 1, "31-60": 31, "61-90": 61, "90+": 91}
UPPER_DAYS: Dict[str, Optional[int]] = {"0": 0, "1-30": 30, "31-60": 60, "61-90": 90, "90+": None}

TWO = Decimal("0.01")
ZERO = Decimal("0")
EPS = Decimal("0.005")

# Порядок колонок строки факта (совпадает с sql/create_fact_tables.sql без служебных полей)
FACT_COLUMNS = [
    "loan_id", "period_month", "MOB", "DPD_bucket", "overdue_days",
    "balance_principal", "overdue_principal", "interest_scheduled", "overdue_interest",
    "scheduled_payment", "actual_payment", "paid_principal", "paid_interest",
    "recovery_amount", "write_off_principal", "write_off_interest",
    "status", "migration_scenario", "macro_rate_cbr", "macro_employment_rate", "season_factor",
    "batch_id",
]

MAX_EXTRA_MONTHS = 240  # предохранитель от бесконечного цикла после срока
MAX_DUE_DAY = 28        # день платежа — день выдачи, но не позже 28-го: дата есть в каждом месяце
# Модель взносов: наибольший допустимый возраст неоплаченного взноса на конец месяца для целевого бакета
# ("0" — платит всё, включая взнос этого дня; "90+" — не платит ничего)
TARGET_MAX_AGE: Dict[str, Optional[int]] = {"0": -1, "1-30": 30, "31-60": 60, "61-90": 90, "90+": None}


def q(x: Decimal) -> Decimal:
    """Округлить до копеек по правилу «половина вверх»."""
    return x.quantize(TWO, ROUND_HALF_UP)


def D(x: object) -> Decimal:
    return Decimal(str(x))


# ----------------------------------------------------------------------------
# Справочные функции (используются тестами)
# ----------------------------------------------------------------------------

def month_add(y: int, m: int, add: int) -> Tuple[int, int]:
    """Сместить месяц на ``add`` и вернуть (год, месяц)."""
    total = (y * 12 + (m - 1)) + add
    return total // 12, total % 12 + 1


def end_of_month(y: int, m: int) -> date:
    return date(y, m, monthrange(y, m)[1])


def annuity_payment(principal: float, monthly_rate: float, term_months: int) -> float:
    """Аннуитетный платёж: A = P · r(1+r)^n / ((1+r)^n − 1); при r = 0 — P / n."""
    if monthly_rate == 0:
        return principal / term_months
    k = (monthly_rate * (1 + monthly_rate) ** term_months) / ((1 + monthly_rate) ** term_months - 1)
    return principal * k


def annuity_payment_decimal(principal: Decimal, monthly_rate: Decimal, term: int) -> Decimal:
    if monthly_rate == 0:
        return q(principal / Decimal(term))
    growth = (Decimal(1) + monthly_rate) ** term
    return q(principal * monthly_rate * growth / (growth - Decimal(1)))


def due_day(issue_day: int) -> int:
    """День платежа по кредиту: день выдачи, но не позже 28-го."""
    return min(int(issue_day), MAX_DUE_DAY)


def year_fraction(start_ord: int, end_ord: int) -> Decimal:
    """Доля года между датами по фактическим дням: дни каждого календарного года / 365 (366)."""
    total = ZERO
    s = start_ord
    while s < end_ord:
        y = date.fromordinal(s).year
        nxt = min(end_ord, date(y + 1, 1, 1).toordinal())
        total += Decimal(nxt - s) / Decimal(366 if isleap(y) else 365)
        s = nxt
    return total


def bucket_for_days(days: int) -> str:
    """Fact-бакет по числу дней просрочки."""
    if days <= 0:
        return "0"
    if days <= 30:
        return "1-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


def worse(a: str, b: str) -> str:
    return a if ORDER[a] >= ORDER[b] else b


def choose_bucket(rng: Random, probs: Dict[str, float]) -> str:
    """Выбрать бакет пропорционально весам (нормализация неявная)."""
    total = sum(probs.values())
    if total <= 0:
        return "0"
    r = rng.random() * total
    acc = 0.0
    for b, p in probs.items():
        acc += p
        if r <= acc:
            return b
    return list(probs.keys())[-1]


# ----------------------------------------------------------------------------
# Контекст симуляции
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class MonthDrivers:
    """Макро и сезонность месяца."""

    rate_cbr: float
    employment_rate: float
    macro_index: float
    k_delinquency: float


@dataclass
class SimContext:
    """Всё, что нужно для симуляции одного кредита, без доступа к БД."""

    bucket_priority: str
    dpd_mode: str
    escalation_after: int
    p_cure: Dict[str, float]
    cure_multiple: Decimal
    crisis_multiplier: float
    policy: Dict[str, Tuple[Decimal, Decimal, Decimal, Decimal]]
    gamma_macro: float
    migration: Dict[int, Dict[str, Dict[str, float]]]
    drivers: Dict[Tuple[int, int], MonthDrivers]
    noise: NoiseSettings
    recovery: RecoverySettings
    batch_id: str
    max_worsen_steps: int = 1
    payment_model: str = "policy"   # installments | policy (см. CollectionsSettings)

    def matrix_year(self, year: int) -> Dict[str, Dict[str, float]]:
        """Матрица года; если года нет — ближайший (при равенстве — более ранний)."""
        if year in self.migration:
            return self.migration[year]
        nearest = min(self.migration, key=lambda y: (abs(y - year), y))
        return self.migration[nearest]

    def month_drivers(self, y: int, m: int) -> MonthDrivers:
        if (y, m) in self.drivers:
            return self.drivers[(y, m)]
        # За пределами сетки — ближайший край
        keys = sorted(self.drivers)
        return self.drivers[keys[0]] if (y, m) < keys[0] else self.drivers[keys[-1]]

    def macro_stress(self, drv: MonthDrivers) -> float:
        """k_macro ≥ 1: ставка ЦБ выше 10% и макроиндекс ниже 1 (ухудшения и взыскание)."""
        return (1.0 + max(0.0, drv.rate_cbr - 10.0) / 50.0) * (
            1.0 + 10.0 * self.gamma_macro * max(0.0, 1.0 - drv.macro_index)
        )

    def worsen_multiplier(self, year: int, drv: MonthDrivers) -> float:
        k_crisis = self.crisis_multiplier if year in (2014, 2015) else 1.0
        return self.macro_stress(drv) * drv.k_delinquency * k_crisis

    def recovery_multiplier(self, drv: MonthDrivers) -> float:
        """Множитель взыскания месяца: k_macro^(−η), η = macro_elasticity (аудит У5)."""
        eta = self.recovery.macro_elasticity
        return 1.0 if eta == 0 else self.macro_stress(drv) ** (-eta)

    def migration_probs(self, year: int, from_bucket: str, drv: MonthDrivers) -> Dict[str, float]:
        """Веса intent-бакетов: ухудшения × k_worsen, не дальше max_worsen_steps ступеней."""
        row = self.matrix_year(year).get(from_bucket, {from_bucket: 1.0})
        k = self.worsen_multiplier(year, drv)
        base = ORDER[from_bucket]
        limit = BUCKETS[min(len(BUCKETS) - 1, base + self.max_worsen_steps)] if self.max_worsen_steps > 0 else None
        out: Dict[str, float] = {}
        for b, p in row.items():
            w = p * k if ORDER[b] > base else p
            if limit is not None and ORDER[b] > ORDER[limit]:
                b = limit
            out[b] = out.get(b, 0.0) + w
        return out


@dataclass(frozen=True)
class LoanInput:
    loan_id: int
    amount: Decimal
    rate_percent: Decimal
    term: int
    start_y: int
    start_m: int
    issue_day: int = 1


# ----------------------------------------------------------------------------
# Симуляция одного кредита
# ----------------------------------------------------------------------------

def _recovery_month(balance: Decimal, ovd_i: Decimal, ead: Decimal, months_since_default: int,
                    rec: RecoverySettings, rng: Random, macro_mult: float = 1.0) -> tuple:
    """Месяц взыскания после дефолта: (остаток, просроч. проценты, взыскано, тело, проценты,
    списано тело, списано проценты, статус, сценарий).

    ``macro_mult`` — множитель взыскания месяца от макро (SimContext.recovery_multiplier).
    """
    share = D(rec.monthly_recovery_curve[months_since_default - 1])
    mult = D(round(rng.uniform(*rec.noise_range) * macro_mult, 6))
    recovery_amount = min(balance + ovd_i, q(ead * share * mult))
    paid_i = min(recovery_amount, ovd_i)
    ovd_i -= paid_i
    paid_p = recovery_amount - paid_i
    balance -= paid_p
    wo_p = wo_i = ZERO
    if balance + ovd_i <= EPS:
        status, scenario = "repaid", "recovery"
        wo_p, wo_i = balance, ovd_i
        balance = ovd_i = ZERO
    elif months_since_default >= rec.write_off_after_months:
        status, scenario = "written_off", "write_off"
        wo_p, wo_i = balance, ovd_i
        balance = ovd_i = ZERO
    else:
        status, scenario = "default", "recovery"
    return balance, ovd_i, recovery_amount, paid_p, paid_i, wo_p, wo_i, status, scenario


def simulate_loan(loan: LoanInput, ctx: SimContext, rng: Random) -> List[tuple]:
    """Смоделировать всю историю кредита и вернуть строки факта (кортежи в порядке FACT_COLUMNS)."""
    if ctx.payment_model == "installments":
        return _simulate_installments(loan, ctx, rng)
    return _simulate_policy(loan, ctx, rng)


def _simulate_installments(loan: LoanInput, ctx: SimContext, rng: Random) -> List[tuple]:
    """Модель неоплаченных взносов: бакет, DPD и дефолт следуют из денег.

    Взнос (проценты периода по фактическим дням + плановое тело) наступает в день платежа
    каждого месяца начиная с MOB 1. Плановое тело = A − проценты на непросроченное тело, то есть
    график не зависит от просрочки; проценты на просроченное тело добавляются к взносу отдельно (У1).
    Матрица задаёт целевой бакет; заёмщик гасит самые старые взносы, пока возраст старейшего
    неоплаченного на конец месяца не станет не больше границы целевого бакета. Внутри погашения —
    очерёдность 353-ФЗ: просроченные проценты, просроченное тело, текущие проценты, текущее тело (У2).
    Полное досрочное погашение — только без просроченного долга (У3).
    DPD — возраст старейшего неоплаченного взноса, бакет — по DPD, дефолт — DPD > 90.
    """
    annual = loan.rate_percent / Decimal(100)
    A = annuity_payment_decimal(loan.amount, annual / Decimal(12), loan.term)
    noise = ctx.noise
    rec = ctx.recovery
    pay_day = due_day(loan.issue_day)
    prev_due = date(loan.start_y, loan.start_m, loan.issue_day).toordinal()  # проценты — с даты выдачи

    balance = loan.amount
    ovd_p = ovd_i = ead = ZERO
    dpd = 0
    status = "active"
    state = "0"                      # наблюдаемый бакет прошлого месяца — строка матрицы
    forced: Optional[str] = None     # форс-мажор: не платит, пока бакет не дойдёт до этого
    months_since_default = 0
    arrears: Deque[List] = deque()   # [дата платежа (ордината), неоплаченные проценты, неоплаченное тело]

    rows: List[tuple] = []
    mob = 0
    while True:
        if mob > loan.term + MAX_EXTRA_MONTHS:
            raise RuntimeError(f"loan {loan.loan_id}: история не завершилась за {mob} месяцев")
        y, m = month_add(loan.start_y, loan.start_m, mob)
        drv = ctx.month_drivers(y, m)
        days_in_month = monthrange(y, m)[1]
        month_end = end_of_month(y, m)
        period = month_end.isoformat()
        end_ord = month_end.toordinal()

        if status == "default":
            months_since_default += 1
            (balance, ovd_i, recovery_amount, paid_p, paid_i, wo_p, wo_i, status,
             scenario) = _recovery_month(balance, ovd_i, ead, months_since_default, rec, rng,
                                         ctx.recovery_multiplier(drv))
            dpd += days_in_month
            rows.append(_row(loan, ctx, period, mob, "90+", dpd, balance, balance, ZERO, ovd_i, ZERO,
                             recovery_amount, paid_p, paid_i, recovery_amount, wo_p, wo_i, status,
                             scenario, drv))
            if status != "default":
                break
            mob += 1
            continue

        if mob == 0:  # месяц выдачи: взносов ещё нет
            rows.append(_row(loan, ctx, period, mob, "0", 0, balance, ZERO, ZERO, ZERO, ZERO, ZERO,
                             ZERO, ZERO, ZERO, ZERO, ZERO, "active", "base", drv))
            mob += 1
            continue

        due_ord = date(y, m, pay_day).toordinal()
        in_schedule = mob <= loan.term
        yf = year_fraction(prev_due, due_ord)
        not_due = balance - ovd_p
        interest_current = q(not_due * annual * yf)   # на тело по графику
        interest = interest_current + q(ovd_p * annual * yf)   # плюс на просроченное тело (У1)
        prev_due = due_ord
        if in_schedule:
            sched_payment = A
            sched_p = not_due if mob == loan.term else max(ZERO, min(not_due, A - interest_current))
            scenario = "base"
        else:
            sched_payment = sched_p = ZERO
            scenario = "post_maturity"

        # 1. Полное досрочное погашение — только без просроченного долга (У3)
        no_debt_at_start = ovd_p == 0 and ovd_i == 0
        if no_debt_at_start and rng.random() < noise.full_early_repay_prob:
            paid_i = ovd_i + interest
            paid_p = balance
            rows.append(_row(loan, ctx, period, mob, "0", 0, ZERO, ZERO, interest, ZERO, sched_payment,
                             paid_p + paid_i, paid_p, paid_i, ZERO, ZERO, ZERO, "repaid", "early_repay", drv))
            break

        # 2. Целевой бакет: форс-мажор или матрица
        jump_p = noise.jump_to_delinquency_prob * (noise.shock_multiplier if drv.rate_cbr >= 12.0 else 1.0)
        if forced is not None:
            intent, scenario = "90+", "jump"
        elif ORDER[state] < ORDER["61-90"] and rng.random() < jump_p:
            forced, intent, scenario = "61-90", "90+", "jump"
        else:
            intent = choose_bucket(rng, ctx.migration_probs(y, state, drv))

        tech_delay = tech_visible = False
        if intent == "0" and no_debt_at_start and rng.random() < noise.tech_delay_prob:
            tech_delay, scenario = True, "tech_delay"
            lo, hi = noise.tech_delay_days
            tech_visible = end_ord - due_ord < rng.randint(lo, hi)  # оплата позже конца месяца

        # 3. Взнос наступает; оплата самых старых взносов до целевого возраста
        ovd_i += interest
        ovd_p += sched_p
        if interest + sched_p > 0:
            arrears.append([due_ord, interest, sched_p])
        max_age = TARGET_MAX_AGE[intent]
        if tech_visible or max_age is None:
            n_pay = 0
        else:
            n_pay = sum(1 for inst in arrears if end_ord - inst[0] > max_age)
        paid_i, paid_p = _pay_installments_353(arrears, n_pay, due_ord)
        ovd_i -= paid_i
        ovd_p -= paid_p
        balance -= paid_p

        # 4. Частичное досрочное погашение
        if (intent == "0" and not tech_delay and in_schedule and scenario == "base"
                and balance - ovd_p > 0 and rng.random() < noise.partial_repay_prob):
            share = D(round(rng.uniform(*noise.partial_repay_share), 6))
            extra = min(balance - ovd_p, q((balance - ovd_p) * share))
            balance -= extra
            paid_p += extra
            scenario = "partial_repay"

        actual = paid_p + paid_i
        has_debt = ovd_p > 0 or ovd_i > 0
        if not has_debt:
            arrears.clear()
        dpd = max(0, end_ord - arrears[0][0]) if has_debt and arrears else 0
        bucket = bucket_for_days(dpd)

        cleared = balance <= EPS and not has_debt
        if cleared:
            status, bucket, dpd = "repaid", "0", 0
            if balance != 0:  # копеечный хвост после округлений
                paid_p += balance
                actual += balance
                balance = ZERO
        elif bucket == "90+":
            status = "default"
            ead = balance + ovd_i
            months_since_default = 0

        rows.append(_row(loan, ctx, period, mob, bucket, dpd, balance, ovd_p, interest, ovd_i,
                         sched_payment, actual, paid_p, paid_i, ZERO, ZERO, ZERO, status, scenario, drv))
        if status == "repaid":
            break
        if forced is not None and ORDER[bucket] >= ORDER[forced]:
            forced = None
        state = "0" if tech_delay else bucket
        mob += 1

    return rows


def _simulate_policy(loan: LoanInput, ctx: SimContext, rng: Random) -> List[tuple]:
    """Модель политик оплаты (до change money-driven-delinquency): доли оплаты по intent-бакету,
    итоговый бакет — по ``bucket_priority``."""
    r = loan.rate_percent / Decimal(100) / Decimal(12)
    A = annuity_payment_decimal(loan.amount, r, loan.term)
    noise = ctx.noise
    rec = ctx.recovery

    balance = loan.amount          # весь непогашенный основной долг (включая просроченный)
    ovd_p = ZERO
    ovd_i = ZERO
    dpd = 0
    status = "active"
    migration_bucket = "0"
    missed_months = 0
    ead = ZERO
    months_since_default = 0
    arrears: Deque[List] = deque()  # [ордината первого дня месяца возникновения, сумма]

    rows: List[tuple] = []
    mob = 0
    while True:
        if mob > loan.term + MAX_EXTRA_MONTHS:
            raise RuntimeError(f"loan {loan.loan_id}: история не завершилась за {mob} месяцев")
        y, m = month_add(loan.start_y, loan.start_m, mob)
        drv = ctx.month_drivers(y, m)
        days_in_month = monthrange(y, m)[1]
        month_end = end_of_month(y, m)
        period = month_end.isoformat()
        month_end_ord = month_end.toordinal()
        month_start = month_end_ord - days_in_month + 1

        paid_p = ZERO
        paid_i = ZERO
        recovery_amount = ZERO
        wo_p = ZERO
        wo_i = ZERO
        interest = ZERO
        sched_payment = ZERO

        # ------------------------------------------------------------------
        # Фаза взыскания после дефолта
        # ------------------------------------------------------------------
        if status == "default":
            months_since_default += 1
            (balance, ovd_i, recovery_amount, paid_p, paid_i, wo_p, wo_i, status,
             scenario) = _recovery_month(balance, ovd_i, ead, months_since_default, rec, rng,
                                         ctx.recovery_multiplier(drv))
            ovd_p = balance  # после дефолта весь долг к оплате
            dpd += days_in_month
            rows.append(_row(loan, ctx, period, mob, "90+", dpd, balance, ovd_p, ZERO, ovd_i, ZERO,
                             recovery_amount, paid_p, paid_i, recovery_amount, wo_p, wo_i, status,
                             scenario, drv))
            if status != "default":
                break
            mob += 1
            continue

        # ------------------------------------------------------------------
        # Активный кредит: плановая фаза или после срока
        # ------------------------------------------------------------------
        in_schedule = mob < loan.term
        interest = q(balance * r)
        if in_schedule:
            sched_payment = A
            not_due = balance - ovd_p
            if mob == loan.term - 1:
                sched_p = not_due
            else:
                sched_p = max(ZERO, min(not_due, A - interest))
            scenario = "base"
        else:
            sched_p = ZERO
            scenario = "post_maturity"

        # 1. Полное досрочное погашение
        if rng.random() < noise.full_early_repay_prob:
            paid_i = ovd_i + interest
            paid_p = balance
            balance = ovd_p = ovd_i = ZERO
            rows.append(_row(loan, ctx, period, mob, "0", 0, balance, ovd_p, interest, ovd_i,
                             sched_payment, paid_p + paid_i, paid_p, paid_i, ZERO, ZERO, ZERO,
                             "repaid", "early_repay", drv))
            break

        # 2. Intent-бакет: скачок в тяжёлую просрочку или матрица
        jump_p = noise.jump_to_delinquency_prob * (noise.shock_multiplier if drv.rate_cbr >= 12.0 else 1.0)
        if rng.random() < jump_p and ORDER[migration_bucket] < ORDER["61-90"]:
            intent = "61-90"
            scenario = "jump"
        else:
            intent = choose_bucket(rng, ctx.migration_probs(y, migration_bucket, drv))

        no_debt_at_start = ovd_p == 0 and ovd_i == 0
        tech_delay = False
        if intent == "0" and no_debt_at_start and rng.random() < noise.tech_delay_prob:
            tech_delay = True
            scenario = "tech_delay"

        # 3. Базовый платёж по политике intent-бакета
        if tech_delay:
            f_oi = f_is = f_op = f_sp = ZERO
        else:
            f_oi, f_is, f_op, f_sp = ctx.policy[intent]
        due_total = ovd_i + interest + ovd_p + sched_p
        target = q(ovd_i * f_oi + interest * f_is + ovd_p * f_op + sched_p * f_sp)
        pay_left = min(due_total, target)

        x_oi = min(pay_left, ovd_i); pay_left -= x_oi
        x_is = min(pay_left, interest); pay_left -= x_is
        x_op = min(pay_left, ovd_p); pay_left -= x_op
        x_sp = min(pay_left, sched_p); pay_left -= x_sp
        paid_i += x_oi + x_is
        paid_p += x_op + x_sp
        ovd_i += interest - x_is - x_oi
        ovd_p += sched_p - x_sp - x_op
        balance -= paid_p
        _arrears_pay(arrears, x_oi + x_op)
        _arrears_add(arrears, month_start, (interest - x_is) + (sched_p - x_sp))

        # 4. Частичное досрочное погашение
        if (intent == "0" and not tech_delay and in_schedule and scenario == "base"
                and balance - ovd_p > 0 and rng.random() < noise.partial_repay_prob):
            share = D(round(rng.uniform(*noise.partial_repay_share), 6))
            extra = min(balance - ovd_p, q((balance - ovd_p) * share))
            balance -= extra
            paid_p += extra
            scenario = "partial_repay"

        # 5. Cure: сверхплатёж в пределах просрочки
        if (ovd_p > 0 or ovd_i > 0) and intent != "0" and not tech_delay:
            if rng.random() < ctx.p_cure.get(intent, 0.0):
                extra = min(q(A * ctx.cure_multiple), ovd_i + ovd_p)
                x = min(extra, ovd_i); ovd_i -= x; paid_i += x
                x = extra - x; ovd_p -= x; balance -= x; paid_p += x
                _arrears_pay(arrears, extra)

        actual = paid_p + paid_i

        # 6. Возраст просрочки (FIFO по месяцам возникновения) и итоговый бакет
        has_debt = ovd_p > 0 or ovd_i > 0
        if not has_debt:
            arrears.clear()
        if tech_delay:
            lo, hi = noise.tech_delay_days
            dpd = rng.randint(lo, hi)
        elif has_debt and arrears:
            dpd = month_end_ord - arrears[0][0] + 1
        else:
            dpd = 0
        fact_bucket = bucket_for_days(dpd)

        if ctx.bucket_priority == "intent":
            final = intent
        elif ctx.bucket_priority == "fact":
            final = fact_bucket
        else:
            final = worse(intent, fact_bucket)
        if tech_delay:
            final = worse(final, "1-30")

        missed_months = missed_months + 1 if ovd_p > 0 else 0
        if ctx.escalation_after > 0 and missed_months >= ctx.escalation_after:
            final = worse(final, bucket_for_days(30 * missed_months))

        if not in_schedule:
            final = worse(final, fact_bucket)  # после срока весь долг к оплате: бакет не лучше факта

        cleared = balance <= EPS and not has_debt
        if cleared:
            final = "0"
        if final == "0":
            dpd = 0
        else:
            dpd = max(dpd, LOWER_DAYS[final])
            upper = UPPER_DAYS[final]
            if ctx.dpd_mode == "cap_to_bucket" and in_schedule and upper is not None and dpd > upper:
                dpd = upper

        # 7. Статус
        if cleared:
            status = "repaid"
            if balance != 0:  # копеечный хвост после округлений
                paid_p += balance
                actual += balance
                balance = ZERO
        elif final == "90+":
            status = "default"
            ead = balance + ovd_i
            months_since_default = 0

        rows.append(_row(loan, ctx, period, mob, final, dpd, balance, ovd_p, interest, ovd_i,
                         sched_payment, actual, paid_p, paid_i, ZERO, ZERO, ZERO, status, scenario, drv))
        if status == "repaid":
            break
        migration_bucket = "0" if tech_delay else final
        mob += 1

    return rows


def _pay_installments_353(arrears: Deque[List], n: int, current_due: int) -> Tuple[Decimal, Decimal]:
    """Погасить n старейших взносов [дата, проценты, тело] в очерёдности 353-ФЗ (ст. 5 ч. 20).

    Сначала просроченные проценты, затем просроченное тело (взносы с датой раньше текущей),
    затем текущие проценты и текущее тело. Погашаемые взносы — целиком, поэтому порядок
    внутри них влияет только на разбивку платежа. Возвращает (проценты, тело).
    """
    paid = [arrears.popleft() for _ in range(min(n, len(arrears)))]
    paid_i = sum((inst[1] for inst in paid), ZERO)
    paid_p = sum((inst[2] for inst in paid), ZERO)
    return paid_i, paid_p


def _arrears_add(arrears: Deque[List], month_start_ord: int, amount: Decimal) -> None:
    if amount > 0:
        arrears.append([month_start_ord, amount])


def _arrears_pay(arrears: Deque[List], amount: Decimal) -> None:
    """Погасить просрочку, начиная с самых старых сумм."""
    while amount > 0 and arrears:
        head = arrears[0]
        if head[1] <= amount:
            amount -= head[1]
            arrears.popleft()
        else:
            head[1] -= amount
            amount = ZERO


def _row(loan: LoanInput, ctx: SimContext, period: str, mob: int, bucket: str, dpd: int,
         balance: Decimal, ovd_p: Decimal, interest: Decimal, ovd_i: Decimal, sched_payment: Decimal,
         actual: Decimal, paid_p: Decimal, paid_i: Decimal, recovery: Decimal, wo_p: Decimal,
         wo_i: Decimal, status: str, scenario: str, drv: MonthDrivers) -> tuple:
    return (
        loan.loan_id, period, mob, bucket, int(dpd),
        float(q(balance)), float(q(ovd_p)), float(q(interest)), float(q(ovd_i)),
        float(q(sched_payment)), float(q(actual)), float(q(paid_p)), float(q(paid_i)),
        float(q(recovery)), float(q(wo_p)), float(q(wo_i)),
        status, scenario, round(drv.rate_cbr, 2), round(drv.employment_rate, 2),
        round(drv.k_delinquency, 2), ctx.batch_id,
    )


# ----------------------------------------------------------------------------
# Сборка контекста и прогон портфеля
# ----------------------------------------------------------------------------

# Матрица модели взносов откалибрована по наблюдаемым roll-rate модели политик (design.md change
# money-driven-delinquency); матрица ТЗ задаёт intent модели политик
MATRIX_FILES = {"installments": "migration_matrix_installments.json", "policy": "migration_matrix.json"}


def build_context(project_root: Path, batch_id: str, settings: Optional[AppSettings] = None,
                  horizon_end_year: int = 2035) -> SimContext:
    """Загрузить конфиг и справочники и собрать контекст симуляции."""
    cfg_dir = project_root / "credit_simulation" / "config"
    settings = settings or load_settings(cfg_dir / "config.toml")
    coll = settings.collections

    seasons = load_season_reference(cfg_dir / "season_reference.json")
    start_year = settings.simulation.start_year
    monthly = load_monthly_macro(cfg_dir / "macro_reference.json", start_year, horizon_end_year)
    drivers: Dict[Tuple[int, int], MonthDrivers] = {}
    for y in range(start_year, horizon_end_year + 1):
        for m in range(1, 13):
            mp = monthly[month_key(y, m)]
            season = get_seasonal_params(seasons, date(y, m, 1))
            drivers[(y, m)] = MonthDrivers(mp.rate_cbr, mp.employment_rate, mp.macro_index, season.k_delinquency)

    policy = {b: tuple(Decimal(str(v)) for v in vec) for b, vec in coll.payment_policy_by_bucket.items()}
    for b in BUCKETS:
        policy.setdefault(b, (Decimal(0),) * 4)  # type: ignore[arg-type]

    return SimContext(
        bucket_priority=coll.bucket_priority,
        dpd_mode=coll.dpd_mode,
        escalation_after=coll.escalation_after_n_missed_principal,
        p_cure=dict(coll.p_cure_by_bucket),
        cure_multiple=D(coll.typical_cure_multiple),
        crisis_multiplier=coll.intent_worsen_multiplier_2014_2015,
        policy=policy,  # type: ignore[arg-type]
        gamma_macro=settings.sensitivity.gamma_macro,
        migration=load_migration_matrix(cfg_dir / MATRIX_FILES[coll.payment_model]),
        drivers=drivers,
        noise=load_noise(cfg_dir / "noise_reference.json"),
        recovery=load_recovery(cfg_dir / "recovery_reference.json"),
        batch_id=batch_id,
        max_worsen_steps=coll.max_worsen_steps_per_month,
        payment_model=coll.payment_model,
    )


def loan_rng(seed: int, loan_id: int) -> Random:
    """Свой генератор на кредит: результат не зависит от порядка и числа процессов."""
    return Random(seed * 1_000_003 + loan_id)


def load_loans(engine: Engine) -> List[LoanInput]:
    with engine.begin() as conn:
        rows = conn.execute(text(
            "SELECT loan_id, loan_amount, interest_rate, term_months, cohort_month, issue_date "
            "FROM loan_issue ORDER BY loan_id"
        )).all()
    loans = []
    for loan_id, amount, rate, term, cohort, issued in rows:
        cy, cm = int(str(cohort)[:4]), int(str(cohort)[5:7])
        loans.append(LoanInput(int(loan_id), q(D(amount)), D(rate), int(term), cy, cm, int(str(issued)[8:10])))
    return loans


_WORKER_CTX: Optional[SimContext] = None
_WORKER_SEED = 0


def _init_worker(ctx: SimContext, seed: int) -> None:
    global _WORKER_CTX, _WORKER_SEED
    _WORKER_CTX, _WORKER_SEED = ctx, seed


def _simulate_chunk(loans: Sequence[LoanInput]) -> List[tuple]:
    assert _WORKER_CTX is not None
    out: List[tuple] = []
    for loan in loans:
        out.extend(simulate_loan(loan, _WORKER_CTX, loan_rng(_WORKER_SEED, loan.loan_id)))
    return out


def _chunks(seq: Sequence[LoanInput], size: int) -> Iterable[Sequence[LoanInput]]:
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def insert_rows(engine: Engine, rows: List[tuple]) -> None:
    if not rows:
        return
    cols = ", ".join(FACT_COLUMNS)
    placeholders = ", ".join("?" for _ in FACT_COLUMNS)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"INSERT INTO credit_fact_history ({cols}) VALUES ({placeholders})", rows)


def simulate(engine: Engine, project_root: Path, batch_id: str = "module2", seed: int = 42,
             workers: int = 1, chunk_size: int = 2000) -> int:
    """Пересоздать ``credit_fact_history`` и заполнить её по всем кредитам. Возвращает число строк."""
    logger = logging.getLogger("module2")
    run_sql_file(engine, project_root / "sql" / "create_fact_tables.sql")
    ctx = build_context(project_root, batch_id)

    loans = load_loans(engine)
    if not loans:
        logger.warning("loan_issue пуст — запустите модуль 1 (python -m credit_simulation.src.main)")
        return 0

    t0 = time.perf_counter()
    total = 0
    chunks = list(_chunks(loans, chunk_size))
    if workers <= 1:
        _init_worker(ctx, seed)
        for ch in chunks:
            rows = _simulate_chunk(ch)
            insert_rows(engine, rows)
            total += len(rows)
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(ctx, seed)) as pool:
            for rows in pool.map(_simulate_chunk, chunks):
                insert_rows(engine, rows)
                total += len(rows)
    logger.info("Смоделировано %d кредитов, %d строк факта за %.1f с (workers=%d)",
                len(loans), total, time.perf_counter() - t0, workers)
    return total


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Модуль 2: операционный факт по кредитам")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--batch-id", default="module2")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1),
                        help="Число процессов (результат от него не зависит)")
    args = parser.parse_args(argv)

    project_root = get_project_root(Path(__file__).resolve())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    settings = load_settings(project_root / "credit_simulation" / "config" / "config.toml")
    engine = get_engine(settings.database.connection_string)
    run_ddl_sqlite(engine, project_root)
    simulate(engine, project_root, batch_id=args.batch_id, seed=args.seed, workers=args.workers)


if __name__ == "__main__":
    main()
