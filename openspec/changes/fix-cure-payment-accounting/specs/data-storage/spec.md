## ADDED Requirements

### Requirement: Погашенные суммы в credit_fact_history
Таблица `credit_fact_history` SHALL содержать поля `paid_principal` (основной долг, погашенный в месяце, включая просроченный) и `paid_interest` (проценты, погашенные в месяце, включая просроченные), в рублях с 2 знаками.

#### Scenario: Платёж без просрочки
- **WHEN** заёмщик в бакете "0" внёс плановый аннуитет 8 884.88, из них 1 000.00 процентов
- **THEN** `paid_interest = 1000.00`, `paid_principal = 7884.88`
