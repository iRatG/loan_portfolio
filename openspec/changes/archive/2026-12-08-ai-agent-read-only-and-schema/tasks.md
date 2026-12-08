## 1. Только чтение

- [x] 1.1 `ai_agent/sql_guard.py`: `readonly_sqlite_uri(path)` и `is_read_only_sql(sql)`; проверка: unit-тесты на SELECT, WITH, DELETE, две инструкции, комментарии
- [x] 1.2 Агент создаёт engine по URI только для чтения; `run_raw_sql` отклоняет не-SELECT и пишет отказ в историю; проверка: unit-тест — запись через такой engine падает, данные не меняются

## 2. Схема

- [x] 2.1 Переписать `DB_CONTEXT` по спекам `data-storage` и `risk-analytics`; проверка: примеры запросов из контекста выполняются на сгенерированной базе и возвращают строки
- [x] 2.2 SQL метрик Streamlit в `portfolio_sql.py` по определениям `risk-analytics`; проверка: тест сверяет PAR, стадии, cure, default rate и платёжную дисциплину с модулем аналитики
