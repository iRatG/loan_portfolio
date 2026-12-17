# data-storage

## Purpose

Схема хранения данных симуляции в SQLite, единицы измерения полей и валидация конфигурации. Это словарь данных, на который опираются модули 1–2, аналитика, дашборд и AI-агент.

## Requirements

### Requirement: Расположение базы и DDL
Система SHALL хранить данные в базе, заданной `[database].connection_string` (по умолчанию `sqlite:///credit_sim.db` в корне проекта). Схема `loan_issue` и `macro_params_log` MUST создаваться из `sql/create_tables.sql` без удаления существующих данных, схема `credit_fact_history` — из `sql/create_fact_tables.sql`. Файл базы MUST NOT попадать в git.

#### Scenario: Первый запуск
- **WHEN** модуль 1 запускается без файла базы
- **THEN** файл `credit_sim.db` создаётся, и в нём есть таблицы `loan_issue` и `macro_params_log`

### Requirement: Таблица loan_issue
Таблица `loan_issue` SHALL содержать по строке на выдачу: `loan_id` (автоинкремент), `issue_date` (ISO-дата `YYYY-MM-DD`), `cohort_month` (первое число месяца выдачи), `loan_amount` (рубли, 2 знака), `interest_rate` (годовая ставка в процентах, например 13.25), `term_months`, `product_type`, макропараметры на дату выдачи (`macro_rate_cbr` в процентах, `macro_employment_rate` и `macro_unemployment_rate` в процентах, `macro_index` — безразмерный), сезонные коэффициенты (`season_k_issue`, `season_k_amount`, `season_period_name`), `created_at`, `batch_id`. По `issue_date`, `cohort_month` и `batch_id` MUST быть индексы.

#### Scenario: Единицы ставки
- **WHEN** аналитик читает `interest_rate = 13.25`
- **THEN** это 13.25% годовых, а не доля

### Requirement: Таблица macro_params_log
Таблица `macro_params_log` SHALL содержать по одной строке на месяц (`year_month` — первое число месяца, уникальный ключ) с полями `rate_cbr`, `employment_rate`, `unemployment_rate`, `macro_index`, `k_macro_calculated`, `source`, `created_at`.

#### Scenario: Уникальность месяца
- **WHEN** модуль 1 запускается повторно
- **THEN** число строк в `macro_params_log` не меняется

### Requirement: Таблица credit_fact_history
Таблица `credit_fact_history` SHALL содержать по строке на кредит и месяц: `loan_id`, `period_month` (последний день месяца, `YYYY-MM-DD`), `MOB`, денежные поля в рублях с 2 знаками (`balance_principal` — весь непогашенный основной долг, включая просроченный; `overdue_principal`; `interest_scheduled` — проценты, начисленные за месяц; `overdue_interest`; `scheduled_payment` — плановый аннуитет; `actual_payment` — всё, что заёмщик внёс в месяце), `DPD_bucket`, `overdue_days`, `status`, `migration_scenario`, `created_at`, `batch_id`. Комбинация `(loan_id, period_month, batch_id)` MUST быть уникальной; по `loan_id` и `period_month` MUST быть индексы.

#### Scenario: Соединение выдач и факта
- **WHEN** аналитик соединяет `credit_fact_history` с `loan_issue` по `loan_id`
- **THEN** у каждой строки факта находится ровно одна выдача

### Requirement: Валидация конфигурации
При запуске модулей система SHALL проверять `config.toml`. Модуль 1 проверяет наличие секций `simulation`, `loan_parameters`, `sensitivity`, `database`; `start_year ≤ end_year`; положительные суммы и `min_amount < max_amount`; сроки не меньше 1 месяца и `min_term_months < max_term_months`. Модуль 2 проверяет наличие и типы полей всех пяти секций, включая `collections`. При нарушении запуск MUST завершаться ошибкой с указанием проблемы.

#### Scenario: Перепутанные границы суммы
- **WHEN** `min_amount = 2 000 000`, `max_amount = 50 000`
- **THEN** модуль 1 завершается ошибкой «min_amount must be < max_amount»

### Requirement: Описания параметров
Каждый параметр секций `simulation`, `loan_parameters`, `sensitivity`, `collections` SHALL иметь текстовое описание в соответствующей подсекции `[descriptions]` файла `config.toml`.

#### Scenario: Новый параметр
- **WHEN** в `[collections]` добавляется новый параметр
- **THEN** в `[descriptions.collections]` добавляется его описание
