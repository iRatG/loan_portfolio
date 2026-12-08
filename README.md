# NCL Risk Simulation & Analytics (2010–2015)

Синтетический розничный кредитный портфель 2010–2015 годов и риск-аналитика на нём: выдачи, помесячная жизнь кредитов до погашения или списания, метрики просрочки, резервы ECL, NCL и Cost of Risk. Есть дашборд и AI-агент для вопросов к базе.

| Модуль | Что делает | Команда |
|---|---|---|
| 1. Выдачи | кредиты по месяцам с учётом макро и сезонности | `python -m credit_simulation.src.main` |
| 2. Факт | помесячная жизнь каждого кредита: платежи, просрочка, cure, дефолт, взыскание, списание | `python -m credit_simulation.src.module2_simulator` |
| Проверка | автоматические проверки реалистичности и денежных инвариантов | `python -m credit_simulation.src.validation` |
| Аналитика | DPD, roll-rate, PAR, стадии, cure и default rate, Vintage PD | `python -m credit_simulation.src.analysis_risk_module2` |
| 3. NCL | PD, LGD, резерв ECL, NCL rate, Cost of Risk | `python -m credit_simulation.src.ncl` |

Термины — в [GLOSSARY.md](GLOSSARY.md). Поведение каждой части описано в спеках [openspec/specs/](openspec/specs/), ключевые решения — в [docs/adr/](docs/adr/).

## Установка

Нужен Python 3.11. Все зависимости (симулятор, дашборд, AI-агент) — в одном `requirements.txt`.

```bash
python -m venv .venv
.venv/Scripts/activate          # Windows; Linux/Mac: source .venv/bin/activate
pip install -r requirements.txt
```

## Генерация данных и расчёты

Все команды запускаются из корня репозитория. База — `credit_sim.db` в корне.

```bash
python -m credit_simulation.src.main                 # модуль 1: ~70 тыс. выдач, ~10 с
python -m credit_simulation.src.module2_simulator    # модуль 2: ~2 млн строк факта, ~1 мин
python -m credit_simulation.src.validation           # проверки, отчёт logs/validation_report.json
python -m credit_simulation.src.analysis_risk_module2 --plots   # CSV и PNG метрик в logs/
python -m credit_simulation.src.ncl                  # модуль 3: таблицы ncl_* в базе и logs/ncl_*.csv, ~25 с
```

- Модуль 1 перезаписывает свой пакет выдач (`batch_id`), поэтому повторный запуск даёт ту же базу.
- Модуль 2 пересоздаёт `credit_fact_history`. Параметры: `--seed` (по умолчанию 42), `--workers` (по умолчанию число ядер − 1). Результат не зависит от числа процессов: у каждого кредита свой генератор случайных чисел.
- `validation` возвращает код 1, если хотя бы одна проверка не пройдена.
- У аналитики и NCL есть `--start` и `--end` (по умолчанию 2010-01 и 2015-12) и `--outdir` (по умолчанию `logs`).

Время указано для 4-ядерной машины.

## Как устроена симуляция

**Выдачи.** Количество в месяц зависит от ставки ЦБ, занятости и сезонности (коэффициенты `alpha_rate`, `beta_employment` в `[sensitivity]`). Ставка кредита = ставка ЦБ + маржа + шум. Макропоказатели интерполируются по месяцам. Справочники — `credit_simulation/config/*.json`.

**Жизнь кредита.** Аннуитет считается в `Decimal`. Каждый месяц:
1. заёмщик получает намерение (intent-бакет) по матрице миграций года;
2. вероятности ухудшения растут с макро (`gamma_macro`), сезонностью (`k_delinquency`) и не допускают прыжка больше чем на одну ступень;
3. платёж распределяется по политике бакета (просроченные проценты → текущие → просроченное тело → текущее тело);
4. DPD — возраст самой старой непогашенной суммы (FIFO);
5. итоговый бакет — худший из intent и fact (`bucket_priority = "max"`).

Шумовые сценарии (`noise_reference.json`): технические задержки, внезапный переход в тяжёлую просрочку, частичное и полное досрочное погашение.

**Финал.** Кредит с просрочкой на конец срока живёт дальше, пока не вылечится или не дойдёт до дефолта. Дефолт (90+) — поглощающее состояние. После дефолта идёт взыскание по кривой `recovery_reference.json` (~40% EAD за 24 месяца), затем остаток списывается. У каждого кредита последняя строка — `repaid` или `written_off`.

**Инвариант.** В каждой строке `Δbalance = paid_principal + write_off_principal` и `actual_payment = paid_principal + paid_interest`. Проверяется в `validation` и тестах.

Подробно — в спеке [loan-lifecycle-simulation](openspec/specs/loan-lifecycle-simulation/spec.md). Схема таблиц — в [data-storage](openspec/specs/data-storage/spec.md) и `sql/`.

## Модуль 3: NCL и Cost of Risk

Методология — спека [ncl-cost-of-risk](openspec/specs/ncl-cost-of-risk/spec.md). Результаты пишутся в таблицы `ncl_monthly`, `ncl_annual`, `ncl_parameters` (схема — `sql/create_ncl_tables.sql`) и в `logs/ncl_monthly.csv`, `ncl_annual.csv`, `ncl_parameters.json`. Дашборд и AI-агент читают таблицы.

- **Стадии (прокси IFRS9):** Stage 1 — DPD < 30, Stage 2 — 30–89, Stage 3 — DPD ≥ 90 или дефолт.
- **PD12 и PD lifetime** по бакетам 0 / 1-30 / 31-60 / 61-90: доля месяцев-наблюдений, после которых кредит впервые дефолтит в течение 12 месяцев или когда-либо (through-the-cycle, окно 2010–2015).
- **LGD** = 1 − Σ R(j), где R(j) — средняя доля EAD, взысканная в j-м месяце после дефолта, по дефолтам с завершённым взысканием.
- **ECL строки:** Stage 1 — PD12 × LGD × EAD, Stage 2 — PDlife × LGD × EAD, Stage 3 — EAD минус ожидаемое оставшееся взыскание.
- **Provision charge** = Δрезерва + списания. **CoR** = Σ charge / средний портфель. **NCL rate** = списания / средний портфель.

Результат на базе с `seed = 42`:

| Год | CoR | NCL rate | Покрытие резервом | Доля Stage 3 | Новых дефолтов |
|---|---|---|---|---|---|
| 2010 | 7.3% | 0.0% | 3.8% | 1.0% | 110 |
| 2011 | 2.6% | 0.0% | 4.7% | 2.2% | 372 |
| 2012 | 2.5% | 0.4% | 6.2% | 3.7% | 729 |
| 2013 | 3.0% | 1.2% | 8.5% | 6.2% | 1 271 |
| 2014 | 5.6% | 2.0% | 12.5% | 11.2% | 2 271 |
| 2015 | 6.2% | 3.1% | 15.4% | 14.2% | 2 349 |

![Cost of Risk и NCL rate](docs/img/ncl_cor.png)

LGD = 60%, PD12 бакета "0" ≈ 4.2%, бакета "61-90" ≈ 84%. Высокий CoR 2010 года — эффект старта: резерв формируется на портфеле, который растёт с нуля. NCL rate отстаёт от CoR, потому что списание наступает через 24 месяца после дефолта. Кризис 2014–2015 удваивает CoR относительно 2012–2013.

Это не оценка по IFRS 9. PD и LGD оцениваются на том же окне, к которому применяются. Прогнозных макросценариев и дисконтирования нет, Stage 2 определяется только по DPD ≥ 30. Подробнее — [ADR 0009](docs/adr/0009-ncl-ttc-pd-no-forward-looking.md).

### Проверка вне выборки

`python -m credit_simulation.src.ncl --backtest 2013-12` оценивает PD12 и LGD только по данным, известным на дату (PD — по окну до T−12, чтобы исход был виден), и сравнивает прогноз дефолтов активного портфеля на следующие 12 месяцев с фактом. Результат — `logs/ncl_backtest.csv`.

| Дата прогноза | PD по окну | Прогноз дефолтов | Факт | Факт / прогноз | Бакет "0": PD12 вне выборки / на всём окне |
|---|---|---|---|---|---|
| 2012-12 | 2010–2011 | 694 | 1 075 | 1.55 | 1.9% / 4.2% |
| 2013-12 | 2010–2012 | 960 | 1 977 | 2.06 | 2.3% / 4.2% |
| 2014-12 | 2010–2013 | 1 208 | 2 029 | 1.68 | 3.2% / 4.2% |

PD через цикл, оценённая по прошлому, недооценивает дефолты следующего года: риск портфеля растёт с 2012 года, а на кризисный 2014 год факт вдвое выше прогноза. Точнее всего прогноз в бакете "61-90" (факт / прогноз 1.01–1.06), хуже всего в "0", где дефолт зависит от будущего макро. LGD вне выборки совпадает с оценкой на всём окне (≈ 60%). Это аргумент за прогнозный ECL с макросценариями (#22).

## Дашборд, лендинг, AI-агент

```bash
# всё сразу
.\start_all.ps1        # Windows PowerShell; есть также start_all.bat и start_all.sh

# по отдельности
cd landing && python server.py                                          # http://localhost:8000
python -m credit_simulation.src.dashboard_app --conn "sqlite:///credit_sim.db" --port 8050   # http://localhost:8050
cd ai_agent && streamlit run app_streamlit_advanced.py                  # http://localhost:8501
```

Вкладки дашборда: Config (параметры с описаниями из `[descriptions]`), DPD, PAR, IFRS9, Payments, Vintages, Issuance, Quarterly, NCL. Метрики считаются теми же функциями, что и в модуле аналитики, поэтому значения совпадают с CSV.

| Выдачи | PAR | NCL |
|---|---|---|
| ![Выдачи](docs/img/plot_amount_sum.png) | ![PAR](docs/img/risk_plot_par.png) | ![NCL](docs/img/ncl_cor.png) |

**AI-агент** (LangChain): вопрос на русском превращается в SQL, агент выполняет запрос и отвечает текстом. Работает через OpenAI или Anthropic. Ключи хранятся в `ai_agent/.env`: скопируйте `ai_agent/env.example` в `.env` и заполните. Интерфейсы — Streamlit, CLI (`python cli.py`) и пакетный режим (`batch.py`). Примеры вопросов: «Какая доля портфеля в просрочке 30+?», «Динамика PAR30 в 2014–2015», «Какой Cost of Risk в 2015 году?». Спека — [ai-sql-agent](openspec/specs/ai-sql-agent/spec.md).

## Метрики

| Метрика | Определение |
|---|---|
| Распределение по DPD | доли бакетов 0 / 1-30 / 31-60 / 61-90 / 90+ по количеству |
| Roll-rate | доля переходов из бакета в бакет за месяц |
| PAR30/60/90 | доля баланса с просрочкой больше 30/60/90 дней |
| Cure rate | доля кредитов в просрочке прошлого месяца, вернувшихся в "0" |
| Default rate | первые дефолты месяца / активные кредиты на конец прошлого месяца |
| Платёжная дисциплина | Σ min(факт, план) / Σ план по строкам с графиком |
| Vintage PD 12m | доля кредитов когорты выдачи, дефолтнувших в MOB 0–11 |

Точные определения и сценарии — в спеке [risk-analytics](openspec/specs/risk-analytics/spec.md).

## Конфигурация

`credit_simulation/config/config.toml` валидируется Pydantic-моделью (`credit_simulation/src/utils/settings.py`): опечатка в значении или вероятность больше 1 останавливает запуск с понятной ошибкой.

- `[simulation]` — период, базовая интенсивность выдач, `random_seed`;
- `[loan_parameters]` — суммы и сроки;
- `[sensitivity]` — чувствительность к макро;
- `[collections]` — правила DPD, cure, политики оплаты по бакетам, кризисный множитель;
- `[descriptions]` — пояснения к параметрам (показываются в дашборде).

Справочники: `migration_matrix.json`, `season_reference.json`, `noise_reference.json`, `recovery_reference.json`.

## Структура

```
credit_simulation/
  config/          конфиг и справочники
  src/
    main.py                  модуль 1
    module2_simulator.py     модуль 2
    validation.py            проверки данных
    analysis_risk_module2.py риск-метрики
    ncl.py                   модуль 3
    dashboard_app.py         дашборд Dash
    generators/ database/ utils/
sql/               DDL таблиц
ai_agent/          AI-агент
landing/           лендинг
tests/             pytest
openspec/          спеки и изменения
docs/              ТЗ (исторические), ADR, картинки
```

## Тесты

```bash
pytest          # ~60 тестов, < 15 с
```

Тесты покрывают: симуляцию одного кредита (по требованию спеки на тест), валидацию конфига, определения метрик, сквозной прогон модуля 2 на временной базе (включая независимость от числа процессов), NCL на синтетическом факте.

## Разработка

Изменения поведения проходят через OpenSpec: proposal → спека-дельта → реализация → архив. Процесс описан в [CONTRIBUTING.md](CONTRIBUTING.md), инструкции для AI-агентов — в [AGENTS.md](AGENTS.md). Задачи — в GitHub Issues.

## Безопасность

- Ключи API — только в `ai_agent/.env`, он в `.gitignore`.
- Не коммитятся `credit_sim.db`, `logs/`, `.venv/`.
- Дашборд и AI-агент только читают базу: агент открывает SQLite в режиме `mode=ro` и отклоняет прямой SQL, кроме SELECT.
