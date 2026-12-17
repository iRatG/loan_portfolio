## MODIFIED Requirements

### Requirement: Количество выдач в месяц
Система SHALL рассчитывать количество выдач месяца как `round(base_monthly_issuance × k_macro × k_issue × k_random)`, где `k_random` — равномерное случайное число в [0.9, 1.1], а `k_macro = (1 − α·(rate_cbr − 8)/8) · (1 + β·(employment_rate − 94)/94) · macro_index`. Значения α и β MUST браться из `[sensitivity].alpha_rate` и `[sensitivity].beta_employment` конфигурации. Количество MUST быть неотрицательным.

#### Scenario: Шок ставки снижает выдачи
- **WHEN** ставка ЦБ растёт с 8 до 17, а остальные параметры не меняются
- **THEN** `k_macro` уменьшается и ожидаемое количество выдач месяца падает

#### Scenario: Чувствительность из конфигурации
- **WHEN** `alpha_rate` в конфигурации увеличен с 0.08 до 0.16 при том же seed
- **THEN** количество выдач в месяцы со ставкой ЦБ выше 8% уменьшается

## ADDED Requirements

### Requirement: Точка входа модуля 1
Модуль 1 SHALL запускаться из корня проекта командой `python -m credit_simulation.src.main` без изменения `PYTHONPATH`.

#### Scenario: Запуск из корня
- **WHEN** в корне проекта выполняется `python -m credit_simulation.src.main`
- **THEN** генерация завершается без ошибок импорта, и в `loan_issue` появляются выдачи

### Requirement: Идемпотентный перезапуск
Перед генерацией система SHALL удалять из `loan_issue` выдачи с тем же `batch_id`. Если после удаления таблица пуста, нумерация `loan_id` MUST начинаться с 1.

#### Scenario: Двойной запуск
- **WHEN** модуль 1 запускается дважды подряд с одной конфигурацией
- **THEN** `loan_issue` содержит те же строки и те же `loan_id`, что после одного запуска
