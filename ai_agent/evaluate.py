"""Оценка точности AI-агента на эталонном наборе вопросов (eval_questions.json).

Для каждого вопроса выполняется эталонный SQL на базе (только чтение); ответ агента
засчитывается, если в его тексте есть каждое число из результата: допуск max(0.05, 1%) для
чисел меньше 100 и 0.1% для остальных; проценты можно дать долями и наоборот. Итог — точность и отчёт по вопросам.

    cd ai_agent
    python evaluate.py                    # провайдер из .env
    python evaluate.py --provider stub    # заглушка без API
"""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from sqlalchemy import create_engine, text

from sql_guard import readonly_sqlite_uri

EVAL_PATH = Path(__file__).parent / "eval_questions.json"
REL_TOL = 0.01
ABS_TOL = 0.05
BIG_REL_TOL = 0.001

_NUMBER = re.compile(
    r"(?<![\d.,])-?(?:\d{1,3}(?:[   ]\d{3})+|\d{1,3}(?:,\d{3})+(?![\d])|\d+)(?:[.,]\d+)?"
)


def load_eval_set(path: Union[str, Path] = EVAL_PATH) -> List[Dict[str, Any]]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["items"]


def parse_numbers(answer: str) -> List[float]:
    """Числа из текста: «69 587», «69,587», «6,2», «6.24», «-1.5»."""
    out = []
    for m in _NUMBER.finditer(answer or ""):
        s = m.group(0).replace(" ", " ").replace(" ", " ")
        if re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", s):       # 69,587 — разделитель тысяч
            s = s.replace(",", "")
        s = s.replace(" ", "").replace(",", ".")
        try:
            out.append(float(s))
        except ValueError:
            continue
    return out


def _close(value: float, ref: float) -> bool:
    """Допуск: для |ref| < 100 — max(0.05, 1%) (проценты и доли), для больших чисел — 0.1% (суммы, количества)."""
    tol = max(ABS_TOL, REL_TOL * abs(ref)) if abs(ref) < 100 else BIG_REL_TOL * abs(ref)
    return abs(value - ref) <= tol


def answer_matches(answer: str, expected: Sequence[float]) -> bool:
    """Есть ли в ответе каждое ожидаемое число: как есть, либо в долях вместо процентов (и наоборот)."""
    nums = parse_numbers(answer)
    if not expected:
        return False
    for ref in expected:
        found = any(_close(n, ref) or _close(100.0 * n, ref) or _close(n / 100.0, ref) for n in nums)
        if not found:
            return False
    return True


def classify(success: bool, answer: str, expected: Sequence[float]) -> str:
    """Исход ответа: correct, refused (нет чисел — честный отказ), wrong (числа не те) или error."""
    if not success:
        return "error"
    if answer_matches(answer, expected):
        return "correct"
    return "refused" if not parse_numbers(answer) else "wrong"


def reference_values(db_path: Union[str, Path], sql: str) -> List[float]:
    """Числовые ячейки результата эталонного запроса."""
    with create_engine(readonly_sqlite_uri(db_path)).connect() as conn:
        rows = conn.execute(text(sql)).all()
    return [float(v) for row in rows for v in row if isinstance(v, (int, float)) and v is not None]


def evaluate(agent: Any, items: Iterable[Dict[str, Any]], db_path: Union[str, Path]) -> Dict[str, Any]:
    """Прогнать агента по вопросам и посчитать точность."""
    results = []
    for it in items:
        expected = reference_values(db_path, it["reference_sql"])
        t0 = time.perf_counter()
        res = agent.query(it["question"])
        answer = res.get("answer") or ""
        outcome = classify(bool(res.get("success")), answer, expected)
        results.append({"id": it["id"], "question": it["question"], "holdout": bool(it.get("holdout")),
                        "expected": expected, "answer": answer, "error": res.get("error"),
                        "outcome": outcome, "correct": outcome == "correct",
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1)})
    count = {k: sum(r["outcome"] == k for r in results) for k in ("correct", "refused", "wrong", "error")}
    n = len(results)
    return {"total": n, **count, "accuracy": count["correct"] / n if n else 0.0,
            "wrong_rate": count["wrong"] / n if n else 0.0, "results": results}


def save_report(report: Dict[str, Any], path: Union[str, Path]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> None:
    from agent import CreditSimulationAgent
    from config import load_config

    parser = argparse.ArgumentParser(description="Точность AI-агента на эталонном наборе вопросов")
    parser.add_argument("--provider", choices=["openai", "anthropic", "stub"],
                        help="переопределить LLM_PROVIDER из .env")
    parser.add_argument("--only-stub", action="store_true", help="только вопросы, которые понимает заглушка")
    parser.add_argument("--out", default="logs/eval_report.json")
    args = parser.parse_args(argv)

    if args.provider:
        import os
        os.environ["LLM_PROVIDER"] = args.provider
    config = load_config()
    agent = CreditSimulationAgent(config)
    items = [it for it in load_eval_set() if it.get("stub") or not args.only_stub]
    report = evaluate(agent, items, config.db_path)
    save_report(report, args.out)
    for r in report["results"]:
        print(f"[{r['outcome']:<7}] {r['id']}: ожидалось {r['expected']}; "
              f"ответ: {(r['answer'] or r['error'] or '')[:120]}")
    print(f"Точность: {report['correct']} из {report['total']} ({report['accuracy']:.0%}); "
          f"отказов {report['refused']}, неверных {report['wrong']}, ошибок {report['error']}. "
          f"Модель: {config.get_model_name()}. Отчёт: {args.out}")


if __name__ == "__main__":
    main()
