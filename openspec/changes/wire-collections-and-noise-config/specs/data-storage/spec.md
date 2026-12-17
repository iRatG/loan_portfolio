## MODIFIED Requirements

### Requirement: Валидация конфигурации
При запуске модулей система SHALL проверять `config.toml`. Модуль 1 проверяет наличие секций `simulation`, `loan_parameters`, `sensitivity`, `database`; `start_year ≤ end_year`; положительные суммы и `min_amount < max_amount`; сроки не меньше 1 месяца и `min_term_months < max_term_months`. Модуль 2 проверяет наличие и типы полей всех пяти секций, включая `collections`, и дополнительно:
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
