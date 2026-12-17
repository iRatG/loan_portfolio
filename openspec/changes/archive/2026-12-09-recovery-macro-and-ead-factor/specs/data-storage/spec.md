## MODIFIED Requirements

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
