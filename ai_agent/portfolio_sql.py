"""SQL метрик портфеля для веб-интерфейса агента.

Определения повторяют спеку risk-analytics (и функции credit_simulation/src/analysis_risk_module2.py);
совпадение проверяет tests/test_ai_agent_guard.py. Период ограничен 2010–2015.
"""

DPD_DISTRIBUTION = """
    SELECT 
        period_month,
        DPD_bucket,
        COUNT(*) as loans_count,
        ROUND(SUM(balance_principal)/1000000.0, 2) as balance_mln
    FROM credit_fact_history
    WHERE period_month <= '2015-12-31'
    GROUP BY period_month, DPD_bucket
    ORDER BY period_month, DPD_bucket
    """


PAR = """
    SELECT 
        period_month,
        ROUND(100.0 * SUM(CASE WHEN overdue_days >= 30 THEN balance_principal ELSE 0 END) /
            NULLIF(SUM(balance_principal), 0), 2) as PAR30,
        ROUND(100.0 * SUM(CASE WHEN overdue_days >= 60 THEN balance_principal ELSE 0 END) /
            NULLIF(SUM(balance_principal), 0), 2) as PAR60,
        ROUND(100.0 * SUM(CASE WHEN overdue_days >= 90 THEN balance_principal ELSE 0 END) /
            NULLIF(SUM(balance_principal), 0), 2) as PAR90
    FROM credit_fact_history
    WHERE period_month <= '2015-12-31'
    GROUP BY period_month
    ORDER BY period_month
    """


STAGE_MIX = """
    SELECT 
        period_month,
        ROUND(100.0 * SUM(CASE WHEN overdue_days < 30 THEN balance_principal ELSE 0 END) /
            NULLIF(SUM(balance_principal), 0), 2) as stage1,
        ROUND(100.0 * SUM(CASE WHEN overdue_days BETWEEN 30 AND 89 THEN balance_principal ELSE 0 END) /
            NULLIF(SUM(balance_principal), 0), 2) as stage2,
        ROUND(100.0 * SUM(CASE WHEN overdue_days >= 90 THEN balance_principal ELSE 0 END) /
            NULLIF(SUM(balance_principal), 0), 2) as stage3
    FROM credit_fact_history
    WHERE period_month <= '2015-12-31'
    GROUP BY period_month
    ORDER BY period_month
    """


CURE_DEFAULT = """
    -- Определения — спека risk-analytics: cure из 1-30/31-60/61-90 прошлого месяца в "0";
    -- default rate = первые дефолты / кредиты, активные в прошлом месяце.
    WITH p AS (
        SELECT
            period_month,
            DPD_bucket,
            status,
            LAG(DPD_bucket) OVER (PARTITION BY loan_id ORDER BY MOB) as prev_bucket,
            LAG(status) OVER (PARTITION BY loan_id ORDER BY MOB) as prev_status
        FROM credit_fact_history
        WHERE period_month <= '2015-12-31'
    )
    SELECT
        period_month,
        ROUND(100.0 * SUM(CASE WHEN prev_bucket IN ('1-30', '31-60', '61-90')
            AND DPD_bucket = '0' THEN 1 ELSE 0 END) /
            NULLIF(SUM(CASE WHEN prev_bucket IN ('1-30', '31-60', '61-90') THEN 1 ELSE 0 END), 0), 2) as cure_rate,
        ROUND(100.0 * SUM(CASE WHEN prev_status = 'active' AND status = 'default' THEN 1 ELSE 0 END) /
            NULLIF(SUM(CASE WHEN prev_status = 'active' THEN 1 ELSE 0 END), 0), 2) as default_rate
    FROM p
    GROUP BY period_month
    ORDER BY period_month
    """


PAYMENTS = """
    SELECT 
        period_month,
        SUM(scheduled_payment) AS scheduled_sum,
        SUM(actual_payment) AS actual_sum,
        -- доля собранного в пределах графика (спека risk-analytics): досрочные погашения и взыскания не завышают
        CASE WHEN SUM(scheduled_payment)=0 THEN 0.0
             ELSE ROUND(1.0 * SUM(CASE WHEN scheduled_payment > 0 THEN MIN(actual_payment, scheduled_payment) ELSE 0 END)
                  / NULLIF(SUM(scheduled_payment),0), 4) END AS actual_vs_scheduled
    FROM credit_fact_history
    WHERE period_month <= '2015-12-31'
    GROUP BY period_month
    ORDER BY period_month
    """
