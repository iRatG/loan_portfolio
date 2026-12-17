## MODIFIED Requirements

### Requirement: Помесячный цикл и строки факта
Для каждого кредита система SHALL проходить месяцы начиная с месяца выдачи (MOB = 0), формируя одну строку факта на месяц с `period_month` = последний день месяца. В плановой фазе (MOB < `term_months`) проценты к уплате MUST считаться как `balance_principal × r`, а плановое тело — как `min(balance_principal − overdue_principal, A − проценты)`, но не меньше нуля; в последнем плановом месяце (MOB = `term_months − 1`) плановое тело MUST равняться всему непросроченному остатку тела. Когда после платежей месяца остаток тела и все просрочки равны нулю, статус строки MUST быть `repaid`, и строка MUST быть последней. Если после плановой фазы долг остался, кредит MUST продолжать жить в фазе после срока: `scheduled_payment = 0`, проценты начисляются на остаток тела, неоплаченные проценты уходят в просрочку, платёж определяется политикой intent-бакета, сценарий `post_maturity`; итоговый бакет MUST быть не лучше fact-бакета, а ограничение `cap_to_bucket` не применяется, поэтому неплатящий кредит доходит до дефолта при любых настройках приоритета. Цикл MUST продолжаться, пока кредит не станет `repaid` или `written_off`.

#### Scenario: Кредит без просрочек
- **WHEN** заёмщик каждый месяц находится в бакете "0" и не гасит досрочно
- **THEN** у кредита ровно `term_months` строк с MOB от 0 до `term_months − 1`, в последней строке остаток тела 0 и статус `repaid`

#### Scenario: Просрочка на конец срока
- **WHEN** после последнего планового месяца у кредита осталась просрочка
- **THEN** появляются строки с MOB ≥ `term_months`, `scheduled_payment = 0` и сценарием `post_maturity`, пока кредит не станет `repaid` или не уйдёт в дефолт

### Requirement: Дефолт
Кредит SHALL переходить в статус `default`, как только итоговый бакет месяца становится "90+". Сумма `balance_principal + overdue_interest` в строке первого дефолта — EAD кредита. Дефолт MUST быть поглощающим: после него кредит остаётся в бакете "90+" и проходит фазу взыскания до списания или полного погашения.

#### Scenario: Попадание в 90+
- **WHEN** итоговый бакет месяца "90+"
- **THEN** статус строки `default`, и со следующего месяца начинается взыскание

### Requirement: Состав строки факта
Каждая строка `credit_fact_history` SHALL содержать: `loan_id`, `period_month`, `MOB`, `DPD_bucket`, `overdue_days`, `balance_principal`, `overdue_principal`, `interest_scheduled`, `overdue_interest`, `scheduled_payment`, `actual_payment`, `paid_principal`, `paid_interest`, `recovery_amount`, `write_off_principal`, `write_off_interest`, `status` (`active` | `repaid` | `default` | `written_off`), `migration_scenario` (`base` | `early_repay` | `tech_delay` | `jump` | `partial_repay` | `post_maturity` | `recovery` | `write_off`), макродрайверы месяца, `batch_id`. Денежные поля MUST быть округлены до копеек. `balance_principal` MUST включать просроченное тело.

#### Scenario: Остаток включает просрочку
- **WHEN** плановое тело 2000 не оплачено
- **THEN** `balance_principal` не уменьшается на 2000, а `overdue_principal` увеличивается на 2000

### Requirement: Сохранение денег
Для каждой строки факта система SHALL обеспечивать: `balance_principal` прошлой строки (для MOB = 0 — сумма кредита) минус `balance_principal` текущей строки равно `paid_principal + write_off_principal`; `actual_payment` равно `paid_principal + paid_interest`. Расхождение MUST NOT превышать 0.01 руб.

#### Scenario: Инвариант на сгенерированных данных
- **WHEN** проверка проходит по всем строкам `credit_fact_history`
- **THEN** нет ни одной строки, где нарушено любое из двух равенств больше чем на 0.01

## ADDED Requirements

### Requirement: Взыскание после дефолта
В m-м месяце после дефолта (m = 1 … `write_off_after_months` из `recovery_reference.json`) система SHALL начислять recovery-платёж `EAD × monthly_recovery_curve[m] × U(noise_range)`, но не больше остатка долга. Платёж MUST гасить сначала просроченные проценты, затем тело, и записываться в `recovery_amount` и `actual_payment`. Проценты в фазе взыскания MUST NOT начисляться. Строки взыскания имеют статус `default`, бакет "90+", сценарий `recovery`, `scheduled_payment = 0`; `overdue_days` растёт на число дней месяца.

#### Scenario: Первый месяц взыскания
- **WHEN** EAD = 100 000, `monthly_recovery_curve[1] = 0.03`, случайный множитель 1.0
- **THEN** `recovery_amount = 3000`, `interest_scheduled = 0`, статус `default`

#### Scenario: Долг взыскан полностью
- **WHEN** recovery-платёж покрывает весь остаток долга до срока списания
- **THEN** статус строки `repaid`, и строка последняя

### Requirement: Списание
В месяце номер `write_off_after_months` после дефолта система SHALL списывать непогашенный остаток: тело — в `write_off_principal`, проценты — в `write_off_interest`. Остатки обнуляются, статус `written_off`, сценарий `write_off`; строка MUST быть последней строкой кредита. Recovery-платёж этого месяца MUST зачисляться до списания.

#### Scenario: Списание через 24 месяца
- **WHEN** `write_off_after_months = 24`, и через 24 месяца после дефолта остаток тела 50 000, процентов 4 000
- **THEN** `write_off_principal = 50000`, `write_off_interest = 4000`, `balance_principal = 0`, статус `written_off`
