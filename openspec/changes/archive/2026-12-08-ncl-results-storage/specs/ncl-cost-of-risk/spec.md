## MODIFIED Requirements

### Requirement: Запуск модуля NCL
Система SHALL предоставлять команду `python -m credit_simulation.src.ncl` с параметрами `--conn` (по умолчанию `sqlite:///credit_sim.db`), `--outdir` (по умолчанию `logs`), `--start` и `--end` (окно оценки параметров и отчёта, по умолчанию 2010-01 и 2015-12). Команда MUST сохранять `ncl_monthly.csv`, `ncl_annual.csv` и `ncl_parameters.json` в каталог вывода и перезаписывать таблицы `ncl_monthly`, `ncl_annual` и `ncl_parameters` в базе. Если `credit_fact_history` пуста, команда MUST сообщить об этом и не создавать файлов.

#### Scenario: Запуск на сгенерированной базе
- **WHEN** модули 1 и 2 отработали, и запускается модуль NCL
- **THEN** в `logs/` появляются три файла, а `ncl_annual.csv` содержит строки 2010–2015

#### Scenario: Повторный запуск
- **WHEN** модуль NCL запускается второй раз
- **THEN** в `ncl_annual` по-прежнему одна строка на год, значения совпадают с `ncl_annual.csv`
