## MODIFIED Requirements

### Requirement: Взыскание после дефолта
В m-м месяце после дефолта (m = 1 … `write_off_after_months` из `recovery_reference.json`) система SHALL начислять recovery-платёж `EAD × monthly_recovery_curve[m] × U(noise_range) × k_macro^(−η)`, но не больше остатка долга. Здесь `k_macro` — макрострессовый множитель текущего месяца из требования «Намерение заёмщика по матрице миграций» (`(1 + max(0, rate_cbr − 10)/50) × (1 + 10 × gamma_macro × max(0, 1 − macro_index))`), а `η = macro_elasticity` из `recovery_reference.json`; при `η = 0` множитель равен 1. Платёж MUST гасить сначала просроченные проценты, затем тело, и записываться в `recovery_amount` и `actual_payment`. Проценты в фазе взыскания MUST NOT начисляться. Строки взыскания имеют статус `default`, бакет "90+", сценарий `recovery`, `scheduled_payment = 0`; `overdue_days` растёт на число дней месяца.

#### Scenario: Первый месяц взыскания
- **WHEN** EAD = 100 000, `monthly_recovery_curve[1] = 0.03`, случайный множитель 1.0, `k_macro = 1`
- **THEN** `recovery_amount = 3000`, `interest_scheduled = 0`, статус `default`

#### Scenario: Долг взыскан полностью
- **WHEN** recovery-платёж покрывает весь остаток долга до срока списания
- **THEN** статус строки `repaid`, и строка последняя

#### Scenario: Взыскание в кризис
- **WHEN** EAD = 100 000, `monthly_recovery_curve[1] = 0.10`, случайный множитель 1.0, ставка ЦБ месяца 15%, макроиндекс 1, `η = 2`
- **THEN** `k_macro = 1.1`, и `recovery_amount = 10 000 / 1.21 ≈ 8264.46`
