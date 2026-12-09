"""Математический аудит: инварианты по credit_sim.db (docs/audit). Запуск: python docs/audit/checks/audit_sql.py credit_sim.db"""
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
def q(title, sql):
    print("\n##", title)
    for r in con.execute(sql).fetchall():
        print("  ", r)

q("Строк всего / кредитов", "SELECT COUNT(*), COUNT(DISTINCT loan_id), MIN(period_month), MAX(period_month) FROM credit_fact_history")

q("A1. Активные строки в просроченном бакете без просроченных сумм (бакет, строк, доля от строк бакета)", """
SELECT DPD_bucket, SUM(overdue_principal=0 AND overdue_interest=0) AS zero_arrears, COUNT(*),
       ROUND(1.0*SUM(overdue_principal=0 AND overdue_interest=0)/COUNT(*),4)
FROM credit_fact_history WHERE status='active' GROUP BY DPD_bucket ORDER BY DPD_bucket""")

q("A2. Первые дефолты: всего / без просроченных сумм / средняя доля просроченного тела", """
WITH f AS (SELECT loan_id, MIN(MOB) mob FROM credit_fact_history WHERE status='default' GROUP BY loan_id)
SELECT COUNT(*), SUM(h.overdue_principal=0 AND h.overdue_interest=0),
       ROUND(AVG(h.overdue_principal/NULLIF(h.balance_principal,0)),4)
FROM f JOIN credit_fact_history h ON h.loan_id=f.loan_id AND h.MOB=f.mob""")

q("A3. Бакет предыдущего месяца у первых дефолтов", """
WITH f AS (SELECT loan_id, MIN(MOB) mob FROM credit_fact_history WHERE status='default' GROUP BY loan_id)
SELECT p.DPD_bucket, COUNT(*) FROM f JOIN credit_fact_history p ON p.loan_id=f.loan_id AND p.MOB=f.mob-1
GROUP BY p.DPD_bucket""")

q("A4. DPD в строках, где просрочка возникла впервые (прошлый бакет 0, нет долга в прошлом месяце, долг есть сейчас)", """
WITH x AS (SELECT h.overdue_days d, h.DPD_bucket b, CAST(strftime('%d', h.period_month) AS INT) dim
           FROM credit_fact_history h JOIN credit_fact_history p ON p.loan_id=h.loan_id AND p.MOB=h.MOB-1
           WHERE p.overdue_principal=0 AND p.overdue_interest=0 AND (h.overdue_principal>0 OR h.overdue_interest>0)
             AND h.status='active' AND h.migration_scenario NOT IN ('tech_delay'))
SELECT dim, b, MIN(d), MAX(d), COUNT(*) FROM x GROUP BY dim, b ORDER BY dim, b""")

q("A5. Граничные DPD: 30 (в 1-30) и 90 (в 61-90) — попадают в PAR30/Stage2 и PAR90/Stage3", """
SELECT DPD_bucket, overdue_days, COUNT(*), ROUND(SUM(balance_principal)/1e9,3) bal_bn
FROM credit_fact_history WHERE overdue_days IN (30, 90) AND period_month<='2015-12-31' GROUP BY 1,2""")

q("A6. Досрочное погашение из просрочки (бакет прошлого месяца → early_repay)", """
SELECT p.DPD_bucket, COUNT(*) FROM credit_fact_history h JOIN credit_fact_history p ON p.loan_id=h.loan_id AND p.MOB=h.MOB-1
WHERE h.migration_scenario='early_repay' GROUP BY p.DPD_bucket""")

q("A8. Кредиты, дожившие до фазы после срока, и строки post_maturity", """
SELECT COUNT(DISTINCT loan_id), COUNT(*) FROM credit_fact_history WHERE migration_scenario='post_maturity'""")

q("A9. Проценты MOB 0: полные месячные проценты при выдаче в середине месяца", """
SELECT ROUND(SUM(h.interest_scheduled)/1e6,1) AS int_mob0_mln,
       ROUND(SUM(h.interest_scheduled * (julianday(h.period_month) - julianday(l.issue_date) + 1)
             / CAST(strftime('%d', h.period_month) AS REAL))/1e6,1) AS pro_rata_mln,
       ROUND(SUM(l.loan_amount)/1e9,1) AS issued_bn
FROM credit_fact_history h JOIN loan_issue l ON l.loan_id=h.loan_id WHERE h.MOB=0""")

q("A9b. Проценты первого взноса (MOB 1) против суммы × ставки × дней от выдачи до даты платежа / 365, млн ₽", """
WITH x AS (SELECT h.interest_scheduled i, l.loan_amount * l.interest_rate / 100.0 / 365.0 *
  (julianday(substr(h.period_month, 1, 8) || printf('%02d', MIN(CAST(substr(l.issue_date, 9, 2) AS INTEGER), 28)))
   - julianday(l.issue_date)) e
  FROM credit_fact_history h JOIN loan_issue l ON l.loan_id = h.loan_id WHERE h.MOB = 1 AND h.interest_scheduled > 0)
SELECT ROUND(SUM(i)/1e6, 1), ROUND(SUM(e)/1e6, 1), ROUND(SUM(i)/SUM(e), 4), COUNT(*) FROM x""")

q("A10. Просроченные строки с overdue_days ровно на нижней границе бакета", """
SELECT DPD_bucket, SUM(overdue_days = CASE DPD_bucket WHEN '1-30' THEN 1 WHEN '31-60' THEN 31 WHEN '61-90' THEN 61 WHEN '90+' THEN 91 END), COUNT(*)
FROM credit_fact_history WHERE status IN ('active','default') AND DPD_bucket<>'0' GROUP BY DPD_bucket""")

q("A11. Дефолты в MOB 0–2 (быстрее, чем возможно по возрасту 91 день)", """
SELECT MIN(MOB), COUNT(*) FROM (SELECT loan_id, MIN(MOB) MOB FROM credit_fact_history WHERE status='default' GROUP BY loan_id)
GROUP BY MOB<3""")

q("A12. Взыскания / EAD (сумма, среднее) и (взыскания + списания) / EAD", """
WITH f AS (SELECT loan_id, MIN(MOB) mob FROM credit_fact_history WHERE status='default' GROUP BY loan_id),
e AS (SELECT f.loan_id, h.balance_principal+h.overdue_interest ead FROM f JOIN credit_fact_history h ON h.loan_id=f.loan_id AND h.MOB=f.mob),
r AS (SELECT loan_id, SUM(recovery_amount) rec, SUM(write_off_principal+write_off_interest) wo FROM credit_fact_history GROUP BY loan_id)
SELECT COUNT(*), ROUND(SUM(r.rec)/SUM(e.ead),4), ROUND(AVG(r.rec/e.ead),4), ROUND((SUM(r.rec)+SUM(r.wo))/SUM(e.ead),6)
FROM e JOIN r USING(loan_id)""")

q("A13. Проверка тождества: остаток_прошлый - остаток - тело - списание (макс отклонение)", """
SELECT MAX(ABS(COALESCE(p.balance_principal, l.loan_amount) - h.balance_principal - h.paid_principal - h.write_off_principal))
FROM credit_fact_history h JOIN loan_issue l ON l.loan_id=h.loan_id
LEFT JOIN credit_fact_history p ON p.loan_id=h.loan_id AND p.MOB=h.MOB-1""")

q("B1. DPD больше возраста кредита (дней от выдачи до конца месяца)", """
SELECT h.DPD_bucket, COUNT(*), MAX(h.overdue_days - (julianday(h.period_month)-julianday(l.issue_date)))
FROM credit_fact_history h JOIN loan_issue l USING(loan_id)
WHERE h.overdue_days > julianday(h.period_month)-julianday(l.issue_date) AND h.status IN ('active','default')
GROUP BY h.DPD_bucket""")

q("B2. Первый дефолт раньше, чем через 91 день от выдачи", """
WITH f AS (SELECT loan_id, MIN(period_month) pm FROM credit_fact_history WHERE status='default' GROUP BY loan_id)
SELECT COUNT(*) FROM f JOIN loan_issue l USING(loan_id) WHERE julianday(f.pm)-julianday(l.issue_date) < 91""")

# Модель взносов: последний взнос — в MOB = срок. Берём кредиты без долга на начало месяца, иначе платёж
# включает погашение просрочки (cure), а не балун. Колонки: всего, платежей > 1.5 A, средний и максимальный платёж / A.
q("B3. Последний плановый взнос (бакет 0 → 0, без долга на начало): платёж / аннуитет", """
SELECT COUNT(*), SUM(h.actual_payment > 1.5*h.scheduled_payment), ROUND(AVG(h.actual_payment/h.scheduled_payment),3),
       ROUND(MAX(h.actual_payment/h.scheduled_payment),2)
FROM credit_fact_history h JOIN loan_issue l USING(loan_id)
JOIN credit_fact_history p ON p.loan_id=h.loan_id AND p.MOB=h.MOB-1
WHERE h.MOB=l.term_months AND h.scheduled_payment>0 AND h.migration_scenario='base' AND h.DPD_bucket='0'
  AND p.DPD_bucket='0' AND p.overdue_principal=0 AND p.overdue_interest=0""")

q("B4. Эмпирический переход из '0' в худший бакет по годам (матрица: 3.5/3/4/5/8/10%)", """
SELECT substr(h.period_month,1,4) y, ROUND(AVG(h.DPD_bucket<>'0'),4), COUNT(*)
FROM credit_fact_history h JOIN credit_fact_history p ON p.loan_id=h.loan_id AND p.MOB=h.MOB-1
WHERE p.DPD_bucket='0' AND p.status='active' AND h.status IN ('active','default') AND h.period_month<='2015-12-31'
GROUP BY y""")
