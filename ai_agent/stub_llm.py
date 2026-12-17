"""Заглушка LLM для работы агента без внешнего API (LLM_PROVIDER=stub).

Не языковая модель, а детерминированный набор правил: по ключевым словам вопроса выбирает
SQL-запрос, вызывает инструмент ``sql_db_query`` агента LangChain в формате ReAct и по
результату (Observation) формирует ответ. Так проверяется вся цепочка «вопрос → SQL →
база только на чтение → ответ» без ключа API. Понимает вопросы о базовых метриках портфеля
(см. ``plan``); на остальные честно отказывается, без чисел в тексте.
"""
from __future__ import annotations

import ast
import re
from typing import Any, List, Optional, Tuple

from langchain_core.language_models.llms import LLM

QUESTION_MARKER = "Вопрос пользователя:"
STUB_NOTE = "(Ответ сформирован заглушкой LLM без внешнего API.)"
UNKNOWN_ANSWER = (
    "Заглушка LLM не знает, как ответить на этот вопрос. Она понимает вопросы о числе кредитов, объёме "
    "и среднем размере выдач, средней ставке, активных кредитах, новых дефолтах, PAR, Cost of Risk, "
    "NCL rate, покрытии резервом и LGD. Чтобы задавать любые вопросы, укажите LLM_PROVIDER=openai или "
    "anthropic и ключ API в ai_agent/.env."
)
MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма[йяе]": 5, "июн": 6, "июл": 7, "август": 8,
    "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
DEFAULT_MONTH = "2015-12"


def _year(t: str) -> Optional[str]:
    m = re.search(r"\b(20[0-3]\d)\b", t)
    return m.group(1) if m else None


def _year_month(t: str) -> Optional[str]:
    m = re.search(r"\b(20[0-3]\d)-(0[1-9]|1[0-2])\b", t)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    year = _year(t)
    if year:
        for stem, num in sorted(MONTHS.items(), key=lambda kv: -len(kv[0])):
            if re.search(r"\b" + stem, t):
                return f"{year}-{num:02d}"
    return None


def plan(question: str) -> Optional[Tuple[str, str]]:
    """(заголовок ответа, SQL) для вопроса или None, если ни одно правило не подходит.

    Правила проверяются от более узких к более общим; на вопрос, который правило не понимает
    полностью, заглушка честно отказывается, а не отвечает на другой вопрос.
    """
    t = question.lower()
    year = _year(t)
    if "cost of risk" in t or re.search(r"\bcor\b", t):
        where = f" WHERE year = {year}" if year else ""
        return ("Cost of Risk, % (год: значение)",
                f"SELECT year, ROUND(100 * cor, 2) AS cor_pct FROM ncl_annual{where} ORDER BY year")
    if re.search(r"\bncl[\s-]*rate\b", t):
        where = f" WHERE year = {year}" if year else ""
        return ("NCL rate, % (год: значение)",
                f"SELECT year, ROUND(100 * ncl_rate, 2) AS ncl_rate_pct FROM ncl_annual{where} ORDER BY year")
    if "покрыти" in t:
        where = f" WHERE year = {year}" if year else ""
        return ("Покрытие резервом на конец года, % (год: значение)",
                f"SELECT year, ROUND(100 * coverage_end, 2) AS coverage_pct FROM ncl_annual{where} ORDER BY year")
    if re.search(r"\blgd\b", t):
        return ("LGD модели NCL, %",
                "SELECT ROUND(100 * value, 1) AS lgd_pct FROM ncl_parameters WHERE parameter = 'lgd' AND key = 'all'")
    par = re.search(r"par\s*-?\s*(30|60|90)", t)
    if par:
        days = par.group(1)
        ym = _year_month(t) or DEFAULT_MONTH
        return (f"PAR{days} за {ym}, % портфеля",
                f"SELECT ROUND(100.0 * SUM(CASE WHEN overdue_days >= {days} THEN balance_principal ELSE 0 END) "
                f"/ NULLIF(SUM(balance_principal), 0), 2) AS par{days}_pct FROM credit_fact_history "
                f"WHERE substr(period_month, 1, 7) = '{ym}'")
    if "дефолт" in t:
        where = f" WHERE year = '{year}'" if year else ""
        return ("Новые дефолты (год: число кредитов)",
                "SELECT year, new_defaults FROM (SELECT substr(period_month, 1, 4) AS year, COUNT(*) AS new_defaults "
                "FROM (SELECT loan_id, MIN(period_month) AS period_month FROM credit_fact_history "
                f"WHERE status = 'default' GROUP BY loan_id) GROUP BY year){where} ORDER BY year")
    if "активн" in t:
        ym = _year_month(t) or DEFAULT_MONTH
        return (f"Активных кредитов на {ym}",
                "SELECT COUNT(*) AS active_loans FROM credit_fact_history "
                f"WHERE status = 'active' AND substr(period_month, 1, 7) = '{ym}'")
    where = f" WHERE substr(issue_date, 1, 4) = '{year}'" if year else ""
    period = f" в {year} году" if year else ""
    if "средн" in t and "ставк" in t:
        return (f"Средняя ставка по кредитам{period}, % годовых",
                f"SELECT ROUND(AVG(interest_rate), 2) AS avg_rate FROM loan_issue{where}")
    if "средн" in t and re.search(r"размер|сумм|чек", t):
        return (f"Средний размер кредита{period}, руб.",
                f"SELECT ROUND(AVG(loan_amount), 0) AS avg_amount FROM loan_issue{where}")
    if re.search(r"объ[её]м|сумм[аы] выдач", t):
        return (f"Объём выдач{period}, руб.",
                f"SELECT ROUND(SUM(loan_amount), 0) AS total_amount FROM loan_issue{where}")
    if "сколько" in t and re.search(r"кредит|выдач|выдан", t):
        title = f"Кредитов выдано{period}" if year else "Кредитов в базе"
        return title, f"SELECT COUNT(*) AS loans FROM loan_issue{where}"
    return None


def plan_sql(question: str) -> Optional[str]:
    p = plan(question)
    return p[1] if p else None


def format_observation(obs: str) -> str:
    """Результат ``sql_db_query`` (строка вида "[(2014, 5.61), ...]") в читаемый текст."""
    obs = (obs or "").strip()
    if not obs:
        return "запрос не вернул строк"
    try:
        rows = ast.literal_eval(obs)
    except (ValueError, SyntaxError):
        return obs
    if not rows:
        return "запрос не вернул строк"
    if len(rows) == 1 and len(rows[0]) == 1:
        return str(rows[0][0])
    return "; ".join(": ".join(str(v) for v in row) for row in rows)


def _split_prompt(prompt: str) -> Tuple[str, List[str]]:
    """Вопрос и наблюдения из части промпта после последнего маркера вопроса."""
    tail = prompt[prompt.rfind(QUESTION_MARKER) + len(QUESTION_MARKER):] if QUESTION_MARKER in prompt else prompt
    question = tail.strip().splitlines()[0].strip() if tail.strip() else ""
    observations = re.findall(r"Observation:\s*(.*?)\s*(?=\nThought:|\Z)", tail, re.DOTALL)
    return question, observations


class StubSQLLLM(LLM):
    """Детерминированная LLM в протоколе ReAct для агента ``create_sql_agent``."""

    @property
    def _llm_type(self) -> str:
        return "stub-sql"

    def _call(self, prompt: str, stop: Optional[List[str]] = None, run_manager: Any = None,
              **kwargs: Any) -> str:
        question, observations = _split_prompt(prompt)
        p = plan(question)
        if p is None:
            return f"Thought: Правила заглушки не подходят к вопросу.\nFinal Answer: {UNKNOWN_ANSWER}"
        title, sql = p
        if not observations:
            return f"Thought: Нужен запрос к базе.\nAction: sql_db_query\nAction Input: {sql}"
        return (f"Thought: Я знаю ответ.\n"
                f"Final Answer: {title}: {format_observation(observations[-1])}. {STUB_NOTE}")
