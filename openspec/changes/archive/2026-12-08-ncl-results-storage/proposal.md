## Why

Модуль NCL пишет результаты только в CSV. Дашборд при каждом старте пересчитывает NCL заново (≈ 20 с), а AI-агент не видит резерв и Cost of Risk и не может ответить на вопрос «Какой CoR в 2015 году?». Закрывает #26.

## What Changes

- Модуль NCL, кроме CSV, записывает результаты в таблицы `ncl_monthly`, `ncl_annual` и `ncl_parameters` (DDL — `sql/create_ncl_tables.sql`). Каждый запуск перезаписывает таблицы.
- Вкладка NCL на дашборде читает таблицы. Если таблиц нет или они пусты, вкладка считает NCL на лету, как раньше.
- Описание схемы для AI-агента дополнено таблицами NCL и примером запроса CoR.

## Capabilities

### New Capabilities

### Modified Capabilities
- `ncl-cost-of-risk`: запуск пишет результаты и в базу.
- `data-storage`: таблицы NCL.
- `risk-dashboard`: вкладка NCL читает таблицы.
- `ai-sql-agent`: описание схемы включает таблицы NCL.

## Impact

- Код: `credit_simulation/src/ncl.py`, `credit_simulation/src/dashboard_app.py`, `ai_agent/agent.py`; новый `sql/create_ncl_tables.sql`.
- Тесты: `tests/test_ncl.py`, `tests/test_ai_agent_guard.py`.
