"""AI-агент без внешнего API: заглушка LLM, лимит запросов, сквозной прогон (спека ai-sql-agent)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ai_agent"))

import stub_llm  # noqa: E402
from rate_limit import RateLimiter  # noqa: E402
from sql_guard import is_read_only_sql, readonly_sqlite_uri  # noqa: E402


def scalar(db: Path, sql: str):
    with create_engine(readonly_sqlite_uri(db)).connect() as conn:
        return conn.execute(text(sql)).scalar()


# ----------------------------------------------------------------------------
# Выбор SQL заглушкой
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("question, must_contain", [
    ("Сколько кредитов в базе?", ["COUNT(*)", "loan_issue"]),
    ("Сколько кредитов выдано в 2013 году?", ["loan_issue", "2013"]),
    ("Какой Cost of Risk в 2015 году?", ["ncl_annual", "2015"]),
    ("Какой CoR по годам?", ["ncl_annual"]),
    ("Какой PAR90 на декабрь 2015?", ["overdue_days >= 90", "2015-12"]),
    ("PAR30 в 2014-06", ["overdue_days >= 30", "2014-06"]),
    ("Сколько новых дефолтов по годам?", ["status = 'default'"]),
    ("Какой средний размер кредита в рублях?", ["AVG(loan_amount)"]),
    ("Какой общий объём выдач в рублях?", ["SUM(loan_amount)"]),
    ("Какая средняя ставка по кредитам?", ["AVG(interest_rate)"]),
    ("Сколько активных кредитов на декабрь 2015 года?", ["status = 'active'", "2015-12"]),
    ("Какой LGD в модели NCL?", ["ncl_parameters", "'lgd'"]),
    ("Какое покрытие резервом на конец 2015 года?", ["coverage_end", "2015"]),
    ("Какой NCL rate в 2015 году?", ["ncl_rate", "2015"]),
])
def test_stub_plans_read_only_sql(question, must_contain):
    sql = stub_llm.plan_sql(question)
    assert sql is not None
    assert is_read_only_sql(sql)
    for part in must_contain:
        assert part in sql, (part, sql)




@pytest.mark.parametrize("question, must_not_contain", [
    ("Какой средний размер кредита в рублях?", "COUNT(*)"),
    ("Сколько активных кредитов на декабрь 2015 года?", "loan_issue"),
    ("Какая средняя ставка по кредитам?", "COUNT(*)"),
])
def test_stub_does_not_answer_other_question(question, must_not_contain):
    assert must_not_contain not in stub_llm.plan_sql(question)


def test_stub_refusal_has_no_numbers():
    """Отказ заглушки не должен содержать чисел — иначе метрика засчитает случайное совпадение."""
    assert not re.search(r"\d", stub_llm.UNKNOWN_ANSWER)
def test_stub_unknown_question_has_no_sql():
    assert stub_llm.plan_sql("Расскажи анекдот") is None


def test_stub_sql_matches_database(sim_db):
    with create_engine(readonly_sqlite_uri(sim_db)).connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM loan_issue")).scalar()
        assert conn.execute(text(stub_llm.plan_sql("Сколько кредитов в базе?"))).scalar() == n
        cor = pd.read_sql(text(stub_llm.plan_sql("Какой CoR по годам?")), conn)
        ref = pd.read_sql(text("SELECT year, cor FROM ncl_annual ORDER BY year"), conn)
    assert cor.iloc[:, 0].tolist() == ref["year"].tolist()
    assert cor.iloc[:, 1].tolist() == pytest.approx((100 * ref["cor"]).round(2).tolist())


def test_stub_react_protocol():
    """Первый шаг — вызов инструмента sql_db_query, после наблюдения — итоговый ответ."""
    llm = stub_llm.StubSQLLLM()
    first = llm.invoke("...\nВопрос пользователя: Сколько кредитов в базе?\nХод рассуждений: ")
    assert "Action: sql_db_query" in first and "Action Input: SELECT COUNT(*)" in first
    second = llm.invoke("...\nВопрос пользователя: Сколько кредитов в базе?\nХод рассуждений: "
                        + first + "\nObservation: [(120,)]\nThought:")
    assert "Final Answer:" in second and "120" in second


def test_stub_format_observation():
    assert stub_llm.format_observation("[(120,)]") == "120"
    table = stub_llm.format_observation("[(2014, 5.61), (2015, 6.24)]")
    assert "2014: 5.61" in table and "2015: 6.24" in table
    assert stub_llm.format_observation("") == "запрос не вернул строк"


# ----------------------------------------------------------------------------
# Лимит запросов в минуту
# ----------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def test_rate_limiter_waits_after_limit():
    clock = FakeClock()
    rl = RateLimiter(max_per_minute=2, clock=clock.now, sleep=clock.sleep)
    rl.acquire()
    clock.t += 10
    rl.acquire()
    assert clock.sleeps == []
    rl.acquire()                       # третий запрос в той же минуте ждёт, пока выйдет первый
    assert clock.sleeps == [pytest.approx(50.0)]
    clock.t += 61
    rl.acquire()
    assert len(clock.sleeps) == 1


def test_rate_limiter_disabled_with_zero():
    clock = FakeClock()
    rl = RateLimiter(max_per_minute=0, clock=clock.now, sleep=clock.sleep)
    for _ in range(100):
        rl.acquire()
    assert clock.sleeps == []


# ----------------------------------------------------------------------------
# Сквозной прогон агента с заглушкой
# ----------------------------------------------------------------------------

@pytest.fixture
def stub_agent(sim_db, tmp_path, monkeypatch):
    import config as agent_config
    from agent import CreditSimulationAgent

    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    cfg = agent_config.AgentConfig(llm_provider="stub", db_path=str(sim_db),
                                   log_file=str(tmp_path / "agent.log"),
                                   history_file=str(tmp_path / "history.jsonl"))
    return CreditSimulationAgent(cfg)


def test_stub_provider_needs_no_key(stub_agent):
    assert stub_agent.config.get_model_name() == "stub"


def test_agent_answers_with_stub_end_to_end(stub_agent, sim_db, tmp_path):
    n = scalar(sim_db, "SELECT COUNT(*) FROM loan_issue")
    res = stub_agent.query("Сколько кредитов в базе?")
    assert res["success"] is True, res["error"]
    assert str(n) in res["answer"]
    lines = (tmp_path / "history.jsonl").read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[-1])
    assert rec["success"] is True and rec["latency_ms"] >= 0


def test_agent_stub_cost_of_risk(stub_agent, sim_db):
    cor = scalar(sim_db, "SELECT ROUND(100 * cor, 2) FROM ncl_annual WHERE year = 2013")
    res = stub_agent.query("Какой Cost of Risk в 2013 году?")
    assert res["success"] is True, res["error"]
    assert f"{cor}" in res["answer"]


def test_agent_stub_unknown_question(stub_agent):
    res = stub_agent.query("Расскажи анекдот")
    assert res["success"] is True
    assert "заглушка" in res["answer"].lower()


def test_agent_model_error_returns_failure(stub_agent, monkeypatch, tmp_path):
    class Broken:
        def invoke(self, *a, **k):
            raise RuntimeError("провайдер недоступен")
    monkeypatch.setattr(stub_agent, "agent", Broken())
    res = stub_agent.query("Сколько кредитов в базе?")
    assert res["success"] is False and "недоступен" in res["error"]
    rec = json.loads((tmp_path / "history.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert rec["success"] is False


def test_agent_applies_rate_limit(stub_agent):
    calls = []
    stub_agent.rate_limiter.acquire = lambda: calls.append(1)
    stub_agent.query("Сколько кредитов в базе?")
    assert calls == [1]


# ----------------------------------------------------------------------------
# Эталонный набор вопросов и оценка точности агента
# ----------------------------------------------------------------------------

import evaluate  # noqa: E402


@pytest.mark.parametrize("answer, ref, ok", [
    ("В базе 69 587 кредитов.", 69587, True),
    ("Всего 69,587 кредитов", 69587, True),
    ("CoR 2015: 6.24%", 6.24, True),
    ("Cost of Risk составил 6,2%", 6.24, True),          # округление до 0.1 п.п.
    ("Cost of Risk 0.0624", 6.24, True),                 # доля вместо процента
    ("2014: 5.61; 2015: 6.24", 6.24, True),
    ("Кредитов 69 000", 69587, False),
    ("нет данных", 1.0, False),
])
def test_answer_contains_value(answer, ref, ok):
    assert evaluate.answer_matches(answer, [ref]) is ok


def test_eval_set_reference_sql_is_valid(sim_db):
    items = evaluate.load_eval_set()
    assert len(items) >= 10
    assert len({it["id"] for it in items}) == len(items)
    for it in items:
        assert is_read_only_sql(it["reference_sql"]), it["id"]
        values = evaluate.reference_values(sim_db, it["reference_sql"])
        assert values, it["id"]


def test_evaluate_stub_agent(stub_agent, sim_db, tmp_path):
    items = [it for it in evaluate.load_eval_set() if it.get("stub")]
    assert len(items) >= 5
    report = evaluate.evaluate(stub_agent, items, sim_db)
    assert report["accuracy"] == 1.0, report["results"]
    full = evaluate.evaluate(stub_agent, evaluate.load_eval_set(), sim_db)
    assert full["total"] == len(evaluate.load_eval_set())
    assert full["correct"] >= len(items)
    out = tmp_path / "eval.json"
    evaluate.save_report(full, out)
    assert json.loads(out.read_text(encoding="utf-8"))["accuracy"] == full["accuracy"]


@pytest.mark.parametrize("answer, expected, outcome", [
    ("Кредитов 120", [120.0], "correct"),
    ("Заглушка LLM не знает, как ответить на этот вопрос.", [120.0], "refused"),
    ("Кредитов 7", [120.0], "wrong"),
])
def test_classify_outcome(answer, expected, outcome):
    assert evaluate.classify(True, answer, expected) == outcome


def test_stub_never_answers_wrong(stub_agent, sim_db):
    """Главная метрика заглушки: на любом вопросе набора, включая отложенные перефразировки, она
    либо отвечает верно, либо честно отказывается."""
    items = evaluate.load_eval_set()
    assert any(it.get("holdout") for it in items)
    report = evaluate.evaluate(stub_agent, items, sim_db)
    assert report["wrong"] == 0, [r for r in report["results"] if r["outcome"] == "wrong"]
    assert report["correct"] + report["refused"] == report["total"]


# ----------------------------------------------------------------------------
# Веб-интерфейс Streamlit с заглушкой
# ----------------------------------------------------------------------------

def test_streamlit_chat_answers_with_stub(sim_db, tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("LLM_PROVIDER", "stub")
    monkeypatch.setenv("DB_PATH", str(sim_db))
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "agent.log"))
    monkeypatch.setenv("HISTORY_FILE", str(tmp_path / "history.jsonl"))
    monkeypatch.chdir(ROOT / "ai_agent")
    n = scalar(sim_db, "SELECT COUNT(*) FROM loan_issue")

    at = AppTest.from_file(str(ROOT / "ai_agent" / "app_streamlit_advanced.py"), default_timeout=120).run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    at.text_input(key="chat_question").set_value("Сколько кредитов в базе?")
    at.button(key="FormSubmitter:chat_form-Спросить").click().run()
    assert not at.exception, [e.value for e in at.exception]
    answers = [m.markdown[0].value for m in at.chat_message if m.name == "assistant" and m.markdown]
    assert answers and str(n) in answers[-1]
