## ADDED Requirements

### Requirement: Поля взыскания и списания
Таблица `credit_fact_history` SHALL содержать поля `recovery_amount` (взыскано в месяце после дефолта), `write_off_principal` и `write_off_interest` (списано в месяце), в рублях с 2 знаками; вне соответствующих событий — 0. Статус `written_off` MUST означать, что остаток долга списан, и строка последняя для кредита.

#### Scenario: LGD по данным
- **WHEN** аналитик суммирует `recovery_amount` по кредиту после дефолта и делит на EAD строки первого дефолта
- **THEN** он получает recovery rate кредита, а `1 − recovery rate` — его LGD

### Requirement: Справочник взыскания
Параметры взыскания SHALL храниться в `credit_simulation/config/recovery_reference.json`: `write_off_after_months` (целое ≥ 1), `monthly_recovery_curve` (доли EAD по месяцам после дефолта, длина равна `write_off_after_months`, каждая доля в [0, 1]), `noise_range` (упорядоченная пара неотрицательных множителей). Нарушение MUST останавливать модуль 2 с ошибкой.

#### Scenario: Кривая не той длины
- **WHEN** `write_off_after_months = 24`, а кривая содержит 12 значений
- **THEN** модуль 2 завершается ошибкой валидации справочника взыскания
