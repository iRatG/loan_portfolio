"""AI-агент: доступ только на чтение и согласованность SQL с аналитикой (спека ai-sql-agent)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ai_agent"))

import portfolio_sql  # noqa: E402
from sql_guard import is_read_only_sql, readonly_sqlite_uri  # noqa: E402

from credit_simulation.src import analysis_risk_module2 as an  # noqa: E402
from credit_simulation.src import module2_simulator as m2  # noqa: E402
from credit_simulation.src import ncl  # noqa: E402
from tests.test_settings_metrics_pipeline import make_db  # noqa: E402


@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "  select count(*) from loan_issue;  ",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "-- комментарий\nSELECT 1",
    "SELECT 'a;b' AS s",
])
def test_read_only_sql_accepted(sql):
    assert is_read_only_sql(sql)


@pytest.mark.parametrize("sql", [
    "DELETE FROM loan_issue",
    "DROP TABLE loan_issue",
    "UPDATE loan_issue SET loan_amount = 0",
    "SELECT 1; DELETE FROM loan_issue",
    "/* SELECT */ INSERT INTO loan_issue DEFAULT VALUES",
    "PRAGMA writable_schema = 1",
    "",
])
def test_write_sql_rejected(sql):
    assert not is_read_only_sql(sql)


@pytest.fixture(scope="module")
def sim_db(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("agent")
    engine = make_db(tmp, n_months=3)
    m2.simulate(engine, ROOT, workers=1)
    ncl.main(["--conn", str(engine.url), "--outdir", str(tmp / "out")])
    return tmp / "t.db"


def test_readonly_engine_blocks_writes(sim_db):
    engine = create_engine(readonly_sqlite_uri(sim_db))
    with engine.connect() as conn:
        before = conn.execute(text("SELECT COUNT(*) FROM loan_issue")).scalar()
        with pytest.raises(OperationalError, match="readonly"):
            conn.execute(text("DELETE FROM loan_issue"))
            conn.commit()
    with create_engine(f"sqlite:///{sim_db}").connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM loan_issue")).scalar() == before


def query(db: Path, sql: str) -> pd.DataFrame:
    with create_engine(readonly_sqlite_uri(db)).connect() as conn:
        return pd.read_sql(text(sql), conn)


def test_portfolio_sql_matches_analysis(sim_db):
    conn = f"sqlite:///{sim_db}"
    m = an.trim_all(an.compute_all(an.load_facts(conn), an.load_issues(conn)), "2010-01", "2015-12")

    def by_month(df):
        df = df.copy()
        df["period_month"] = pd.to_datetime(df["period_month"]).dt.to_period("M").dt.to_timestamp()
        return df.set_index("period_month").sort_index()

    par = by_month(query(sim_db, portfolio_sql.PAR))
    ref = by_month(m["par"])
    for col in ("par30", "par60", "par90"):
        assert (par[col.upper()] - 100 * ref[col]).abs().max() < 0.006

    stage = by_month(query(sim_db, portfolio_sql.STAGE_MIX))
    ref = by_month(m["stage_mix"])
    for col in ("stage1", "stage2", "stage3"):
        assert (stage[col] - 100 * ref[col]).abs().max() < 0.006

    cd = by_month(query(sim_db, portfolio_sql.CURE_DEFAULT))
    cure = by_month(m["cure_rates"])["cure_rate"]
    assert (cd["cure_rate"].reindex(cure.index) - 100 * cure).abs().max() < 0.006
    dr = by_month(m["default_rates"])["default_rate"]
    assert (cd["default_rate"].reindex(dr.index) - 100 * dr).abs().max() < 0.006

    pay = by_month(query(sim_db, portfolio_sql.PAYMENTS))
    ref = by_month(m["payment_ratios"])["actual_vs_scheduled"]
    assert (pay["actual_vs_scheduled"].reindex(ref.index) - ref).abs().max() < 0.0001


def test_db_context_examples_run_and_use_lowercase_status(sim_db):
    src = (ROOT / "ai_agent" / "agent.py").read_text(encoding="utf-8")
    ctx = src[src.index('DB_CONTEXT = """'):]
    ctx = ctx[:ctx.index('"""', 20)]
    examples = re.findall(r"```sql\n(.*?)```", ctx, re.DOTALL)
    assert len(examples) >= 3
    assert any("ncl_annual" in sql for sql in examples)
    for sql in examples:
        assert is_read_only_sql(sql)
        assert not query(sim_db, sql).empty, sql
    assert "'Active'" not in ctx and "'Default'" not in ctx


# ----------------------------------------------------------------------------
# Настройки агента (pydantic-settings): спека ai-sql-agent, «Конфигурация»
# ----------------------------------------------------------------------------

def test_agent_config_reads_env_file(tmp_path, monkeypatch):
    import config as agent_config
    import pydantic

    db = tmp_path / "x.db"
    db.write_bytes(b"")
    env = tmp_path / ".env"
    env.write_text(f"OPENAI_API_KEY=test-key\nOPENAI_MODEL=gpt-test\nOPENAI_TEMPERATURE=0.5\n"
                   f"DB_PATH={db}\nLOG_LEVEL=DEBUG\n", encoding="utf-8")
    for var in ("OPENAI_API_KEY", "OPENAI_MODEL", "OPENAI_TEMPERATURE", "DB_PATH", "LOG_LEVEL", "LLM_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    # как load_config: значения .env попадают в окружение (через monkeypatch — чтобы вернуть его после теста)
    import dotenv
    for k, v in dotenv.dotenv_values(env).items():
        monkeypatch.setenv(k, v)

    cfg = agent_config.AgentConfig()
    assert cfg.openai_model == "gpt-test"
    assert cfg.openai_temperature == 0.5
    assert cfg.db_path == str(db.resolve())
    assert cfg.log_level == "DEBUG"
    assert cfg.get_api_key() == "test-key"

    monkeypatch.setenv("OPENAI_TEMPERATURE", "3.0")
    with pytest.raises(pydantic.ValidationError, match="openai_temperature"):
        agent_config.AgentConfig()


def test_streamlit_app_imports():
    """Зависимости Streamlit совместимы с закреплённым NumPy (pyarrow без пина ломал импорт)."""
    import pyarrow  # noqa: F401
    import streamlit  # noqa: F401
