## ADDED Requirements

### Requirement: Макродрайверы в credit_fact_history
Таблица `credit_fact_history` SHALL содержать макропараметры и сезонность месяца строки: `macro_rate_cbr` (ставка ЦБ, %), `macro_employment_rate` (занятость, %), `season_factor` (`k_delinquency` сезонного периода месяца).

#### Scenario: Один месяц — одни драйверы
- **WHEN** аналитик группирует строки факта по `period_month`
- **THEN** внутри месяца у всех строк одинаковые `macro_rate_cbr`, `macro_employment_rate` и `season_factor`
