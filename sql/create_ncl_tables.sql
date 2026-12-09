-- Результаты модуля 3 (NCL / Cost of Risk). Перезаписываются при каждом запуске
-- python -m credit_simulation.src.ncl. Доли и ставки — доли единицы.
CREATE TABLE IF NOT EXISTS ncl_monthly (
    period_month TEXT PRIMARY KEY,   -- первое число месяца, YYYY-MM-01
    gross NUMERIC,                   -- валовый портфель: сумма balance_principal + overdue_interest
    reserve NUMERIC,                 -- резерв ECL на конец месяца
    write_offs NUMERIC,              -- списания (тело + проценты)
    recoveries NUMERIC,              -- взыскания
    s3_ead NUMERIC,                  -- EAD Stage 3
    s3_reserve NUMERIC,              -- резерв Stage 3
    new_defaults INTEGER,            -- новые дефолты месяца
    new_default_ead NUMERIC,         -- EAD новых дефолтов
    provision_charge NUMERIC,        -- резерв_t − резерв_{t−1} + списания_t
    cor_annualized REAL,             -- charge × 12 / ((портфель_{t−1} + портфель_t) / 2)
    coverage REAL,                   -- резерв / портфель
    stage2_share REAL,
    stage3_share REAL,
    stage3_coverage REAL             -- резерв Stage 3 / EAD Stage 3
);
CREATE TABLE IF NOT EXISTS ncl_annual (
    year INTEGER PRIMARY KEY,
    provision_charge NUMERIC,
    write_offs NUMERIC,
    recoveries NUMERIC,
    avg_gross NUMERIC,               -- среднее помесячных (портфель_{t−1} + портфель_t) / 2
    new_defaults INTEGER,
    new_default_ead NUMERIC,
    reserve_end NUMERIC,
    coverage_end REAL,
    stage3_share_end REAL,
    stage3_coverage_end REAL,
    cor REAL,                        -- Σ charge / средний портфель
    ncl_rate REAL                    -- Σ списаний / средний портфель
);
CREATE TABLE IF NOT EXISTS ncl_parameters (
    parameter TEXT NOT NULL,         -- pd12 | pd_lifetime | ttd12 | ttd_lifetime | recovery | lgd | lgd_year |
                                     -- ead_factor12 | ead_factor_lifetime | *_seg | window_start | window_end | fl_*
    key TEXT NOT NULL,               -- бакет | сегмент бакет|MOB | месяц j после дефолта | год | all | месяц окна YYYY-MM
    value REAL,
    observations INTEGER,            -- строк (PD), дефолтов (LGD) или дефолтных строк (коэф. EAD)
    PRIMARY KEY (parameter, key)
);
