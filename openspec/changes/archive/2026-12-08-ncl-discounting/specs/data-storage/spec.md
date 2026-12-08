## MODIFIED Requirements

### Requirement: Таблицы NCL
Схема результатов модуля NCL SHALL создаваться из `sql/create_ncl_tables.sql`:
- `ncl_monthly` — строка на месяц: `period_month` (первое число месяца, `YYYY-MM-01`), `gross`, `reserve`, `write_offs`, `recoveries`, `s3_ead`, `s3_reserve`, `new_defaults`, `new_default_ead`, `provision_charge`, `cor_annualized`, `coverage`, `stage2_share`, `stage3_share`, `stage3_coverage`;
- `ncl_annual` — строка на год: `year`, `provision_charge`, `write_offs`, `recoveries`, `avg_gross`, `new_defaults`, `new_default_ead`, `reserve_end`, `coverage_end`, `stage3_share_end`, `stage3_coverage_end`, `cor`, `ncl_rate`;
- `ncl_parameters` — параметры в длинном формате: `parameter` (`pd12`, `pd_lifetime`, `ttd12`, `ttd_lifetime` — среднее время до дефолта в месяцах, `recovery`, `lgd`, `discounted` — 1 или 0, `window_start`, `window_end`), `key` (бакет, месяц j после дефолта, `all` или месяц окна), `value`, `observations`.

Доли и ставки MUST храниться долями единицы (0.056, а не 5.6).

#### Scenario: CoR 2015 года запросом
- **WHEN** аналитик выполняет `SELECT cor FROM ncl_annual WHERE year = 2015`
- **THEN** получает то же значение, что в `ncl_annual.csv`
