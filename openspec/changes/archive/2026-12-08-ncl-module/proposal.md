## Why

Цель проекта — модель NCL / Cost of Risk (ТЗ модуля 1, §1.3). После M1–M2 у симулятора есть всё необходимое: стабильные балансы с сохранением денег, первый дефолт с EAD, взыскание и списание. Нужен модуль, который превращает операционный факт в резервы, расходы на риск и чистые кредитные потери по месяцам и годам. Закрывает #17.

## What Changes

- Новый модуль `python -m credit_simulation.src.ncl` (модуль 3):
  - оценивает параметры риска на данных: PD 12m и lifetime по DPD-бакетам, кривую взыскания и LGD;
  - считает ECL каждой строки факта по стадиям IFRS9 (прокси) и резерв портфеля на конец месяца;
  - считает расходы на резерв (provision charge), списания, NCL и Cost of Risk помесячно (в годовом выражении) и по годам;
  - сохраняет `ncl_monthly.csv`, `ncl_annual.csv`, `ncl_parameters.json`.
- На дашборде появляется вкладка NCL.
- В проверку `simulation-validation` добавляются проверки NCL.

## Capabilities

### New Capabilities
- `ncl-cost-of-risk`: оценка параметров риска, резервы ECL, NCL и Cost of Risk.

### Modified Capabilities
- `risk-dashboard`: вкладка NCL.
- `simulation-validation`: проверки реакции CoR на кризис и покрытия Stage 3.

## Dependencies

Архивируется после `loan-closure-and-post-default` (поля взыскания и списания) и `simulation-validation-suite` (capability `simulation-validation`).

## Impact

- Код: новый `credit_simulation/src/ncl.py`; `dashboard_app.py`; `validation.py`.
- Данные: только чтение `credit_fact_history` и `loan_issue`.
