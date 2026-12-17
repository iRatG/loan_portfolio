import sys
from pathlib import Path

# Ensure project root is on sys.path so that `credit_simulation` is importable
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))




import pytest  # noqa: E402


@pytest.fixture(scope="session")
def sim_db(tmp_path_factory):
    """Небольшая база симуляции с фактом и таблицами NCL (для тестов AI-агента)."""
    from credit_simulation.src import module2_simulator as m2
    from credit_simulation.src import ncl
    from tests.test_settings_metrics_pipeline import make_db

    tmp = tmp_path_factory.mktemp("agent")
    engine = make_db(tmp, n_months=3)
    m2.simulate(engine, PROJECT_ROOT, workers=1)
    ncl.main(["--conn", str(engine.url), "--outdir", str(tmp / "out")])
    return tmp / "t.db"
