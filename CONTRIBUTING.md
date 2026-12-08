# Как вносить изменения

Проект ведётся по спекам ([OpenSpec](https://github.com/Fission-AI/OpenSpec)). Источник правды о поведении системы — `openspec/specs/`, язык предметной области — [GLOSSARY.md](GLOSSARY.md), ключевые решения — [docs/adr/](docs/adr/). ТЗ в [docs/requirements/](docs/requirements/) — исторический источник.

## Путь изменения

1. **Issue.** Любая работа начинается с issue на GitHub. Метки: `bug` / `enhancement` / `documentation` + область (`simulator`, `analytics`, `ncl`, `infra`, `spec`). Если нужно решение владельца продукта — `needs-decision`.
2. **Change.** Если меняется поведение, нужен OpenSpec change:
   ```bash
   openspec new change <kebab-case-name>
   # proposal.md → specs/<capability>/spec.md (дельта) → design.md → tasks.md
   openspec validate <name> --strict
   ```
   В `proposal.md` указывается номер issue. Чистый рефакторинг, документация и инструменты обходятся без change (или с `skip_specs: true`).
3. **Ветка и PR.** Ветка от `main`: `fix/…`, `feat/…`, `docs/…`, `chore/…`. В описании PR — `Closes #N` и ссылка на change.
4. **Реализация** по `tasks.md`; отмечать выполненные пункты `- [x]`.
5. **Архив.** В том же PR: `openspec archive <name> -y`. Дельта переносится в `openspec/specs/`, change уходит в `openspec/changes/archive/`.

## Definition of Done для модулей 1–3 и аналитики

```bash
pytest                                           # unit-тесты, < 60 с
python -m credit_simulation.src.main             # модуль 1
python -m credit_simulation.src.module2_simulator  # модуль 2
python -m credit_simulation.src.validation       # проверки реалистичности, код 0
python -m credit_simulation.src.ncl              # модуль 3, если изменение влияет на NCL
```

`pytest` и `openspec validate --all --strict` запускаются в GitHub Actions на каждый PR (`.github/workflows/ci.yml`); PR с красными проверками не сливается. Полная генерация в CI не запускается: она проверяется локально.

В описании PR — сравнение ключевых метрик до и после: количество выдач по годам, PAR30/PAR90 на конец 2014 и 2015, средний default rate по годам, cure rate. Если метрики сдвинулись, объяснить почему.

## Соглашения

- Коммиты: `type(scope): описание` (`fix`, `feat`, `docs`, `chore`, `test`, `refactor`); описание по-русски или по-английски, кратко.
- Денежные расчёты модуля 2 — только `Decimal` ([ADR 0002](docs/adr/0002-decimal-money.md)).
- Новые параметры `config.toml` сопровождаются описанием в `[descriptions.*]` и валидацией в `credit_simulation/src/utils/settings.py`.
- Не коммитить: `credit_sim.db`, `logs/`, `ai_agent/.env`, `.venv/`.
