DROP TABLE IF EXISTS credit_fact_history;
CREATE TABLE credit_fact_history (
    loan_id INTEGER NOT NULL,
    period_month TEXT NOT NULL,            -- последний день месяца, YYYY-MM-DD
    MOB INTEGER NOT NULL,
    DPD_bucket TEXT NOT NULL,              -- "0" | "1-30" | "31-60" | "61-90" | "90+"
    overdue_days INTEGER NOT NULL,
    balance_principal NUMERIC NOT NULL,    -- весь непогашенный основной долг, включая просроченный
    overdue_principal NUMERIC NOT NULL,
    interest_scheduled NUMERIC NOT NULL,   -- проценты, начисленные за месяц
    overdue_interest NUMERIC NOT NULL,
    scheduled_payment NUMERIC NOT NULL,    -- плановый аннуитет (0 после срока и во взыскании)
    actual_payment NUMERIC NOT NULL,       -- всё, что внесено в месяце = paid_principal + paid_interest
    paid_principal NUMERIC NOT NULL,
    paid_interest NUMERIC NOT NULL,
    recovery_amount NUMERIC NOT NULL,      -- взыскание после дефолта
    write_off_principal NUMERIC NOT NULL,
    write_off_interest NUMERIC NOT NULL,
    status TEXT NOT NULL,                  -- active | repaid | default | written_off
    migration_scenario TEXT,               -- base | early_repay | tech_delay | jump | partial_repay | post_maturity | recovery | write_off
    macro_rate_cbr NUMERIC,                -- ставка ЦБ месяца, %
    macro_employment_rate NUMERIC,         -- занятость месяца, %
    season_factor NUMERIC,                 -- k_delinquency сезонного периода месяца
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    batch_id TEXT NOT NULL,
    UNIQUE(loan_id, period_month, batch_id)
);
CREATE INDEX IF NOT EXISTS idx_fact_loan ON credit_fact_history(loan_id);
CREATE INDEX IF NOT EXISTS idx_fact_month ON credit_fact_history(period_month);
