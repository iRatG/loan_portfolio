# data-storage

## Purpose

Схема хранения данных симуляции в SQLite, единицы измерения полей и валидация конфигурации. Это словарь данных, на который опираются модули 1–2, аналитика, дашборд и AI-агент.

## Requirements

### Requirement: Расположение базы и DDL
Система SHALL хранить данные в базе, заданной `[database].connection_string` (по умолчанию `sqlite:///credit_sim.db` в корне проекта). Схема `loan_issue` и `macro_params_log` MUST создаваться из `sql/create_tables.sql` без удаления существующих данных, схема `credit_fact_history` — из `sql/create_fact_tables.sql`. Файл базы MUST NOT попадать в git.

#### Scenario: Первый запуск
- **WHEN** модуль 1 запускается без файла базы
- **THEN** файл `credit_sim.db` создаётся, и в нём есть таблицы `loan_issue` и `macro_params_log`

### Requirement: Таблица loan_issue
Таблица `loan_issue` SHALL содержать по строке на выдачу: `loan_id` (автоинкремент), `issue_date` (ISO-дата `YYYY-MM-DD`), `cohort_month` (первое число месяца выдачи), `loan_amount` (рубли, 2 знака), `interest_rate` (годовая ставка в процентах, например 13.25), `term_months`, `product_type`, макропараметры на дату выдачи (`macro_rate_cbr` в процентах, `macro_employment_rate` и `macro_unemployment_rate` в процентах, `macro_index` — безразмерный), сезонные коэффициенты (`season_k_issue`, `season_k_amount`, `season_period_name`), `created_at`, `batch_id`. По `issue_date`, `cohort_month` и `batch_id` MUST быть индексы.

#### Scenario: Единицы ставки
- **WHEN** аналитик читает `interest_rate = 13.25`
- **THEN** это 13.25% годовых, а не доля

### Requirement: Таблица macro_params_log
Таблица `macro_params_log` SHALL содержать по одной строке на месяц (`year_month` — первое число месяца, уникальный ключ) с полями `rate_cbr`, `employment_rate`, `unemployment_rate`, `macro_index`, `k_macro_calculated`, `source`, `created_at`.

#### Scenario: Уникальность месяца
- **WHEN** модуль 1 запускается повторно
- **THEN** число строк в `macro_params_log` не меняется

### Requirement: Таблица credit_fact_history
Таблица `credit_fact_history` SHALL содержать по строке на кредит и месяц: `loan_id`, `period_month` (последний день месяца, `YYYY-MM-DD`), `MOB`, денежные поля в рублях с 2 знаками (`balance_principal` — весь непогашенный основной долг, включая просроченный; `overdue_principal`; `interest_scheduled` — проценты взноса месяца: в модели `installments` — за период между датами платежа, в MOB 0 — 0, в модели `policy` — начисленные за месяц; `overdue_interest`; `scheduled_payment` — плановый аннуитет; `actual_payment` — всё, что заёмщик внёс в месяце), `DPD_bucket`, `overdue_days`, `status`, `migration_scenario`, `created_at`, `batch_id`. Комбинация `(loan_id, period_month, batch_id)` MUST быть уникальной; по `loan_id` и `period_month` MUST быть индексы.

#### Scenario: Соединение выдач и факта
- **WHEN** аналитик соединяет `credit_fact_history` с `loan_issue` по `loan_id`
- **THEN** у каждой строки факта находится ровно одна выдача

### Requirement: Валидация конфигурации
При запуске модулей система SHALL проверять `config.toml`. Модуль 1 проверяет наличие секций `simulation`, `loan_parameters`, `sensitivity`, `database`; `start_year ≤ end_year`; положительные суммы и `min_amount < max_amount`; сроки не меньше 1 месяца и `min_term_months < max_term_months`. Модуль 2 проверяет наличие и типы полей всех пяти секций, включая `collections`, и дополнительно:
- `payment_model` ∈ {`installments`, `policy`}; при `installments` MUST быть `bucket_priority = "fact"`;
- `bucket_priority` ∈ {`fact`, `max`, `intent`}, `dpd_mode` ∈ {`age_oldest`, `cap_to_bucket`};
- ключи `p_cure_by_bucket` и `payment_policy_by_bucket` — только известные DPD-бакеты, вероятности в [0, 1];
- каждая политика оплаты — ровно 4 доли в [0, 1];
- в `noise_reference.json` вероятности в [0, 1], диапазоны `tech_delay_days` и `partial_repay_share` упорядочены, `shock_multiplier ≥ 1`.

При нарушении запуск MUST завершаться ошибкой с указанием проблемы.

#### Scenario: Перепутанные границы суммы
- **WHEN** `min_amount = 2 000 000`, `max_amount = 50 000`
- **THEN** модуль 1 завершается ошибкой «min_amount must be < max_amount»

#### Scenario: Опечатка в перечислимом параметре
- **WHEN** `bucket_priority = "maks"`
- **THEN** модуль 2 завершается ошибкой с указанием допустимых значений

#### Scenario: Модель взносов с приоритетом max
- **WHEN** `payment_model = "installments"`, `bucket_priority = "max"`
- **THEN** модуль 2 завершается ошибкой: для модели взносов нужен `bucket_priority = "fact"`

### Requirement: Описания параметров
Каждый параметр секций `simulation`, `loan_parameters`, `sensitivity`, `collections` SHALL иметь текстовое описание в соответствующей подсекции `[descriptions]` файла `config.toml`.

#### Scenario: Новый параметр
- **WHEN** в `[collections]` добавляется новый параметр
- **THEN** в `[descriptions.collections]` добавляется его описание

### Requirement: Погашенные суммы в credit_fact_history
Таблица `credit_fact_history` SHALL содержать поля `paid_principal` (основной долг, погашенный в месяце, включая просроченный) и `paid_interest` (проценты, погашенные в месяце, включая просроченные), в рублях с 2 знаками.

#### Scenario: Платёж без просрочки
- **WHEN** заёмщик в бакете "0" внёс плановый аннуитет 8 884.88, из них 1 000.00 процентов
- **THEN** `paid_interest = 1000.00`, `paid_principal = 7884.88`

### Requirement: Макродрайверы в credit_fact_history
Таблица `credit_fact_history` SHALL содержать макропараметры и сезонность месяца строки: `macro_rate_cbr` (ставка ЦБ, %), `macro_employment_rate` (занятость, %), `season_factor` (`k_delinquency` сезонного периода месяца).

#### Scenario: Один месяц — одни драйверы
- **WHEN** аналитик группирует строки факта по `period_month`
- **THEN** внутри месяца у всех строк одинаковые `macro_rate_cbr`, `macro_employment_rate` и `season_factor`

### Requirement: Поля взыскания и списания
Таблица `credit_fact_history` SHALL содержать поля `recovery_amount` (взыскано в месяце после дефолта), `write_off_principal` и `write_off_interest` (списано в месяце), в рублях с 2 знаками; вне соответствующих событий — 0. Статус `written_off` MUST означать, что остаток долга списан, и строка последняя для кредита.

#### Scenario: LGD по данным
- **WHEN** аналитик суммирует `recovery_amount` по кредиту после дефолта и делит на EAD строки первого дефолта
- **THEN** он получает recovery rate кредита, а `1 − recovery rate` — его LGD

### Requirement: Справочник взыскания
Параметры взыскания SHALL храниться в `credit_simulation/config/recovery_reference.json`: `write_off_after_months` (целое ≥ 1), `monthly_recovery_curve` (доли EAD по месяцам после дефолта, длина равна `write_off_after_months`, каждая доля в [0, 1]), `noise_range` (упорядоченная пара неотрицательных множителей), `macro_elasticity` (эластичность взыскания по макрострессу, от 0 до 10; если поле не задано — 0). Нарушение MUST останавливать модуль 2 с ошибкой.

#### Scenario: Кривая не той длины
- **WHEN** `write_off_after_months = 24`, а кривая содержит 12 значений
- **THEN** модуль 2 завершается ошибкой валидации справочника взыскания

#### Scenario: Отрицательная эластичность
- **WHEN** `macro_elasticity = −1`
- **THEN** модуль 2 завершается ошибкой валидации справочника взыскания

### Requirement: Таблицы NCL
Схема результатов модуля NCL SHALL создаваться из `sql/create_ncl_tables.sql`:
- `ncl_monthly` — строка на месяц: `period_month` (первое число месяца, `YYYY-MM-01`), `gross`, `reserve`, `write_offs`, `recoveries`, `s3_ead`, `s3_reserve`, `new_defaults`, `new_default_ead`, `provision_charge`, `cor_annualized`, `coverage`, `stage2_share`, `stage3_share`, `stage3_coverage`;
- `ncl_annual` — строка на год: `year`, `provision_charge`, `write_offs`, `recoveries`, `avg_gross`, `new_defaults`, `new_default_ead`, `reserve_end`, `coverage_end`, `stage3_share_end`, `stage3_coverage_end`, `cor`, `ncl_rate`;
- `ncl_parameters` — параметры в длинном формате: `parameter` (`pd12`, `pd_lifetime`, `ttd12`, `ttd_lifetime` — среднее время до дефолта в месяцах, `recovery`, `lgd`, `lgd_year` — LGD по году дефолта, `ead_factor12`, `ead_factor_lifetime` и `ead_factor12_seg`, `ead_factor_lifetime_seg` — коэффициенты EAD, `discounted` — 1 или 0, `window_start`, `window_end`, а также параметры сегментов и прогнозной поправки), `key` (бакет, сегмент, месяц j после дефолта, год, `all` или месяц окна), `value`, `observations`.

Доли и ставки MUST храниться долями единицы (0.056, а не 5.6).

#### Scenario: CoR 2015 года запросом
- **WHEN** аналитик выполняет `SELECT cor FROM ncl_annual WHERE year = 2015`
- **THEN** получает то же значение, что в `ncl_annual.csv`

#### Scenario: LGD по году дефолта запросом
- **WHEN** аналитик выполняет `SELECT key, value FROM ncl_parameters WHERE parameter = 'lgd_year'`
- **THEN** получает LGD по каждому году дефолта окна с завершённым взысканием
