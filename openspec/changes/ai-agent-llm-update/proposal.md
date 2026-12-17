## Why

AI-агент написан на LangChain 0.1 с моделями по умолчанию gpt-3.5-turbo и claude-3-sonnet-20240229. Проверить его без ключа API было нельзя: ни один тест не создавал агента. Поэтому не было замечено, что агент вообще не создаётся — фигурные скобки в описании схемы ломали шаблон промпта LangChain, — а веб-чат падает, как только агент инициализирован (`st.chat_input` внутри вкладки). Лимит `OPENAI_MAX_REQUESTS_PER_MINUTE` объявлен, но не применяется. Нужен способ проверять агента без внешнего API и метрика качества ответов на случай, когда ключ появится. Закрывает #18.

## What Changes

- Провайдер `stub` — заглушка LLM без внешнего API (`ai_agent/stub_llm.py`): по правилам выбирает SQL для вопросов о базовых метриках портфеля, вызывает инструмент `sql_db_query` агента LangChain и формирует ответ; на остальные вопросы честно отказывается без чисел в тексте. Провайдер по умолчанию — `stub`.
- Лимит запросов к модели в минуту (`ai_agent/rate_limit.py`) применяется перед каждым вопросом для `openai` и `anthropic`.
- Эталонный набор вопросов `ai_agent/eval_questions.json` (20 вопросов, из них 8 отложенных перефразировок) и `ai_agent/evaluate.py`: исходы correct / refused / wrong / error, точность и доля неверных ответов, отчёт JSON.
- LangChain 0.3 (langchain 0.3.30, langchain-community 0.3.16, langchain-openai 0.3.35, langchain-anthropic 0.3.22), pydantic 2.14; модели по умолчанию — gpt-4o-mini и claude-sonnet-5-5.
- Исправлено: фигурные скобки в описании схемы; веб-чат — форма вместо `st.chat_input` внутри вкладки.

## Capabilities

### New Capabilities

### Modified Capabilities
- `ai-sql-agent`:
  - изменены требования «Конфигурация из окружения» и «Интерфейсы»;
  - добавлены требования «Заглушка LLM», «Лимит запросов к модели» и «Оценка точности».

## Impact

- Код: `ai_agent/agent.py`, `config.py`, `app_streamlit_advanced.py`; новые `stub_llm.py`, `rate_limit.py`, `evaluate.py`, `eval_questions.json`.
- Зависимости: `requirements.txt`.
- Тесты: `tests/test_ai_agent_stub.py` и общая фикстура `sim_db` в `tests/conftest.py`.
- Документация: README, `ai_agent/env.example`.
