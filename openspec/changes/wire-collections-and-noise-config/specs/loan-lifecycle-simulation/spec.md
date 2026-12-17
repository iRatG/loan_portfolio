## MODIFIED Requirements

### Requirement: Возраст просрочки и итоговый бакет
Система SHALL вести счётчик дней просрочки: если после всех платежей месяца осталась любая просрочка, к счётчику прибавляется число дней месяца (при технической просрочке — число дней задержки), иначе счётчик обнуляется. Fact-бакет MUST определяться по счётчику: 1–30 → "1-30", 31–60 → "31-60", 61–90 → "61-90", больше 90 → "90+", 0 → "0". Итоговый бакет MUST выбираться по `[collections].bucket_priority`: `intent` — intent-бакет, `fact` — fact-бакет, `max` — худший из двух. Если `escalation_after_n_missed_principal = N > 0`, и плановое тело не погашено полностью `count ≥ N` месяцев подряд, итоговый бакет MUST быть не лучше fact-бакета для `30 × count` дней. После выбора итогового бакета:
- если он "0", счётчик обнуляется;
- если счётчик меньше нижней границы итогового бакета (1, 31, 61, 91), счётчик поднимается до неё;
- при `dpd_mode = "cap_to_bucket"` счётчик, превышающий верхнюю границу итогового бакета (30, 60, 90), опускается до неё.

В `overdue_days` записывается значение счётчика.

#### Scenario: Четыре месяца без оплаты
- **WHEN** заёмщик не платит ничего 4 месяца подряд по 30–31 дню
- **THEN** счётчик превышает 90 и fact-бакет становится "90+"

#### Scenario: Приоритет max
- **WHEN** `bucket_priority = "max"`, intent-бакет "31-60", fact-бакет "1-30", счётчик 30
- **THEN** итоговый бакет "31-60", а `overdue_days = 31`

#### Scenario: Эскалация
- **WHEN** `bucket_priority = "intent"`, `dpd_mode = "cap_to_bucket"`, `escalation_after_n_missed_principal = 3`, и заёмщик третий месяц подряд гасит проценты, но не плановое тело, а intent-бакет "1-30"
- **THEN** итоговый бакет "61-90" (90 дней)

#### Scenario: cap_to_bucket
- **WHEN** `bucket_priority = "intent"`, `dpd_mode = "cap_to_bucket"`, intent-бакет "1-30", счётчик 45
- **THEN** итоговый бакет "1-30", `overdue_days = 30`

### Requirement: Состав строки факта
Каждая строка `credit_fact_history` SHALL содержать: `loan_id`, `period_month`, `MOB`, `DPD_bucket`, `overdue_days`, `balance_principal`, `overdue_principal`, `interest_scheduled`, `overdue_interest`, `scheduled_payment`, `actual_payment`, `paid_principal`, `paid_interest`, `status` (`active` | `repaid` | `default`), `migration_scenario` (`base` | `early_repay` | `tech_delay` | `jump` | `partial_repay`), макродрайверы месяца, `batch_id`. Денежные поля MUST быть округлены до копеек. `balance_principal` MUST включать просроченное тело.

#### Scenario: Остаток включает просрочку
- **WHEN** плановое тело 2000 не оплачено
- **THEN** `balance_principal` не уменьшается на 2000, а `overdue_principal` увеличивается на 2000

## ADDED Requirements

### Requirement: Техническая просрочка
Если intent-бакет месяца "0", система SHALL с вероятностью `noise.tech_delay_prob` моделировать техническую просрочку: платёж месяца не вносится, к счётчику просрочки прибавляется случайное целое число дней из диапазона `noise.tech_delay_days`, итоговый бакет "1-30", сценарий `tech_delay`. Исходным бакетом матрицы следующего месяца MUST оставаться "0".

#### Scenario: Пропуск платежа на 5 дней
- **WHEN** у заёмщика в "0" сработала техническая просрочка с задержкой 5 дней
- **THEN** `actual_payment = 0`, `overdue_days = 5`, `DPD_bucket = "1-30"`, `migration_scenario = "tech_delay"`, а в следующем месяце intent выбирается по строке "0" матрицы

### Requirement: Скачок в тяжёлую просрочку
Каждый месяц система SHALL с вероятностью `noise.jump_to_delinquency_prob`, умноженной на `noise.shock_multiplier` в месяцы со ставкой ЦБ не ниже 12%, назначать intent-бакет "61-90", если исходный бакет лучше "61-90". Сценарий месяца — `jump`.

#### Scenario: Скачок в кризис
- **WHEN** ставка ЦБ месяца 17%, `jump_to_delinquency_prob = 0.002`, `shock_multiplier = 2`
- **THEN** вероятность скачка в этом месяце 0.004

### Requirement: Частичное досрочное погашение
Если intent-бакет месяца "0" и техническая просрочка не сработала, система SHALL с вероятностью `noise.partial_repay_prob` моделировать частичное досрочное погашение: сверх базового платежа гасится доля остатка тела, равномерно случайная в диапазоне `noise.partial_repay_share`. Плановый аннуитет MUST NOT пересчитываться. Сценарий месяца — `partial_repay`.

#### Scenario: Сокращение срока
- **WHEN** заёмщик досрочно погасил 20% остатка
- **THEN** `paid_principal` месяца включает эти 20%, `scheduled_payment` в следующих месяцах не меняется, и кредит закрывается раньше срока
