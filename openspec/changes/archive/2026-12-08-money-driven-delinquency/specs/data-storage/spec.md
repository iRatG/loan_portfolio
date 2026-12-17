## MODIFIED Requirements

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
