# AGENTS.md

Инструкции для AI-агентов, работающих с репозиторием.

## Что это за проект

Синтетический кредитный портфель 2010–2015 (модуль 1 — выдачи, модуль 2 — помесячная жизнь кредитов), риск-аналитика, дашборд Dash, AI-агент для вопросов к базе. Цель — модуль 3: NCL / Cost of Risk. Начинайте с [README.md](README.md) и [GLOSSARY.md](GLOSSARY.md).

## Где правда

- Поведение: `openspec/specs/<capability>/spec.md`. Перед изменением поведения прочитайте спеку capability: `openspec list --specs`, `openspec show <id> --type spec`.
- Незавершённые изменения: `openspec/changes/`. Процесс — [CONTRIBUTING.md](CONTRIBUTING.md).
- Решения, которые не стоит «чинить»: [docs/adr/](docs/adr/).
- Математика расчётов: открытые замечания аудита — [docs/audit/register.md](docs/audit/register.md); читать перед изменением методологии модулей 1–3. Изменение, закрывающее замечание, добавляет замер в его карточку. Повторный аудит — агент `math-auditor` (`.claude/agents/`).
- Задачи: GitHub Issues, milestones M0–M3.

## Окружение

```bash
python -m venv .venv && .venv/Scripts/activate   # Windows; Linux/Mac: source .venv/bin/activate
pip install -r requirements.txt                  # Python 3.11
pytest
```

Все модули запускаются из корня через `python -m credit_simulation.src.<module>`. База — `credit_sim.db` в корне; модуль 1 перезаписывает свой пакет выдач, модуль 2 пересоздаёт факт.

## Правила

- Изменение поведения модулей 1–2, аналитики или схемы БД — только через OpenSpec change (skills `openspec-*` в `.kimi-code/skills/`).
- Денежные расчёты — `Decimal`; после изменений модуля 2 проверить инвариант сохранения денег (`python -m credit_simulation.src.validation`).
- Термины — из GLOSSARY.md; новый термин сначала добавить туда (skill `domain-modeling` в `.agents/skills/`).
- Не коммитить `credit_sim.db`, `logs/`, `ai_agent/.env`, `.venv/`. Ключи API — только в `ai_agent/.env`.
- Тексты для людей (спеки, документация, issues) — на русском.

## Skills в репозитории

- `.agents/skills/` — domain-modeling (глоссарий и ADR), grilling / grill-me / grill-with-docs (стресс-тест решений). Источник и хэши — `skills-lock.json`.
- `.kimi-code/skills/` — openspec-propose / explore / apply-change / update-change / sync-specs / archive-change.
