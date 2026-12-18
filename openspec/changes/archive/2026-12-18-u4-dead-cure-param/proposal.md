# Proposal: u4-dead-cure-param

## Why

Аудит У4 ([docs/audit/findings/U4.md](../../../docs/audit/findings/U4.md), GitHub issue #48): параметр `p_cure_by_bucket["90+"]` мёртвый — в модели `installments` (модель по умолчанию) `p_cure_by_bucket` не читается вовсе, а в модели `policy` cure в «90+» не предотвращает дефолт: статус `default` ставится по итоговому бакету «90+» независимо от сверхплатежа. Кроме того, фактический roll-rate из «0» выше строки матрицы миграций на 0.5–1.8 п.п. из-за технической просрочки (`tech_delay_prob`), и это нигде не описано.

## What Changes

- **BREAKING (конфиг)** Из `p_cure_by_bucket` в `config.toml` убирается ключ `"90+"`; валидатор настроек требует ключи ровно «1-30», «31-60», «61-90».
- Спека `loan-lifecycle-simulation`: требование «Восстановление (cure)» уточняется — cure применяется только к intent-бакетам «1-30»…«61-90», для «90+» cure не применяется, так как не предотвращает дефолт.
- В `docs/stress-test.md` добавляется описание фактического roll-rate из «0»: строка матрицы + вклад технической просрочки (3%, 3–7 дней, видимость через конец месяца), с замеренными значениями по годам.

Поведение модели `installments` (умолчательной) не меняется: `p_cure.get(intent, 0.0)` и так возвращает 0 для «90+». Меняется только поведение legacy-модели `policy` (в «90+» больше не начисляется сверхплатёж) и схема конфига. На данные для NCL (балансы, дефолты, recovery в `credit_sim.db`) изменение не влияет: база генерируется моделью `installments`.

## Capabilities

### New Capabilities

(нет)

### Modified Capabilities

- `loan-lifecycle-simulation`: требование «Восстановление (cure)» — cure только для intent-бакетов «1-30», «31-60», «61-90»; для «90+» cure не применяется.

## Impact

- `credit_simulation/config/config.toml` — ключ `p_cure_by_bucket["90+"]` удалён, комментарий параметра уточнён.
- `credit_simulation/src/utils/settings.py` — валидатор `p_cure_by_bucket`: ключи «1-30», «31-60», «61-90» (без «90+»).
- `credit_simulation/src/module2_simulator.py` — без изменений: `_simulate_policy` берёт `p_cure.get(intent, 0.0)`, после удаления ключа для «90+» вернётся 0.
- `tests/` — тесты, использующие `p_cure` с ключом «90+», приведены в соответствие; добавлен тест валидатора.
- `docs/stress-test.md` — абзац про фактический roll-rate из «0» и вклад технической просрочки.
- `docs/audit/findings/U4.md`, `docs/audit/register.md`, `docs/audit/journal.md` — замер закрытия У4.
- Закрывает GitHub issue #48.
- Перегенерация `credit_sim.db` не требуется (модель по умолчанию не меняется).
